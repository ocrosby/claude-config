#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["pytest>=8"]
# ///
"""Tests for hooks/code-freeze-guard.sh and scripts/code_freeze.py.

Black-box: each test builds a real git repo with a real origin remote, feeds the
hook the JSON Claude Code sends on stdin, and asserts on the exit code. Exit 2
is the only code that blocks a command in Claude Code, so that is what every
blocking assertion checks.

The freeze file's *presence* is the signal the guard reads, so tests point
CLAUDE_CODE_FREEZE_FILE at a tmpdir rather than writing into the real
~/.claude/code-freeze.json.

Run: scripts/test_code_freeze.py
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
HOOK = ROOT / "hooks" / "code-freeze-guard.sh"
CLI = ROOT / "scripts" / "code_freeze.py"

FREEZE_JSON = json.dumps(
    {"declared": "2026-12-18", "owners": ["Frozen-Org"], "reason": "test freeze"}
)


# ---------------------------------------------------------------------------
# Harness
# ---------------------------------------------------------------------------
def git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-C", str(repo), *args],
        check=True,
        capture_output=True,
    )


def make_repo(path: Path, remote: str | None, branch: str = "feature") -> Path:
    path.mkdir(parents=True)
    git(path, "init", "-q", "-b", branch)
    if remote:
        git(path, "remote", "add", "origin", remote)
    return path


@pytest.fixture
def env(tmp_path: Path) -> dict[str, str]:
    """Isolated HOME, and ALLOW_* cleared so a real one cannot leak in."""
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    clean = {k: v for k, v in os.environ.items() if not k.startswith("ALLOW_")}
    return {**clean, "HOME": str(home)}


@pytest.fixture
def freeze(tmp_path: Path) -> Path:
    path = tmp_path / "code-freeze.json"
    path.write_text(FREEZE_JSON, encoding="utf-8")
    return path


@pytest.fixture
def frozen_repo(tmp_path: Path) -> Path:
    return make_repo(
        tmp_path / "frozen_repo",
        "https://github.com/Frozen-Org/service-tests.git",
    )


@pytest.fixture
def personal(tmp_path: Path) -> Path:
    return make_repo(
        tmp_path / "personal", "https://github.com/other-owner/dotfiles.git"
    )


@pytest.fixture
def no_remote(tmp_path: Path) -> Path:
    return make_repo(tmp_path / "bare", None)


def run_guard(
    env: dict[str, str],
    command: str,
    cwd: Path,
    freeze_file: Path | None,
    **extra: str,
) -> subprocess.CompletedProcess[str]:
    payload = {"tool_input": {"command": command}, "cwd": str(cwd)}
    if freeze_file is not None:
        extra["CLAUDE_CODE_FREEZE_FILE"] = str(freeze_file)
    return subprocess.run(
        [str(HOOK)],
        input=json.dumps(payload),
        env={**env, "CLAUDE_PROJECT_DIR": str(cwd), **extra},
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )


def out(r: subprocess.CompletedProcess[str]) -> str:
    return r.stdout + r.stderr


# ---------------------------------------------------------------------------
# Blocking
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "command",
    [
        "git push origin feature",
        "git push -u origin feature",
        "git push --tags",
        "git push --force-with-lease origin feature",
        "gh pr create --fill",
        "gh pr merge 12 --merge --delete-branch",
        "gh pr ready 12",
        "gh release create v1.0.0 --generate-notes",
        "gh release upload v1.0.0 dist/thing.tgz",
        "gh api repos/Frozen-Org/x/merges -X POST",
        "gh api repos/Frozen-Org/x/pulls/1/merge --method PUT",
    ],
)
def test_blocks_publishing_to_a_frozen_owner(env, frozen_repo, freeze, command) -> None:
    r = run_guard(env, command, frozen_repo, freeze)
    assert r.returncode == 2, f"{command!r} should be blocked\n{out(r)}"
    assert "code freeze" in out(r).lower()


def test_block_message_names_the_owner_and_how_to_lift(
    env, frozen_repo, freeze
) -> None:
    """The message has to be actionable, since Claude sees only stderr."""
    r = run_guard(env, "git push origin feature", frozen_repo, freeze)
    text = out(r)
    assert "Frozen-Org" in text
    assert "code_freeze.py off" in text
    assert "ALLOW_FROZEN_PUSH=1" in text
    assert "test freeze" in text, "the declared reason should be surfaced"


def test_compound_command_is_still_caught(env, frozen_repo, freeze) -> None:
    """`git commit && git push` must not slip through on the commit."""
    r = run_guard(
        env, "git commit -m 'feat: x' && git push origin feature", frozen_repo, freeze
    )
    assert r.returncode == 2, out(r)


def test_cd_into_a_frozen_repo_is_caught(env, frozen_repo, personal, freeze) -> None:
    """The session's cwd is not necessarily the repo the command targets."""
    r = run_guard(env, f"cd {frozen_repo} && git push origin feature", personal, freeze)
    assert r.returncode == 2, out(r)


