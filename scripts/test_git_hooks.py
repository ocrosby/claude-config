#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["pytest>=8"]
# ///
"""Tests for the git hooks: protect-main, commit-msg, conflict-check, and
skip-ci-guard.

Black-box: each test builds real git repos, feeds a hook the JSON Claude Code
sends on stdin, and asserts on the exit code and output. `gh` is stubbed because
the GitHub API is the system edge.

Run: scripts/test_git_hooks.py
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

HOOKS = Path(__file__).resolve().parent.parent / "hooks"
COMMIT = "git commit -m x"
FORCE_PUSH_MAIN = "git push --force origin main"


def git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-C", str(repo), *args],
        check=True,
        capture_output=True,
    )


def make_repo(path: Path, branch: str) -> Path:
    path.mkdir(parents=True)
    git(path, "init", "-q", "-b", branch)
    return path


def commit(repo: Path, message: str) -> None:
    git(repo, "commit", "-q", "--allow-empty", "-m", message)


@pytest.fixture
def env(tmp_path: Path) -> dict[str, str]:
    """Isolated HOME, and a gh stub reporting every branch as PR-protected."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    gh = bin_dir / "gh"
    gh.write_text('#!/bin/sh\necho \'[{"type":"pull_request"}]\'\n', encoding="utf-8")
    gh.chmod(0o755)
    home = tmp_path / "home"
    (home / ".claude" / "hooks").mkdir(parents=True)
    clean = {k: v for k, v in os.environ.items() if not k.startswith("ALLOW_")}
    return {**clean, "HOME": str(home), "PATH": f"{bin_dir}:{os.environ['PATH']}"}


@pytest.fixture
def main_repo(tmp_path: Path) -> Path:
    repo = make_repo(tmp_path / "main", "main")
    git(repo, "remote", "add", "origin", "https://github.com/example/repo.git")
    return repo


@pytest.fixture
def feature_repo(tmp_path: Path) -> Path:
    return make_repo(tmp_path / "feature", "feature")


@pytest.fixture
def not_a_repo(tmp_path: Path) -> Path:
    path = tmp_path / "norepo"
    path.mkdir()
    return path


def run_hook(
    hook: str,
    env: dict[str, str],
    command: str,
    cwd: Path | None,
    project_dir: Path,
    **extra_env: str,
) -> subprocess.CompletedProcess[str]:
    payload: dict[str, object] = {
        "tool_input": {"command": command},
        "tool_response": {"exit_code": 0},
    }
    if cwd is not None:
        payload["cwd"] = str(cwd)
    return subprocess.run(
        [str(HOOKS / hook)],
        input=json.dumps(payload),
        env={**env, "CLAUDE_PROJECT_DIR": str(project_dir), **extra_env},
        cwd=cwd or project_dir,
        capture_output=True,
        text=True,
        check=False,
    )


def test_commit_on_main_blocks_when_project_dir_is_elsewhere(
    env, main_repo, not_a_repo
):
    result = run_hook("protect-main.sh", env, COMMIT, main_repo, not_a_repo)
    assert result.returncode == 2
    assert "Direct commit to 'main'" in result.stderr
    assert result.stdout == ""


def test_commit_on_feature_allowed_when_project_dir_is_on_main(
    env, feature_repo, main_repo
):
    assert (
        run_hook("protect-main.sh", env, COMMIT, feature_repo, main_repo).returncode
        == 0
    )


def test_missing_cwd_falls_back_to_project_dir(env, main_repo):
    assert run_hook("protect-main.sh", env, COMMIT, None, main_repo).returncode == 2


def test_leading_cd_into_main_blocks(env, main_repo, feature_repo, not_a_repo):
    command = f"cd {main_repo} && {COMMIT}"
    assert (
        run_hook("protect-main.sh", env, command, feature_repo, not_a_repo).returncode
        == 2
    )


def test_leading_cd_into_feature_allowed(env, main_repo, feature_repo, not_a_repo):
    command = f"cd {feature_repo} && {COMMIT}"
    assert (
        run_hook("protect-main.sh", env, command, main_repo, not_a_repo).returncode == 0
    )


