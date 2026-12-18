#!/usr/bin/env bash
# PreToolUse hook: stops a .env file from ever being staged or committed, in
# ANY repo, and makes sure .gitignore covers it before the next attempt.
#
# Wired on the git add and git commit invocations. Exit 2 aborts the git
# command before it executes and feeds stderr back to Claude. Any other
# non-zero exit is non-blocking in Claude Code — do not use it.
#
# Why: 2026-12-17, a nested env file (a `<subdir>/.env`) was found tracked
# in a private work repo, carrying a live API token committed months
# earlier. The root
# `.gitignore` did say `.env`, and that pattern does match a nested `.env` --
# but gitignore never applies to an already-tracked file, so the rule was
# present and the secret shipped anyway. Nothing warned, at staging or
# commit time, for months.
#
# After stowing, make executable: chmod +x ~/.claude/hooks/env-file-guard.sh
set -uo pipefail

# Claude Code only reads stderr on exit 2, so route every message there.
exec 1>&2

HOOK="[hook: env-file-guard]"
INPUT=$(cat)
COMMAND=$(printf '%s' "$INPUT" | jq -r '.tool_input.command // empty' 2>/dev/null)

[[ -z "$COMMAND" ]] && exit 0

# Fail closed: this hook is the guard, so a broken install must not disable it.
# shellcheck source=lib/target-dir.sh
source "$(dirname "${BASH_SOURCE[0]}")/lib/target-dir.sh" || {
  echo "$HOOK ERROR: could not load lib/target-dir.sh."
  exit 2
}

DIR=$(resolve_target_dir "$INPUT")
git -C "$DIR" rev-parse --git-dir >/dev/null 2>&1 || exit 0

# A real env file: .env, .env.local, .env.production. NOT the committed
# templates (.env.example and friends), which are supposed to be tracked.
is_env_file() {
  local base="${1##*/}"
  [[ "$base" == .env || "$base" == .env.* ]] || return 1
  case "$base" in
    .env.example|.env.sample|.env.template|.env.dist|.env.defaults) return 1 ;;
  esac
  return 0
}

# Narrow the scan with a pathspec (git globs cross "/", so this catches
# cli/.env), then filter precisely with is_env_file. Over-matching here is
# harmless; the filter is what decides.
PATHSPEC=('*.env' '*.env.*' '.env' '.env.*')

collect() {
  local line
  while IFS= read -r -d '' line; do
    is_env_file "$line" && printf '%s\n' "$line"
  done
}

STAGED=$(git -C "$DIR" diff --cached --name-only -z -- "${PATHSPEC[@]}" 2>/dev/null | collect)
TRACKED=$(git -C "$DIR" ls-files -z -- "${PATHSPEC[@]}" 2>/dev/null | collect)
# status omits ignored files, so whatever shows up here is NOT covered by
# .gitignore — exactly the set that can still be swept into a commit.
VISIBLE=$(git -C "$DIR" status --porcelain -z --untracked-files=all -- "${PATHSPEC[@]}" 2>/dev/null \
  | tr '\0' '\n' | sed -E 's/^.{3}//' | tr '\n' '\0' | collect)

# Untracked-but-visible = present, unignored, not yet staged.
UNIGNORED=""
while IFS= read -r f; do
  [[ -z "$f" ]] && continue
  grep -qxF "$f" <<<"$TRACKED" && continue
  UNIGNORED+="$f"$'\n'
done <<<"$VISIBLE"

[[ -z "${STAGED}${TRACKED}${UNIGNORED//[$'\n']/}" ]] && exit 0

# The git add invocation alone, with anything after a command separator cut
# off, so a message or PR body that merely mentions ".env" cannot trip the
# check. Mirrors push_segment in protect-main.sh, and exists for the same
# reason: matching a glob against the whole command text is a false-positive
# machine.
add_segment() {
  local seg="$COMMAND"
  [[ "$seg" == *"git add"* ]] || return 1
  seg="${seg#*git add}"
  seg="${seg%%$'\n'*}"; seg="${seg%%&&*}"; seg="${seg%%;*}"; seg="${seg%%|*}"
  printf '%s' "$seg"
}

ADD_SEGMENT=$(add_segment) || ADD_SEGMENT=""

# A bulk add sweeps in everything git can see, env files included.
is_bulk_add() {
  local tok
  for tok in $1; do
    case "$tok" in
      -A|--all|-u|--update|.|'*'|./|:/) return 0 ;;
      -[A-Za-z]*) [[ "$tok" == *A* || "$tok" == *u* ]] && return 0 ;;
    esac
  done
  return 1
}

report_fix() {
  echo ""
  echo "  Fix, in order:"
  echo "    1. Make .gitignore cover it (these patterns match at any depth):"
  echo "         printf '%s\\n' '.env' '.env.*' '!.env.example' >> .gitignore"
  if [[ -n "$TRACKED" ]]; then
    echo "    2. Untrack it, keeping the file on disk:"
    while IFS= read -r f; do [[ -n "$f" ]] && echo "         git rm --cached -- '$f'"; done <<<"$TRACKED"
    echo "    3. ROTATE every credential in it. It is already in git history and"
    echo "       on the remote; untracking does not unpublish it."
  else
    echo "    2. Re-run the command. Nothing was staged, so nothing has leaked."
  fi
  echo ""
  echo "  Inspect it without printing values: scripts/show_redacted.py <file>"
}

# --- Hard block: an env file is staged, or is already tracked -----------------
if [[ -n "$STAGED" || -n "$TRACKED" ]]; then
  echo "$HOOK BLOCKED: a .env file is under version control in this repo."
  [[ -n "$STAGED" ]]  && { echo ""; echo "  Staged now:"; sed 's/^/    /' <<<"$STAGED"; }
  [[ -n "$TRACKED" ]] && { echo ""; echo "  Already tracked:"; sed 's/^/    /' <<<"$TRACKED"; }
  report_fix
  exit 2
fi

# --- Hard block: a bulk add, or an add naming the file, would stage it --------
if [[ -n "$ADD_SEGMENT" ]]; then
  NAMED=""
  while IFS= read -r f; do
    [[ -n "$f" && "$ADD_SEGMENT" == *"$f"* ]] && NAMED+="$f"$'\n'
  done <<<"$UNIGNORED"

  if [[ -n "$NAMED" ]] || is_bulk_add "$ADD_SEGMENT"; then
    echo "$HOOK BLOCKED: this stages a .env file that .gitignore does not cover."
    echo ""
    echo "  Not ignored:"
    sed '/^$/d; s/^/    /' <<<"$UNIGNORED"
    report_fix
    exit 2
  fi
fi

# --- Warn only: unignored env file present, but this command won't stage it ---
echo "$HOOK WARNING: this repo has a .env file that .gitignore does not cover."
echo ""
echo "  Not ignored:"
sed '/^$/d; s/^/    /' <<<"$UNIGNORED"
echo ""
echo "  Nothing is being staged right now, so this command is allowed through."
echo "  Add the rule before the next bulk stage-everything:"
echo "         printf '%s\\n' '.env' '.env.*' '!.env.example' >> .gitignore"
exit 0