# ---------------------------------------------------------------------------
# Scope
# ---------------------------------------------------------------------------
def test_personal_repo_stays_pushable(env, personal, freeze) -> None:
    """The freeze is scoped to an owner, not to this machine."""
    r = run_guard(env, "git push origin feature", personal, freeze)
    assert r.returncode == 0, out(r)


def test_no_freeze_file_allows_everything(env, frozen_repo, tmp_path) -> None:
    r = run_guard(env, "git push origin feature", frozen_repo, tmp_path / "absent.json")
    assert r.returncode == 0, out(r)


def test_custom_owner_list_is_honoured(env, frozen_repo, tmp_path) -> None:
    other = tmp_path / "other.json"
    other.write_text('{"owners":["SomeOtherOrg"]}', encoding="utf-8")
    r = run_guard(env, "git push origin feature", frozen_repo, other)
    assert r.returncode == 0, out(r)


def test_no_owner_list_freezes_every_owner(env, personal, tmp_path) -> None:
    """There is no built-in owner default, so 'no owners' must mean 'all'.

    The alternative -- defaulting to one hard-coded organisation -- puts a
    company name in the script and makes an unparseable owner list silently
    narrow the freeze to that org, which is the fail-open direction.
    """
    anyone = tmp_path / "anyone.json"
    anyone.write_text('{"declared":"2026-12-18"}', encoding="utf-8")
    r = run_guard(env, "git push origin feature", personal, anyone)
    assert r.returncode == 2, out(r)
    assert "names no owners" in out(r)


def test_empty_owner_list_freezes_every_owner(env, personal, tmp_path) -> None:
    empty_list = tmp_path / "empty-list.json"
    empty_list.write_text('{"owners":[]}', encoding="utf-8")
    r = run_guard(env, "git push origin feature", personal, empty_list)
    assert r.returncode == 2, out(r)


def test_no_owner_list_still_allows_local_work(env, personal, tmp_path) -> None:
    """Widening the freeze must not start blocking commits."""
    anyone = tmp_path / "anyone.json"
    anyone.write_text("{}", encoding="utf-8")
    r = run_guard(env, "git commit -m 'feat: x'", personal, anyone)
    assert r.returncode == 0, out(r)


def test_owner_match_is_case_insensitive(env, tmp_path, freeze) -> None:
    """GitHub owners are case-insensitive; so is this check."""
    repo = make_repo(tmp_path / "lower", "git@github.com:frozen-org/x.git")
    r = run_guard(env, "git push origin feature", repo, freeze)
    assert r.returncode == 2, out(r)


def test_ssh_remote_is_recognised(env, tmp_path, freeze) -> None:
    repo = make_repo(tmp_path / "ssh", "git@github.com:Frozen-Org/charts.git")
    r = run_guard(env, "git push origin feature", repo, freeze)
    assert r.returncode == 2, out(r)


def test_non_github_remote_is_out_of_scope(env, tmp_path, freeze) -> None:
    """A GitLab or internal remote has no GitHub owner to match."""
    repo = make_repo(tmp_path / "gl", "https://gitlab.example.com/Frozen-Org/x.git")
    r = run_guard(env, "git push origin feature", repo, freeze)
    assert r.returncode == 2, "indeterminate owner must fail closed, not open"