@pytest.mark.parametrize(
    "target",
    ["~/src/repo", "$HOME/src/repo", "${HOME}/src/repo", '"$HOME/src/repo"'],
)
def test_leading_cd_expands_home(env, feature_repo, not_a_repo, target):
    make_repo(Path(env["HOME"]) / "src" / "repo", "main")
    command = f"cd {target} && {COMMIT}"
    result = run_hook("protect-main.sh", env, command, feature_repo, not_a_repo)
    assert result.returncode == 2
    assert "Direct commit to 'main'" in result.stderr


@pytest.mark.parametrize(
    ("command", "want"),
    [
        (f"ALLOW_MAIN_COMMIT=1 {COMMIT}", 0),
        (f"ALLOW_MAIN_COMMIT=0 {COMMIT}", 2),
        ("git commit -m 'ALLOW_MAIN_COMMIT=1 git commit'", 2),
        (f"ALLOW_MAIN_COMMIT=1 {COMMIT} && {FORCE_PUSH_MAIN}", 2),
        ("git push origin main", 2),
        ("ALLOW_PROTECTED_PUSH=1 git push origin main", 0),
        (f"ALLOW_PROTECTED_PUSH=1 {FORCE_PUSH_MAIN}", 2),
    ],
)
def test_bypass_prefix(env, main_repo, not_a_repo, command, want):
    assert (
        run_hook("protect-main.sh", env, command, main_repo, not_a_repo).returncode
        == want
    )


@pytest.mark.parametrize(
    ("command", "variable"),
    [(COMMIT, "ALLOW_MAIN_COMMIT"), ("git push origin main", "ALLOW_PROTECTED_PUSH")],
)
def test_bypass_from_hook_environment(env, main_repo, not_a_repo, command, variable):
    result = run_hook(
        "protect-main.sh", env, command, main_repo, not_a_repo, **{variable: "1"}
    )
    assert result.returncode == 0


# The force-push check used to glob the whole command string for the force flag
# and for "main", so text anywhere in the tool call decided the verdict. A PR
# body describing ruff's force-exclude flag blocked an ordinary branch push.
PUSH_THEN_PR_BODY = (
    "git push -q -u origin feature | tail -2; "
    'gh pr create --body "adds --force-exclude to the gate"'
)


@pytest.mark.parametrize(
    "command",
    [
        PUSH_THEN_PR_BODY,
        'git push origin feature && echo "--force"',
        "git commit -m 'prefer --force-with-lease' && git push origin feature",
        'git push origin feature; gh pr create --body "--force-exclude on main"',
    ],
)
def test_force_flag_read_from_the_push_invocation_only(
    env, feature_repo, not_a_repo, command
):
    """Text after a command separator is not part of the push."""
    result = run_hook("protect-main.sh", env, command, feature_repo, not_a_repo)
    assert result.returncode == 0
    assert "Force-push" not in result.stderr


@pytest.mark.parametrize(
    "command",
    [
        "git push --force origin main",
        "git push -f origin master",
        "git push -qf origin main",
        "git push --force origin +main:main",
        "git push --force origin HEAD:main",
        "git push --force-if-includes origin main",
        # No refspec: the target is the checked-out branch. The old glob looked
        # for "main" in the command text, found none, and let this through --
        # the single most destructive shape the check exists to stop.
        "git push --force",
        "git push -f",
    ],
)
def test_force_push_to_main_blocks(env, main_repo, not_a_repo, command):
    result = run_hook("protect-main.sh", env, command, main_repo, not_a_repo)
    assert result.returncode == 2
    assert "Force-push to a protected branch" in result.stderr


@pytest.mark.parametrize("branch", ["fix/domain-model", "feature/maintenance", "remain"])
def test_force_push_to_branch_merely_containing_main_allowed(
    env, tmp_path, not_a_repo, branch
):
    """`fix/domain-model` is not main; the old substring glob said it was."""
    repo = make_repo(tmp_path / "named", branch)
    command = f"git push --force origin {branch}"
    result = run_hook("protect-main.sh", env, command, repo, not_a_repo)
    assert result.returncode == 0
    assert "Force-push" not in result.stderr


@pytest.mark.parametrize(
    "command",
    [
        "git push --force-with-lease origin main",
        "git push --force-with-lease=main origin main",
    ],
)
def test_force_with_lease_is_not_treated_as_force(env, main_repo, not_a_repo, command):
    """The hook recommends force-with-lease, so it must not block it as force.

    It still reaches the ruleset pre-flight, which is the check that should
    speak for a protected branch.
    """
    result = run_hook("protect-main.sh", env, command, main_repo, not_a_repo)
    assert "Force-push to a protected branch" not in result.stderr
    assert "requires changes via pull request" in result.stderr


