#!/usr/bin/env bash
# PreToolUse hook: during a declared code freeze, blocks anything that would
# publish code to a frozen GitHub owner's repos, in any directory and any clone.
# Exit 2 aborts the command before it executes and feeds stderr back to Claude.
# Any other non-zero exit is non-blocking in Claude Code -- do not use it.
#
# The freeze is declared by the presence of ~/.claude/code-freeze.json. Presence
# alone means frozen: there is deliberately no `active: false` field, because a
# freeze you can switch off by editing one boolean is a freeze a typo can lift.
# Lift it by removing the file -- `scripts/code_freeze.py off`.
#
# Scope comes from the git remote, not from a path, so it covers a repo cloned
# anywhere, including one cloned after the freeze was declared.
#
# After stowing, make executable: chmod +x ~/.claude/hooks/code-freeze-guard.sh
set -uo pipefail

# Claude Code only reads stderr on exit 2, so route every message there.
exec 1>&2

INPUT=$(cat)
COMMAND=$(echo "$INPUT" | jq -r '.tool_input.command // empty' 2>/dev/null)

FREEZE_FILE="${CLAUDE_CODE_FREEZE_FILE:-$HOME/.claude/code-freeze.json}"
HOOK="[hook: code-freeze]"

# Not frozen is the overwhelmingly common case, and this hook runs on every
# Bash call, so leave before doing any other work.
[[ -f "$FREEZE_FILE" ]] || exit 0

# From here on a freeze IS active, so any failure must block rather than fall
# through. Found the hard way: a bash-4-only ${var,,} expansion errored on
# macOS's bash 3.2, execution continued past the comparison, and the script
# reached its final `exit 0` -- silently allowing a push during a freeze.
# `set -eu` plus this trap convert any such slip into a refusal.
set -eu
trap 'code=$?; [[ $code -eq 2 ]] && exit 2
  echo "$HOOK ERROR: a code freeze is declared ($FREEZE_FILE) but this guard"
  echo "failed while checking the command (exit $code at line $LINENO)."
  echo "Blocking, because a guard that fails open during a freeze is no guard."
  exit 2' ERR

# ---------------------------------------------------------------------------
# Which commands this guard governs
# ---------------------------------------------------------------------------
# "needle|what it would do". The needle is matched against the command text and
# then narrowed to its own invocation segment, so a commit message or PR body
# that merely mentions it cannot trip the guard.
#
# Not exhaustive by construction -- `gh api -X POST` can reach most of these
# endpoints directly, and is handled separately below. Anything that publishes
# by a route not listed here still gets through; this guard reduces the chance
# of an accidental publish, it is not a sandbox.
GOVERNED=(
  "git push|push commits to the remote"
  "gh pr create|open a pull request"
  "gh pr merge|merge a pull request"
  "gh pr ready|mark a pull request ready, which can admit it to a merge queue"
  "gh release create|cut a release"
  "gh release upload|attach assets to a release"
)

matched_needle=""
matched_desc=""
segment=""

# Fail closed: this hook is the guard, so a broken install must not silently
# allow a publish during a freeze. Past this point the freeze file exists, so
# erring toward blocking is the correct direction.
LIB_DIR="$(dirname "${BASH_SOURCE[0]}")/lib"
# shellcheck source=lib/git-command.sh
source "$LIB_DIR/git-command.sh" || {
  echo "$HOOK ERROR: a code freeze is declared ($FREEZE_FILE) but lib/git-command.sh"
  echo "could not be loaded, so this command cannot be checked. Blocking."
  exit 2
}
# shellcheck source=lib/target-dir.sh
source "$LIB_DIR/target-dir.sh" || {
  echo "$HOOK ERROR: a code freeze is declared ($FREEZE_FILE) but lib/target-dir.sh"
  echo "could not be loaded, so this command cannot be checked. Blocking."
  exit 2
}

for entry in "${GOVERNED[@]}"; do
  needle="${entry%%|*}"
  if segment=$(command_segment "$COMMAND" "$needle"); then
    matched_needle="$needle"
    matched_desc="${entry#*|}"
    break
  fi
done

# `gh api` with a mutating method can merge a PR or cut a release without using
# any of the subcommands above.
if [[ -z "$matched_needle" ]] && seg=$(command_segment "$COMMAND" "gh api"); then
  if [[ "$seg" =~ (-X|--method)[[:space:]=]+(POST|PUT|PATCH|DELETE) ]]; then
    matched_needle="gh api"
    matched_desc="call the GitHub API with a mutating method (${BASH_REMATCH[2]})"
    segment="$seg"
  fi
fi

# Nothing this guard governs.
[[ -n "$matched_needle" ]] || exit 0

# ---------------------------------------------------------------------------
# Authorized bypass
# ---------------------------------------------------------------------------
# Mirrors protect-main.sh. The prefix form (`ALLOW_FROZEN_PUSH=1 git push ...`)
# only reaches the command's environment, never this hook's, so it is read from
# the command text. The human check on the prefix form is its `permissions.ask`
# rule in settings.json -- that is what makes the bypass a decision rather than
# a reflex.
has_bypass() {
  local name="$1"
  [[ -n "${!name:-}" ]] && return 0
  local re="(^|[;&|"$'\n'"])[[:space:]]*${name}=1[[:space:]]+(git|gh)[[:space:]]"
  [[ "$COMMAND" =~ $re ]]
}
if has_bypass ALLOW_FROZEN_PUSH; then
  exit 0
fi

