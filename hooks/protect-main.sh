#!/usr/bin/env bash
# PreToolUse hook: blocks direct commits to main/master and pushes to any
# branch GitHub branch protection covers.
# Exit 2 aborts the git command before it executes and feeds stderr back to
# Claude. Any other non-zero exit is non-blocking in Claude Code — do not use it.
#
# After stowing, make executable: chmod +x ~/.claude/hooks/protect-main.sh
set -uo pipefail

# Claude Code only reads stderr on exit 2, so route every message there.
exec 1>&2

INPUT=$(cat)
COMMAND=$(echo "$INPUT" | jq -r '.tool_input.command // empty' 2>/dev/null)

# Fail closed: this hook is the guard, so a broken install must not disable it.
# shellcheck source=lib/target-dir.sh
source "$(dirname "${BASH_SOURCE[0]}")/lib/target-dir.sh" || {
  echo "[hook: protect-main] ERROR: could not load lib/target-dir.sh."
  exit 2
}

# True when an authorized bypass is set in the hook's environment, or as a
# prefix on the git command itself. The prefix form (`ALLOW_X=1 git ...`) only
# reaches git's environment, never this hook's, so it must be read from the
# command text. Anchored to a command boundary so a commit message mentioning
# the variable does not count. This guards against mistakes; the human check on
# the prefix form is the `permissions.ask` rule for it in settings.json.
has_bypass() {
  local name="$1"
  [[ -n "${!name:-}" ]] && return 0
  local re="(^|[;&|"$'\n'"])[[:space:]]*${name}=1[[:space:]]+git[[:space:]]"
  [[ "$COMMAND" =~ $re ]]
}

TARGET_DIR=$(resolve_target_dir "$INPUT")

# The text of the push invocation alone, with everything after a command
# separator removed.
#
# Every check below used to glob-match $COMMAND as a whole, so any text anywhere
# in the tool call could trip it: a heredoc PR body, a commit message, a
# filename. A `gh pr create` body describing ruff's force-exclude flag blocked an
# ordinary non-force branch push on 2026-12-17 — and then blocked the commit that
# fixes it, because the patch quotes the flag. Narrowing to the invocation is
# what makes flag detection mean anything.
push_segment() {
  local seg="$COMMAND"
  [[ "$seg" == *"git push"* ]] || return 1
  seg="${seg#*git push}"
  seg="${seg%%$'\n'*}"
  seg="${seg%%&&*}"
  seg="${seg%%;*}"
  seg="${seg%%|*}"
  printf '%s' "$seg"
}

# True for a history-rewriting push. `--force-with-lease` is deliberately NOT
# force here: it is the form this hook's own message tells you to use, and the
# old glob matched it too, so the hook blocked its own advice.
#
# Short flags are tested per token so bundles (`-qf`) count, which the old
# `" -f "` match missed.
is_force_push() {
  local seg="$1" tok
  for tok in $seg; do
    case "$tok" in
      --force|--force-if-includes) return 0 ;;
      --force-with-lease|--force-with-lease=*) continue ;;
      --*) continue ;;
      -*) [[ "$tok" == *f* ]] && return 0 ;;
    esac
  done
  return 1
}

# The branch a push actually lands on: the refspec's destination when the command
# names one, else the checked-out branch.
#
# This replaces a glob for "main" over the whole command, which was wrong in both
# directions — it matched any branch whose name merely contains the word
# (`fix/domain-model`), and it missed a bare force push run while main is checked
# out, because no refspec appears in the text at all. That second case is the
# exact one the check exists to stop.
push_target_branch() {
  local seg="$1" tok branch="" positional=()
  for tok in $seg; do
    case "$tok" in
      -*) continue ;;
      *'<'*|*'>'*) continue ;;
      *) positional+=("$tok") ;;
    esac
  done
  if [[ ${#positional[@]} -ge 2 ]]; then
    branch="${positional[1]}"
    branch="${branch#+}"
    branch="${branch##*:}"
  fi
  [[ -z "$branch" ]] && branch=$(git -C "$TARGET_DIR" branch --show-current 2>/dev/null)
  printf '%s' "$branch"
}

PUSH_SEGMENT=$(push_segment) || PUSH_SEGMENT=""

# Check for direct commits to main/master
# ALLOW_MAIN_COMMIT=1 is set by /ship -m and /ship -p for authorized direct-main
# commits. It skips only this check, so a compound command still gets the push
# checks below.
if [[ "$COMMAND" == *"git commit"* ]] && ! has_bypass ALLOW_MAIN_COMMIT; then
  BRANCH=$(git -C "$TARGET_DIR" branch --show-current 2>/dev/null)
  if [[ "$BRANCH" == "main" || "$BRANCH" == "master" ]]; then
    echo "[hook: protect-main] ERROR: Direct commit to '$BRANCH' is not allowed."
    echo ""
    echo "  Use /ship -m to commit directly to main, or create a feature branch:"
    echo "    git checkout -b feature/<name>"
    exit 2
  fi
fi

# Check for force-push to main/master
if [[ -n "$PUSH_SEGMENT" ]] && is_force_push "$PUSH_SEGMENT"; then
  FORCE_BRANCH=$(push_target_branch "$PUSH_SEGMENT")
  if [[ "$FORCE_BRANCH" == "main" || "$FORCE_BRANCH" == "master" ]]; then
    echo "[hook: protect-main] ERROR: Force-push to a protected branch is not allowed."
    echo ""
    echo "  Force-pushing to main/master can overwrite history and break other contributors."
    echo "  If you need to update the remote, use: git push --force-with-lease"
    exit 2
  fi
fi

# Pre-flight: block a plain push to any branch GitHub protects, on ANY repo —
# not just ones with a hardcoded main/master check. Uses the rules API (covers
# both classic branch protection AND the newer repository rulesets — the
# classic branches/{branch}/protection endpoint 404s for repos that only use
# rulesets, which would otherwise fail this check open). Best-effort: requires
# `gh` auth against a github.com remote; fails open if either is unavailable,
# since this is a safety net, not the sole guard.
if [[ -n "$PUSH_SEGMENT" ]] && ! is_force_push "$PUSH_SEGMENT"; then
  # ALLOW_PROTECTED_PUSH=1 is the explicit escape valve for a genuinely authorized bypass
  if ! has_bypass ALLOW_PROTECTED_PUSH; then
    PUSH_BRANCH=$(push_target_branch "$PUSH_SEGMENT")

    REMOTE_URL=$(git -C "$TARGET_DIR" remote get-url origin 2>/dev/null)
    if [[ -n "$PUSH_BRANCH" && "$REMOTE_URL" == *"github.com"* ]]; then
      OWNER_REPO=$(echo "$REMOTE_URL" | sed -E 's#.*github\.com[:/]##; s#\.git$##')
      if RULES=$(gh api "repos/${OWNER_REPO}/rules/branches/${PUSH_BRANCH}" 2>/dev/null) && echo "$RULES" | jq -e 'any(.[]; .type == "pull_request")' >/dev/null 2>&1; then
        echo "[hook: protect-main] ERROR: '$PUSH_BRANCH' on ${OWNER_REPO} requires changes via pull request."
        echo ""
        echo "  Push a feature branch instead and open a PR:"
        echo "    git checkout -b <type>/<scope>"
        echo "    git push -u origin <type>/<scope>"
        echo "    gh pr create"
        echo ""
        echo "  If this push is genuinely authorized to bypass this rule, set ALLOW_PROTECTED_PUSH=1."
        exit 2
      fi
    fi
  fi
fi

exit 0