@pytest.mark.parametrize(
    ("subject", "want", "needle"),
    [
        ("bad message", 2, "Conventional Commits"),
        ("fix(x): good message", 0, ""),
        ("fix(x): " + "a" * 80, 2, "max 72"),
    ],
)
def test_commit_msg_checks_repo_at_cwd(
    env, feature_repo, not_a_repo, subject, want, needle
):
    commit(feature_repo, subject)
    result = run_hook("commit-msg.sh", env, COMMIT, feature_repo, not_a_repo)
    assert result.returncode == want
    assert needle in result.stderr
    assert result.stdout == ""


def test_commit_msg_follows_leading_cd(env, feature_repo, not_a_repo):
    commit(feature_repo, "bad message")
    command = f"cd {feature_repo} && {COMMIT}"
    assert (
        run_hook("commit-msg.sh", env, command, not_a_repo, not_a_repo).returncode == 2
    )


def make_overlap(tmp_path: Path) -> Path:
    """Clone on a feature branch whose changed file also changed on origin/main."""
    origin = make_repo(tmp_path / "origin", "main")
    commit(origin, "chore: root")
    clone = tmp_path / "clone"
    subprocess.run(["git", "clone", "-q", str(origin), str(clone)], check=True)
    git(clone, "checkout", "-q", "-b", "feature")
    for repo, text in ((origin, "main\n"), (clone, "feature\n")):
        (repo / "shared.txt").write_text(text, encoding="utf-8")
        git(repo, "add", "shared.txt")
        commit(repo, "chore: change shared")
    return clone


def test_conflict_check_warns_for_repo_at_cwd(env, tmp_path, not_a_repo):
    clone = make_overlap(tmp_path)
    result = run_hook("conflict-check.sh", env, "git push", clone, not_a_repo)
    assert result.returncode == 0
    context = json.loads(result.stdout)["hookSpecificOutput"]["additionalContext"]
    assert "shared.txt" in context


def test_conflict_check_silent_without_repo(env, not_a_repo):
    result = run_hook("conflict-check.sh", env, "git push", not_a_repo, not_a_repo)
    assert (result.returncode, result.stdout) == (0, "")


@pytest.mark.parametrize(
    "command",
    [
        "git commit -m 'ci: fix the build [skip ci]'",
        'git commit -m "chore: bump" -m "[CI SKIP]"',
        "git commit -m 'docs: typo [no ci]'",
        "git commit -m 'ci: x [skip actions]'",
        "git commit -m 'ci: x [actions skip]'",
        "git commit -m \"$(cat <<'MSG'\nci: x\n\nskip-checks: true\nMSG\n)\"",
        "gh pr merge 5 --squash --subject 'ci: x' --body 'notes [skip ci]'",
    ],
)
def test_skip_ci_guard_blocks_marker_in_command(env, feature_repo, not_a_repo, command):
    result = run_hook("skip-ci-guard.sh", env, command, feature_repo, not_a_repo)
    assert result.returncode == 2
    assert "skips CI" in result.stderr
    assert result.stdout == ""


@pytest.mark.parametrize(
    "command",
    [
        "git commit -m 'ci: skip the release step when ci is green'",
        "git commit -m 'docs: explain skip-checks'",
        "gh pr merge 5 --squash --delete-branch",
    ],
)
def test_skip_ci_guard_allows_clean_messages(env, feature_repo, not_a_repo, command):
    assert (
        run_hook("skip-ci-guard.sh", env, command, feature_repo, not_a_repo).returncode
        == 0
    )


@pytest.mark.parametrize(
    ("body", "want"),
    [("ci: x\n\n[skip ci]\n", 2), ("ci: x\n\nplain body\n", 0)],
)
@pytest.mark.parametrize("flag", ["-F {}", "--file={}", "--file {}"])
def test_skip_ci_guard_reads_message_file(
    env, feature_repo, not_a_repo, body, want, flag
):
    (feature_repo / "msg.txt").write_text(body, encoding="utf-8")
    command = f"cd {feature_repo} && git commit {flag.format('msg.txt')}"
    assert (
        run_hook("skip-ci-guard.sh", env, command, not_a_repo, not_a_repo).returncode
        == want
    )


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-q", "-p", "no:cacheprovider"]))
