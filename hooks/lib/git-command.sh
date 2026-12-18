#!/usr/bin/env bash
# Sourced by git/gh hooks. Not a hook itself, so it has no settings.json entry.
#
# Shared command-text parsing. Written for bash 3.2, which is what macOS ships
# as /bin/bash and what `#!/usr/bin/env bash` resolves to there -- no ${var,,},
# no associative arrays, no mapfile.

# _strip_env_prefix <prefix>
# Removes trailing `VAR=value ` assignments from a command prefix, so
# `ALLOW_X=1 git push` is recognised as git sitting at a command position.
_strip_env_prefix() {
  local p="$1" trimmed last
  while : ; do
    trimmed="${p%"${p##*[![:space:]]}"}"
    last="${trimmed##*[[:space:];&|({]}"
    case "$last" in
      [A-Za-z_]*=*) ;;
      *) break ;;
    esac
    p="${trimmed%"$last"}"
  done
  printf '%s' "$p"
}

# _at_command_boundary <prefix>
# True when a token starting right after <prefix> would be read by the shell as
# the start of a command: nothing before it, or a command separator, optionally
# with environment assignments in between.
_at_command_boundary() {
  local p="$1"
  p="${p%"${p##*[![:space:]]}"}"
  [[ -z "$p" ]] && return 0
  p=$(_strip_env_prefix "$p")
  p="${p%"${p##*[![:space:]]}"}"
  [[ -z "$p" ]] && return 0
  case "$p" in
    *';' | *'&' | *'|' | *'(' | *'{' | *$'\n') return 0 ;;
  esac
  return 1
}

# _inside_quotes <prefix>
# True when <prefix> leaves an unclosed quote, meaning whatever follows sits
# inside a quoted string rather than being a command.
#
# This is the check that stops a commit message or a heredoc PR body from being
# read as an invocation. A backslash-escaped quote neither opens nor closes.
_inside_quotes() {
  local p="$1" i ch prev="" in_s=0 in_d=0
  for (( i = 0; i < ${#p}; i++ )); do
    ch="${p:i:1}"
    if [[ "$prev" == "\\" ]]; then prev=""; continue; fi
    case "$ch" in
      "'") [[ $in_d -eq 0 ]] && in_s=$(( 1 - in_s )) ;;
      '"') [[ $in_s -eq 0 ]] && in_d=$(( 1 - in_d )) ;;
    esac
    prev="$ch"
  done
  [[ $in_s -eq 1 || $in_d -eq 1 ]]
}

# command_segment <command-text> <needle>
# Prints the text of a single real invocation of <needle>: everything after it
# up to the first command separator. Returns 1 when <needle> never appears at a
# command position outside quotes.
#
# Why this is not a glob over the whole command: every check used to match the
# full command text, so any text anywhere in the tool call could trip it -- a
# heredoc PR body, a commit message, a filename. A `gh pr create` body
# describing ruff's force-exclude flag blocked an ordinary non-force branch push
# on 2026-12-17, and then blocked the commit that fixed it, because the patch
# quotes the flag.
#
# For a guard that blocks on the mere presence of the needle, a bare substring
# match is worse still: `git commit -m 'docs: when to git push'` would be
# refused as a push. Hence the command-position and quote checks.
command_segment() {
  local text="$1" needle="$2"
  local after prefix remaining rounds=0

  remaining="$text"
  while [[ "$remaining" == *"$needle"* ]]; do
    after="${remaining#*"$needle"}"
    # Everything in the original text that precedes this occurrence.
    prefix="${text:0:$(( ${#text} - ${#after} - ${#needle} ))}"

    if _at_command_boundary "$prefix" && ! _inside_quotes "$prefix"; then
      after="${after%%$'\n'*}"
      after="${after%%&&*}"
      after="${after%%;*}"
      after="${after%%|*}"
      printf '%s' "$after"
      return 0
    fi

    remaining="$after"
    rounds=$(( rounds + 1 ))
    # A command cannot hold more occurrences than it has characters.
    [[ $rounds -gt ${#text} ]] && break
  done
  return 1
}

# github_owner_from_url <remote-url>
# Prints the owner for a github.com remote, or nothing for any other host.
# Handles https://github.com/owner/repo(.git) and git@github.com:owner/repo(.git).
github_owner_from_url() {
  local url="$1" path
  [[ "$url" == *github.com* ]] || return 1
  path=$(printf '%s' "$url" | sed -E 's#.*github\.com[:/]+##; s#\.git$##')
  [[ "$path" == */* ]] || return 1
  printf '%s' "${path%%/*}"
}

# repo_flag_owner <segment>
# Prints the owner from an explicit `-R owner/repo` or `--repo owner/repo` on a
# gh invocation. gh honours these in place of the current directory's repo, so a
# directory-based check alone would miss `gh pr merge -R other/repo`.
repo_flag_owner() {
  local seg="$1" tok prev="" val=""
  for tok in $seg; do
    case "$prev" in
      -R | --repo) val="$tok"; break ;;
    esac
    case "$tok" in
      --repo=*) val="${tok#--repo=}"; break ;;
      -R=*) val="${tok#-R=}"; break ;;
    esac
    prev="$tok"
  done
  [[ -n "$val" ]] || return 1
  val="${val#https://github.com/}"
  [[ "$val" == */* ]] || return 1
  printf '%s' "${val%%/*}"
}

# push_url_owner <segment>
# Prints the owner when a push names a github URL directly rather than a remote
# name (`git push https://github.com/owner/repo HEAD`). Without this, a URL push
# resolves its owner from the current directory's origin, a different repo.
push_url_owner() {
  local seg="$1" tok
  for tok in $seg; do
    case "$tok" in
      -*) continue ;;
      *github.com*) github_owner_from_url "$tok" && return 0 ;;
    esac
  done
  return 1
}
