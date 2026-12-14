#!/usr/bin/env bash
# Sourced by git hooks. Not a hook itself, so it has no settings.json entry.

# resolve_target_dir <hook-input-json>
# Prints the directory a Bash tool call's git command actually operates on.
#
# A command commonly looks like `cd <other-repo> && git ...` when the git
# operation targets a repo other than the session's project dir (e.g. this
# session's cwd is ~/.claude but the git commands run against a sibling repo).
# Resolve the actual target dir instead of trusting CLAUDE_PROJECT_DIR blindly
# — otherwise branch checks silently run against the wrong repo and never fire.
# The hook input's cwd is where the command runs; the project dir is only a
# fallback because it stays fixed when the session moves between directories.
resolve_target_dir() {
  local input="$1" command cwd dir cd_path
  command=$(echo "$input" | jq -r '.tool_input.command // empty' 2>/dev/null)
  cwd=$(echo "$input" | jq -r '.cwd // empty' 2>/dev/null)
  dir="${cwd:-${CLAUDE_PROJECT_DIR:-.}}"
  if [[ "$command" =~ ^cd[[:space:]]+([^&]+)\&\& ]]; then
    cd_path="${BASH_REMATCH[1]}"
    cd_path="${cd_path%"${cd_path##*[![:space:]]}"}"
    cd_path="${cd_path%\"}"; cd_path="${cd_path#\"}"
    cd_path="${cd_path%\'}"; cd_path="${cd_path#\'}"
    # The shell would expand a leading ~ or $HOME before cd runs; do the
    # same, or `cd ~/repo && git commit` is checked against the wrong repo.
    case "$cd_path" in
      "~" | "~/"*) cd_path="${HOME}${cd_path#\~}" ;;
      '${HOME}'*) cd_path="${HOME}${cd_path#\$\{HOME\}}" ;;
      '$HOME'*) cd_path="${HOME}${cd_path#\$HOME}" ;;
    esac
    [[ -d "$cd_path" ]] && dir="$cd_path"
  fi
  printf '%s\n' "$dir"
}
