#!/usr/bin/env bash
# PostToolUse hook: validates conventional commit message format after git commit
# Exit 2 feeds stderr back to Claude, who can then amend the commit. The commit
# has already happened, so this warns rather than blocks. Any other non-zero
# exit never reaches Claude — do not use it.
#
# After stowing, make executable: chmod +x ~/.claude/hooks/commit-msg.sh
set -uo pipefail

# Claude Code only reads stderr on exit 2, so route every message there.
exec 1>&2

INPUT=$(cat)
COMMAND=$(echo "$INPUT" | jq -r '.tool_input.command // empty' 2>/dev/null)
LOG="$HOME/.claude/hooks/hook-debug.log"

# Only process git commit commands
[[ "$COMMAND" != *"git commit"* ]] && exit 0
# Skip --amend (already committed, user chose to amend intentionally)
[[ "$COMMAND" == *"--amend"* ]] && exit 0

# Skip if the git commit itself failed — the commit doesn't exist yet,
# so git log -1 would read the previous commit's message, not the attempted one.
EXIT_CODE=$(echo "$INPUT" | jq -r '.tool_response.exit_code // 0' 2>/dev/null)
if [[ "$EXIT_CODE" != "0" ]]; then
  echo "$(date -u +%FT%TZ) [hook: commit-msg] skipped: git commit exited $EXIT_CODE" >> "$LOG"
  exit 0
fi

echo "$(date -u +%FT%TZ) [hook: commit-msg] validating commit message" >> "$LOG"

# Get the actual subject line from the most recent commit
# shellcheck source=lib/target-dir.sh
source "$(dirname "${BASH_SOURCE[0]}")/lib/target-dir.sh" || exit 0
TARGET_DIR=$(resolve_target_dir "$INPUT")
SUBJECT=$(git -C "$TARGET_DIR" log -1 --pretty=%s 2>/dev/null)
[[ -z "$SUBJECT" ]] && exit 0

# Skip merge commits. `@commitlint/config-conventional` exempts them via
# commitlint's own defaultIgnores, so a repo's CI accepts exactly the message
# this hook would reject — `Merge branch 'main' into <branch>`, which git
# writes and which cannot be made conventional without lying about what the
# commit is. Warning on it trains the reader to ignore the hook.
#
# Detected by parent count rather than a `^Merge ` subject match, so a merge
# with a hand-written message is exempt too. Hit on 2026-12-17 resolving
# conflicts on sun-gis-python-tools#103, where CI's commitlint passed on the
# merge commit this hook flagged.
if git -C "$TARGET_DIR" rev-parse --verify --quiet HEAD^2 >/dev/null 2>&1; then
  echo "$(date -u +%FT%TZ) [hook: commit-msg] skipped: HEAD is a merge commit" >> "$LOG"
  exit 0
fi

# Conventional commits pattern: type(optional-scope)[!]: description
PATTERN='^(feat|fix|docs|style|refactor|perf|test|build|ci|chore|revert)(\([a-zA-Z0-9/_-]+\))?(!)?: .+'

if ! echo "$SUBJECT" | grep -qE "$PATTERN"; then
  echo "[hook: commit-msg] WARNING: Commit message does not follow Conventional Commits format."
  echo ""
  echo "  Got:      $SUBJECT"
  echo "  Expected: <type>(<scope>): <description>  (lowercase, no period, imperative mood)"
  echo "  Types:    feat|fix|docs|style|refactor|perf|test|build|ci|chore|revert"
  echo "  Breaking: append ! after type/scope and add BREAKING CHANGE: footer"
  echo "  Example:  feat(auth): add JWT token refresh"
  echo ""
  echo "  Fix with: git commit --amend -m \"<corrected message>\""
  exit 2
fi

# Check subject line length
if [[ ${#SUBJECT} -gt 72 ]]; then
  echo "[hook: commit-msg] WARNING: Commit subject is ${#SUBJECT} chars (max 72)."
  echo "  $SUBJECT"
  echo ""
  echo "  Shorten the subject and move details to the commit body."
  echo "  Fix with: git commit --amend"
  exit 2
fi

exit 0