def test_repo_flag_overrides_the_directory(env, personal, freeze) -> None:
    """`gh pr merge -R frozen/repo` from a personal checkout must still block."""
    r = run_guard(
        env,
        "gh pr merge 5 -R Frozen-Org/python-tools --merge",
        personal,
        freeze,
    )
    assert r.returncode == 2, out(r)


def test_repo_flag_long_form_overrides_the_directory(env, personal, freeze) -> None:
    r = run_guard(env, "gh pr create --repo Frozen-Org/charts --fill", personal, freeze)
    assert r.returncode == 2, out(r)


def test_push_to_an_explicit_url_is_caught(env, personal, freeze) -> None:
    """A URL push resolves its owner from the URL, not the local origin."""
    r = run_guard(
        env,
        "git push https://github.com/Frozen-Org/charts.git HEAD:main",
        personal,
        freeze,
    )
    assert r.returncode == 2, out(r)


# ---------------------------------------------------------------------------
# Fail closed
# ---------------------------------------------------------------------------
def test_indeterminate_owner_blocks(env, no_remote, freeze) -> None:
    """'I could not tell whose repo this is' must not mean 'go ahead'."""
    r = run_guard(env, "git push origin feature", no_remote, freeze)
    assert r.returncode == 2
    assert "could not be determined" in out(r)


def test_malformed_freeze_file_still_blocks(env, frozen_repo, tmp_path) -> None:
    """A corrupt file must widen the freeze, never resolve to 'not frozen'."""
    bad = tmp_path / "bad.json"
    bad.write_text("{ not json at all", encoding="utf-8")
    r = run_guard(env, "git push origin feature", frozen_repo, bad)
    assert r.returncode == 2, out(r)
    # Exit 2 is the only code Claude reads as "blocked"; a corrupt file once
    # ended the guard on jq's own exit status instead.
    assert "code freeze" in out(r).lower()


def test_empty_freeze_file_still_blocks(env, frozen_repo, tmp_path) -> None:
    empty = tmp_path / "empty.json"
    empty.write_text("", encoding="utf-8")
    r = run_guard(env, "git push origin feature", frozen_repo, empty)
    assert r.returncode == 2, out(r)


# ---------------------------------------------------------------------------
# What a freeze must NOT block
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "command",
    [
        "git status",
        "git commit -m 'feat: local work continues'",
        "git checkout -b feature/x",
        "git fetch origin",
        "git log --oneline -5",
        "git stash push -u -m wip",
        "gh pr list",
        "gh pr view 12",
        "gh pr diff 12",
        "gh api repos/Frozen-Org/x/commits",
        "gh run list",
        "ls -la",
        "pytest tests/",
    ],
)
def test_local_and_readonly_work_is_untouched(
    env, frozen_repo, freeze, command
) -> None:
    """A code freeze gates publishing, not working."""
    r = run_guard(env, command, frozen_repo, freeze)
    assert r.returncode == 0, f"{command!r} should be allowed\n{out(r)}"


def test_prose_mentioning_push_does_not_trip_the_guard(
    env, frozen_repo, freeze
) -> None:
    """Regression guard for the 2026-12-17 class of bug in protect-main.sh.

    Globbing the whole command text meant a heredoc PR body or a commit message
    could trip a flag check. The guard narrows to the invocation segment, so
    prose that merely names a blocked command stays allowed.
    """
    r = run_guard(
        env,
        "git commit -m 'docs: explain when to git push during a freeze'",
        frozen_repo,
        freeze,
    )
    assert r.returncode == 0, out(r)


def test_writing_a_file_that_mentions_push_is_allowed(env, frozen_repo, freeze) -> None:
    r = run_guard(env, "echo 'run gh pr create later' > notes.txt", frozen_repo, freeze)
    assert r.returncode == 0, out(r)


# ---------------------------------------------------------------------------
# Bypass
# ---------------------------------------------------------------------------
def test_bypass_prefix_allows_the_command(env, frozen_repo, freeze) -> None:
    """The escape valve works. settings.json is what makes it prompt a human."""
    r = run_guard(
        env, "ALLOW_FROZEN_PUSH=1 git push origin feature", frozen_repo, freeze
    )
    assert r.returncode == 0, out(r)