# ---------------------------------------------------------------------------
# Whose repo is this?
# ---------------------------------------------------------------------------
# Frozen owners come from the freeze file, and only from the freeze file. There
# is deliberately no built-in default owner: hard-coding one would mean this
# script carries a specific organisation's name, and a typo'd or truncated file
# would silently narrow the freeze to that one org.
#
# A freeze file that names no owners -- missing key, empty list, malformed JSON,
# unreadable -- therefore freezes EVERY owner. That is the fail-closed reading:
# "a freeze is declared but I cannot tell whose" must mean "stop", never
# "carry on". Scope the freeze by listing owners in the file.
FROZEN_OWNERS=$(jq -r '(.owners // [])[]' "$FREEZE_FILE" 2>/dev/null) || FROZEN_OWNERS=""
FROZEN_ALL=0
[[ -n "$FROZEN_OWNERS" ]] || FROZEN_ALL=1

TARGET_DIR=$(resolve_target_dir "$INPUT")

# Precedence matters: an explicit -R/--repo or a URL on the command line
# overrides the directory, because that is what gh and git themselves honour.
OWNER=""
OWNER_SOURCE=""
if OWNER=$(repo_flag_owner "$segment"); then
  OWNER_SOURCE="the --repo flag on the command"
elif OWNER=$(push_url_owner "$segment"); then
  OWNER_SOURCE="the URL on the command"
elif REMOTE_URL=$(git -C "$TARGET_DIR" remote get-url origin 2>/dev/null) \
  && OWNER=$(github_owner_from_url "$REMOTE_URL"); then
  OWNER_SOURCE="the origin remote of $TARGET_DIR"
else
  OWNER=""
fi

# bash 3.2 has no ${var,,}; macOS ships 3.2 as /bin/bash and `env bash`
# resolves to it. Using the 4+ form here produced a "bad substitution" error
# that fell through to exit 0 -- the guard failed open during a freeze, which
# is the one outcome it exists to prevent. Keep this portable.
lower() {
  printf '%s' "$1" | tr '[:upper:]' '[:lower:]'
}

# Cosmetic: a freeze with no stated reason, or an unparseable file, is still a
# freeze. `|| true` keeps a failing jq from reaching the ERR trap -- the trap
# exists to catch a guard that could not decide, not one that could not find a
# subtitle for its refusal. Without it a malformed freeze file exited with jq's
# own status instead of the blocking 2.
reason_line() {
  local reason lift
  reason=$(jq -r '.reason // empty' "$FREEZE_FILE" 2>/dev/null || true)
  [[ -n "$reason" ]] && echo "  Reason: $reason"
  lift=$(jq -r '.expected_lift // empty' "$FREEZE_FILE" 2>/dev/null || true)
  [[ -n "$lift" ]] && echo "  Expected lift: $lift"
  return 0
}

# A freeze file with no owner list covers everything, so the owner is moot.
if [[ "$FROZEN_ALL" -eq 1 ]]; then
  echo "$HOOK ERROR: a code freeze is in effect and this command would $matched_desc."
  echo ""
  echo "  Command: $matched_needle"
  [[ -n "$OWNER" ]] && echo "  Owner:   $OWNER (from $OWNER_SOURCE)"
  reason_line
  echo ""
  echo "  The freeze file names no owners, so it applies to every owner. Add an"
  echo "  \"owners\" list to $FREEZE_FILE to scope it."
  echo ""
  echo "  Local work is unaffected -- commit and branch freely, it will push"
  echo "  the moment the freeze lifts."
  echo ""
  echo "  Lift the freeze:  scripts/code_freeze.py off"
  echo "  One authorized exception (prompts for confirmation):"
  echo "    ALLOW_FROZEN_PUSH=1 <your command>"
  exit 2
fi

# Indeterminate owner on a governed command: block. During a freeze, "I could
# not tell whose repo this is" must not resolve to "go ahead".
if [[ -z "$OWNER" ]]; then
  echo "$HOOK ERROR: a code freeze is in effect and this command would $matched_desc,"
  echo "but the owner of the target repository could not be determined."
  echo ""
  echo "  Command:     $matched_needle"
  echo "  Checked dir: $TARGET_DIR"
  echo "  Frozen:      $(echo "$FROZEN_OWNERS" | tr '\n' ' ')"
  reason_line
  echo ""
  echo "  Blocking because the owner is unknown, not because it is frozen."
  echo "  If this target is genuinely outside the freeze, say so and re-run with"
  echo "  ALLOW_FROZEN_PUSH=1 prefixed -- that prompts for confirmation."
  exit 2
fi

while IFS= read -r frozen; do
  [[ -z "$frozen" ]] && continue
  # Owner comparison is case-insensitive: GitHub owners are, and
  # `exampleorg/x` is the same repo as `ExampleOrg/x`.
  if [[ "$(lower "$OWNER")" == "$(lower "$frozen")" ]]; then
    echo "$HOOK ERROR: '$frozen' is under a code freeze. Not allowed to $matched_desc."
    echo ""
    echo "  Owner:   $OWNER (from $OWNER_SOURCE)"
    echo "  Command: $matched_needle"
    reason_line
    echo ""
    echo "  Local work is unaffected -- commit and branch freely, it will push"
    echo "  the moment the freeze lifts."
    echo ""
    echo "  Lift the freeze:  scripts/code_freeze.py off"
    echo "  Check status:     scripts/code_freeze.py status"
    echo "  One authorized exception (prompts for confirmation):"
    echo "    ALLOW_FROZEN_PUSH=1 <your command>"
    exit 2
  fi
done <<< "$FROZEN_OWNERS"

exit 0
