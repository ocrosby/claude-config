#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["pytest>=8"]
# ///
"""Tests for review_gate.py.

Black-box: each test runs the real review_gate.py as a subprocess against a
fake `gh` on PATH, and asserts on the process exit code — the thing callers
actually branch on. `gh` is the system edge (it needs a network and a real
PR), so it is faked; nothing inside review_gate.py is mocked or inspected.

The fake `gh` emulates `--json` field selection, so a test can tell whether
the script actually asked GitHub for a field rather than just whether the
field was available.

Run: scripts/test_review_gate.py
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

GATE = Path(__file__).parent / "review_gate.py"

CLEAN = 0
OPEN_FINDINGS = 2
CANNOT_ASSESS = 3

COMMIT_DATE = "2026-12-08T13:40:00Z"
POST_DATE = "2026-12-08T13:51:00Z"

APPROVED_BODY = "✅ Auto-approved: Claude review score 8/10 meets threshold (7/10)."

FAKE_GH = '''#!/usr/bin/env python3
"""Minimal `gh` stand-in: answers from CANNED_DIR, honouring --json selection."""
import json, os, sys

args = sys.argv[1:]
canned = json.loads((open(os.environ["CANNED_DIR"] + "/canned.json")).read())

if args[:2] == ["repo", "view"]:
    print(json.dumps({"nameWithOwner": "owner/repo"}))
elif args[:2] == ["pr", "view"]:
    fields = args[args.index("--json") + 1].split(",")
    print(json.dumps({k: canned["pr"][k] for k in fields if k in canned["pr"]}))
elif args[0] == "api":
    target = args[-1]
    key = "reviews" if target.endswith("/reviews") else "comments"
    print(json.dumps(canned[key]))
else:
    sys.stderr.write("fake gh: unhandled %r\\n" % (args,))
    sys.exit(1)
'''


def bot_post(body: str, pid: int = 1) -> dict:
    return {
        "user": {"type": "Bot", "login": "twc-mercury-reviewer[bot]"},
        "created_at": POST_DATE,
        "submitted_at": POST_DATE,
        "id": pid,
        "body": body,
    }


def check(name: str, status: str | None, conclusion: str | None = None) -> dict:
    return {"name": name, "status": status, "conclusion": conclusion}


def run_gate(
    tmp_path: Path,
    *,
    checks: list[dict] | None = None,
    comments: list[dict] | None = None,
    reviews: list[dict] | None = None,
) -> subprocess.CompletedProcess:
    """Run the real gate against a fake `gh` serving the given PR state."""
    canned = {
        "pr": {
            "headRefOid": "bf426afbf397be48b2d84c7a6002528c8c90ff46",
            "state": "OPEN",
            "commits": [{"committedDate": COMMIT_DATE}],
            "statusCheckRollup": checks or [],
        },
        "comments": comments or [],
        "reviews": reviews or [],
    }
    (tmp_path / "canned.json").write_text(json.dumps(canned))

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    gh = bin_dir / "gh"
    gh.write_text(FAKE_GH)
    gh.chmod(0o755)

    env = {
        **os.environ,
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "CANNED_DIR": str(tmp_path),
    }
    return subprocess.run(
        [sys.executable, str(GATE), "154", "--repo", "owner/repo"],
        capture_output=True,
        text=True,
        env=env,
    )


def test_running_review_check_with_no_post_yet_cannot_be_assessed(tmp_path):
    """The bug: an in-flight review and no post is NOT 'nothing to gate'.

    Reproduces fastly-acceptance-tests#154, where the gate was run seconds
    after the PR was opened: claude-review was IN_PROGRESS and the bot had
    posted nothing, so the gate reported CLEAN and a caller could have
    merged straight past the review it exists to wait for.
    """
    out = run_gate(
        tmp_path,
        checks=[
            check("claude-review / claude-review", "IN_PROGRESS"),
            check("unittest", "COMPLETED", "SUCCESS"),
        ],
    )
    assert out.returncode == CANNOT_ASSESS, out.stdout + out.stderr
    assert "CLEAN" not in out.stdout


def test_queued_review_check_cannot_be_assessed(tmp_path):
    out = run_gate(tmp_path, checks=[check("claude-review / claude-review", "QUEUED")])
    assert out.returncode == CANNOT_ASSESS, out.stdout + out.stderr


def test_pending_status_context_review_cannot_be_assessed(tmp_path):
    """A legacy status context reports `state`, not `status`."""
    out = run_gate(
        tmp_path,
        checks=[{"context": "claude-review", "state": "PENDING"}],
    )
    assert out.returncode == CANNOT_ASSESS, out.stdout + out.stderr


def test_running_review_check_overrides_an_earlier_clean_post(tmp_path):
    """A re-review in flight supersedes the post it will replace."""
    out = run_gate(
        tmp_path,
        checks=[check("claude-review / claude-review", "IN_PROGRESS")],
        reviews=[bot_post(APPROVED_BODY)],
    )
    assert out.returncode == CANNOT_ASSESS, out.stdout + out.stderr


def test_completed_review_with_no_findings_is_clean(tmp_path):
    """PR #154's real end state: review done on the head, nothing open."""
    out = run_gate(
        tmp_path,
        checks=[check("claude-review / claude-review", "COMPLETED", "SUCCESS")],
        reviews=[bot_post(APPROVED_BODY)],
    )
    assert out.returncode == CLEAN, out.stdout + out.stderr
    assert "no findings" in out.stdout


def test_open_minor_finding_is_not_clean(tmp_path):
    body = "## Review\n\n### Minor\n\n- The comment block could be shorter.\n"
    out = run_gate(
        tmp_path,
        checks=[check("claude-review / claude-review", "COMPLETED", "SUCCESS")],
        reviews=[bot_post(body)],
    )
    assert out.returncode == OPEN_FINDINGS, out.stdout + out.stderr


def test_repo_with_no_review_bot_at_all_is_clean(tmp_path):
    """Unchanged behaviour: nothing reviews this repo, so there is nothing to gate."""
    out = run_gate(tmp_path, checks=[check("unittest", "COMPLETED", "SUCCESS")])
    assert out.returncode == CLEAN, out.stdout + out.stderr
    assert "nothing to gate" in out.stdout


def test_unrelated_check_without_a_status_does_not_block(tmp_path):
    """Checkmarx reports name-only with null status; it is not a review check."""
    out = run_gate(
        tmp_path,
        checks=[
            check("Checkmarx", None, None),
            check("claude-review / claude-review", "COMPLETED", "SUCCESS"),
        ],
        reviews=[bot_post(APPROVED_BODY)],
    )
    assert out.returncode == CLEAN, out.stdout + out.stderr


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v"]))
