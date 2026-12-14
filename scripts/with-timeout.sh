#!/usr/bin/env bash
# with-timeout.sh — run a command, killing it and everything it started if it
# outlives a time limit.
#
# Usage:
#   with-timeout.sh <seconds> <command> [args...]
#   with-timeout.sh 60 go run ./probe
#
# Exit status: the command's own status, or 124 if it was killed (the same
# convention as GNU timeout(1), which macOS does not ship).
#
# Why not `perl -e 'alarm N; exec @ARGV'`: that delivers SIGALRM to the
# command, and Go programs ignore SIGALRM unless they ask for it, so a hung
# Go binary keeps running. `go run` also starts the compiled binary as a
# child of the `go` tool. This runs the command in its own process group and
# sends SIGKILL to the whole group, which stops both.
set -uo pipefail

if [[ $# -lt 2 || ! "$1" =~ ^[1-9][0-9]*$ ]]; then
  echo "usage: with-timeout.sh <seconds> <command> [args...]" >&2
  exit 2
fi

exec perl -e '
  my $limit = shift;
  my $pid = fork;
  die "with-timeout: fork: $!\n" unless defined $pid;
  if ($pid == 0) {
    setpgrp(0, 0);
    exec @ARGV or die "with-timeout: exec $ARGV[0]: $!\n";
  }
  $SIG{ALRM} = sub {
    kill "KILL", -$pid;
    print STDERR "with-timeout: killed after ${limit}s: @ARGV\n";
    exit 124;
  };
  alarm $limit;
  waitpid($pid, 0);
  exit($? & 127 ? 128 + ($? & 127) : $? >> 8);
' "$@"
