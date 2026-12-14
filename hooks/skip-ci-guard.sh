#!/usr/bin/env bash
# PreToolUse hook: blocks a git commit or gh pr merge whose message carries a
# marker that makes GitHub skip workflow runs.
# Exit 2 aborts the command before it executes and feeds stderr back to Claude.
# Any other non-zero exit is non-blocking in Claude Code — do not use it.
#
# Why: a commit message that merely mentions the marker (say, explaining why a
# release commit no longer uses it) still matches, so GitHub skipped CI on the
# PR and the Release run on main. Twice. Write "the CI-skip marker" instead.
#
# After stowing, make executable: chmod +x ~/.claude/hooks/skip-ci-guard.sh
set -uo pipefail

# Claude Code only reads stderr on exit 2, so route every message there.
exec 1>&2

INPUT=$(cat)
COMMAND=$(echo "$INPUT" | jq -r '.tool_input.command // empty' 2>/dev/null)

# GitHub's markers, matched case-insensitively as GitHub does:
# https://docs.github.com/en/actions/managing-workflow-runs/skipping-workflow-runs
MARKER='\[(skip ci|ci skip|no ci|skip actions|actions skip)\]|skip-checks:[[:space:]]*true'

# found <text>: prints the first marker in text, if any.
found() {
  grep -oiE "$MARKER" <<<"$1" | head -n 1
}

hit=$(found "$COMMAND")

# A message read from a file (-F, --file) is not in the command text.
if [[ -z "$hit" && "$COMMAND" =~ (^|[[:space:]])(-F[[:space:]]*|--file[=[:space:]])[[:space:]]*([^[:space:];&|]+) ]]; then
  msg_file="${BASH_REMATCH[3]}"
  msg_file="${msg_file%\"}"; msg_file="${msg_file#\"}"
  msg_file="${msg_file%\'}"; msg_file="${msg_file#\'}"
  if [[ "$msg_file" != /* && "$msg_file" != "-" ]]; then
    # shellcheck source=lib/target-dir.sh
    source "$(dirname "${BASH_SOURCE[0]}")/lib/target-dir.sh" &&
      msg_file="$(resolve_target_dir "$INPUT")/$msg_file"
  fi
  [[ -f "$msg_file" ]] && hit=$(found "$(cat "$msg_file")")
fi

[[ -z "$hit" ]] && exit 0

echo "[hook: skip-ci-guard] BLOCKED: the message contains \"$hit\", which skips CI."
echo ""
echo "  GitHub skips workflow runs for any commit whose message has this marker,"
echo "  even when it is only mentioned. Refer to it indirectly (\"the CI-skip"
echo "  marker\") and rerun. If skipping CI is really intended, ask the user to"
echo "  run the command themselves."
exit 2