def test_bypass_prefix_works_for_gh(env, frozen_repo, freeze) -> None:
    r = run_guard(
        env, "ALLOW_FROZEN_PUSH=1 gh pr merge 12 --merge", frozen_repo, freeze
    )
    assert r.returncode == 0, out(r)


def test_bypass_mentioned_in_prose_does_not_bypass(env, frozen_repo, freeze) -> None:
    """Naming the variable in a commit message must not disable the guard."""
    r = run_guard(
        env,
        "git commit -m 'docs: ALLOW_FROZEN_PUSH=1 git is the escape valve' && "
        "git push origin feature",
        frozen_repo,
        freeze,
    )
    assert r.returncode == 2, out(r)


# ---------------------------------------------------------------------------
# The CLI
# ---------------------------------------------------------------------------
def run_cli(env: dict[str, str], *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(CLI), *args], env=env, capture_output=True, text=True, check=False
    )


def test_cli_on_status_off_roundtrip(env) -> None:
    freeze_file = Path(env["HOME"]) / ".claude" / "code-freeze.json"

    assert run_cli(env, "status").returncode == 2, "no freeze yet"

    r = run_cli(env, "on", "--reason", "Q4 release", "--until", "2027-01-05")
    assert r.returncode == 0, out(r)
    assert freeze_file.exists()

    s = run_cli(env, "status")
    assert s.returncode == 0
    assert "CODE FREEZE IN EFFECT" in s.stdout
    assert "Q4 release" in s.stdout

    f = run_cli(env, "off")
    assert f.returncode == 0, out(f)
    assert not freeze_file.exists(), "lifting must remove the file, not flip a flag"

    archives = list(
        (Path(env["HOME"]) / ".claude" / "code-freeze-history").glob("*.json")
    )
    assert archives, "a lifted freeze should be archived, not discarded"
    assert json.loads(archives[0].read_text())["reason"] == "Q4 release"


def test_cli_on_is_idempotent(env) -> None:
    """Re-declaring must not silently overwrite the original reason and date."""
    run_cli(env, "on", "--reason", "first")
    r = run_cli(env, "on", "--reason", "second")
    assert r.returncode == 0
    assert "Already frozen" in r.stdout
    freeze_file = Path(env["HOME"]) / ".claude" / "code-freeze.json"
    assert json.loads(freeze_file.read_text())["reason"] == "first"


def test_cli_off_without_a_freeze_is_not_an_error(env) -> None:
    r = run_cli(env, "off")
    assert r.returncode == 0
    assert "No code freeze" in r.stdout


def test_cli_on_without_owner_covers_everything_and_says_so(env) -> None:
    """No --owner is a valid, maximal freeze -- but it must not be a surprise."""
    r = run_cli(env, "on", "--reason", "all hands")
    assert r.returncode == 0, out(r)
    freeze_file = Path(env["HOME"]) / ".claude" / "code-freeze.json"
    assert json.loads(freeze_file.read_text())["owners"] == []
    assert "any" in r.stdout.lower(), r.stdout

    s = run_cli(env, "status")
    assert s.returncode == 0
    assert "every owner" in s.stdout


def test_cli_custom_owners(env) -> None:
    r = run_cli(env, "on", "--owner", "OrgOne", "--owner", "OrgTwo")
    assert r.returncode == 0, out(r)
    freeze_file = Path(env["HOME"]) / ".claude" / "code-freeze.json"
    assert json.loads(freeze_file.read_text())["owners"] == ["OrgOne", "OrgTwo"]


def test_cli_file_is_what_the_guard_reads(env, frozen_repo) -> None:
    """End to end: the CLI declares it, the hook honours it, the CLI lifts it."""
    freeze_file = Path(env["HOME"]) / ".claude" / "code-freeze.json"

    run_cli(env, "on", "--reason", "integration")
    blocked = run_guard(env, "git push origin feature", frozen_repo, freeze_file)
    assert blocked.returncode == 2, out(blocked)

    run_cli(env, "off")
    allowed = run_guard(env, "git push origin feature", frozen_repo, freeze_file)
    assert allowed.returncode == 0, out(allowed)


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-q"]))
