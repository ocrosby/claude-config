#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["pytest>=8"]
# ///
"""Tests for review_gate.py.

Three layers. End to end: each test runs the real review_gate.py as a
subprocess against a fake `gh` on PATH, and asserts on the process exit code --
the thing callers actually branch on. `gh` is the system edge (it needs a
network and a real PR), so it is faked; nothing inside review_gate.py is
mocked. The fake `gh` emulates `--json` field selection, so a test can tell
whether the script actually asked GitHub for a field.

Per-bot reduction: `assess()` is a pure function with a documented contract,
so the round-boundary and findings-union cases are driven against it directly.

Severity parsing: `parse_findings` is pure too, so each case feeds it a real
review body -- the shapes the bots actually post -- and asserts on the buckets.
A false negative is the expensive direction: a missed finding reads as CLEAN
and the merge proceeds.

Run: scripts/test_review_gate.py
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import datetime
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
        # The exit code is the assertion target -- 2 and 3 are expected.
        check=False,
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


# --- Per-bot reduction (assess) ------------------------------------

sys.path.insert(0, str(Path(__file__).parent))
import review_gate

COMMIT = datetime.fromisoformat("2026-12-04T10:30:00Z")


def at(hhmm: str) -> datetime:
    return datetime.fromisoformat(f"2026-12-04T{hhmm}:00Z")


FINDINGS_COMMENT = """## ⚠️ Issues

**Moderate** (should address):

- `lib/pws/clients.py:169` — `_post` returns silently on any 2xx without
  inspecting the response body.

**Minor** (nice to have):

- `lib/pws/models.py:64` — wire format on a frozen domain dataclass.
- The PR description says no hand-rolled client ships. One does.

---

The credential-masking design is sound.

<!-- review-score: 7 -->
"""

APPROVAL_REVIEW = "✅ Auto-approved: Claude review score 7/10 meets threshold (7/10)."

CLEAN_COMMENT = "## Review\n\nNo new issues found in the diff. Looks good.\n"

IN_PROGRESS = "Claude is reviewing this PR...\n\n- [ ] Read the diff\n"


def assess(posts):
    """Reduce (time, id, body) posts for one bot against COMMIT."""
    return review_gate.assess(posts, COMMIT)


def total(entry):
    return sum(len(v) for v in entry.get("findings", {}).values())


class TestFindingsSplitAcrossPosts:
    def test_findings_comment_is_not_masked_by_a_later_approval_review(self):
        """The regression: the verdict and the findings are separate posts.

        twc-mercury-reviewer posts its findings as an issue comment and its
        verdict as a review body. The verdict is newer, so taking only the
        newest post reported CLEAN on a review holding three findings.
        """
        # Arrange
        posts = [
            (at("10:45"), 111, FINDINGS_COMMENT),
            (at("10:46"), 222, APPROVAL_REVIEW),
        ]

        # Act
        entry = assess(posts)

        # Assert
        assert entry["state"] == "current"
        assert total(entry) == 3
        assert len(entry["findings"]["moderate"]) == 1
        assert len(entry["findings"]["minor"]) == 2
        assert entry["review_id"] == 111, "should point at the post with findings"

    def test_verdict_blocks_when_the_comment_carries_findings(self):
        # Arrange
        entry = assess(
            [
                (at("10:45"), 111, FINDINGS_COMMENT),
                (at("10:46"), 222, APPROVAL_REVIEW),
            ]
        )

        # Act
        code, why = review_gate.verdict({"bots": [{"bot": "b", **entry}]})

        # Assert
        assert code == 2
        assert "3 open finding" in why

    def test_the_same_finding_in_both_posts_counts_once(self):
        # Arrange
        posts = [
            (at("10:45"), 111, FINDINGS_COMMENT),
            (at("10:46"), 222, FINDINGS_COMMENT),
        ]

        # Act
        entry = assess(posts)

        # Assert
        assert total(entry) == 3


class TestCleanAndSupersededRounds:
    def test_approval_with_no_findings_anywhere_is_clean(self):
        # Arrange
        posts = [
            (at("10:45"), 111, CLEAN_COMMENT),
            (at("10:46"), 222, APPROVAL_REVIEW),
        ]

        # Act
        entry = assess(posts)

        # Assert
        assert entry["state"] == "current"
        assert total(entry) == 0
        assert review_gate.verdict({"bots": [{"bot": "b", **entry}]})[0] == 0

    def test_findings_from_before_the_last_commit_are_not_resurrected(self):
        """They were addressed by the commit that followed them."""
        # Arrange
        posts = [
            (at("09:00"), 111, FINDINGS_COMMENT),
            (at("10:45"), 222, CLEAN_COMMENT),
        ]

        # Act
        entry = assess(posts)

        # Assert
        assert entry["state"] == "current"
        assert total(entry) == 0


class TestNotAssessable:
    def test_a_review_older_than_the_last_commit_is_stale(self):
        # Arrange / Act
        entry = assess([(at("09:00"), 111, CLEAN_COMMENT)])

        # Assert
        assert entry["state"] == "stale"
        assert review_gate.verdict({"bots": [{"bot": "b", **entry}]})[0] == 3

    def test_an_in_progress_post_after_the_review_is_pending(self):
        # Arrange / Act
        entry = assess(
            [
                (at("10:45"), 111, CLEAN_COMMENT),
                (at("10:50"), 222, IN_PROGRESS),
            ]
        )

        # Assert
        assert entry["state"] == "pending"
        assert review_gate.verdict({"bots": [{"bot": "b", **entry}]})[0] == 3

    def test_no_post_that_looks_like_a_review_is_not_a_reviewer(self):
        # Arrange / Act
        entry = assess([(at("10:45"), 111, "Thanks for the contribution!")])

        # Assert
        assert entry["state"] == "none"


# --- Finding parser (parse_findings) --------------------------------
#
# Black-box over the parser alone. A false negative is the expensive
# direction: a missed finding reads as CLEAN and the merge proceeds. The
# bodies below are real bot output the parser used to report as clean.

parse_findings = review_gate.parse_findings


def total_findings(body: str) -> int:
    return sum(len(v) for v in parse_findings(body).values())


# --- regressions: sun-oapi-acceptance-tests #400, 2026-12-02 -----------------
# Emoji between the heading marker and the severity word, and the finding
# written as a bold-led paragraph rather than a list item. Both defeated the
# parser, which reported CLEAN on a Critical finding.
EMOJI_HEADING_BOLD_PARAGRAPH = """### Code Review for PR #400

## ⚠️ Critical Issue

**`jenkins/jobs.yaml:61-65`** — Outdated comment contradicts the code change

This comment states "NOT YET CREATED on the controller" but the job now exists.

---

## ✅ Positive Findings

**CLAUDE.md updates are accurate and comprehensive:**
- Line 95: Correctly clarifies that each controller has its own OAPI view
"""


def test_emoji_decorated_heading_is_recognized():
    assert "critical" in parse_findings(EMOJI_HEADING_BOLD_PARAGRAPH)
    assert parse_findings(EMOJI_HEADING_BOLD_PARAGRAPH)["critical"], (
        "emoji between '##' and 'Critical' must not hide the section"
    )


def test_bold_paragraph_finding_is_counted():
    critical = parse_findings(EMOJI_HEADING_BOLD_PARAGRAPH)["critical"]
    assert len(critical) == 1
    assert "jenkins/jobs.yaml:61-65" in critical[0]


def test_positive_findings_section_contributes_nothing():
    # The bullet under "Positive Findings" is not a severity bucket.
    assert total_findings(EMOJI_HEADING_BOLD_PARAGRAPH) == 1


# --- the clean case must stay clean: #399, same day --------------------------
CLEAN_REVIEW = """### Code Review: PR #399

#### Summary
Reviewed the diff across 3 feature files.

#### Findings
✅ **No issues found.**

**Changes verified:**
- **Semantic correctness:** K→C updates are correct per PR description
- **Consistency:** All three temperature products updated uniformly
"""


def test_clean_review_reports_no_findings():
    assert total_findings(CLEAN_REVIEW) == 0


def test_bold_lead_outside_a_severity_section_is_not_a_finding():
    # "**Changes verified:**" is bold-led but sits under no severity heading.
    assert parse_findings(CLEAN_REVIEW)["minor"] == []


# --- bucket shapes -----------------------------------------------------------
def test_plain_bullets_still_parse():
    body = """## Must Fix
- `a.py:1` broken

## Consider
- `b.py:2` nicer
"""
    found = parse_findings(body)
    assert len(found["critical"]) == 1
    assert len(found["minor"]) == 1


def test_explicitly_empty_bucket_is_not_a_finding():
    body = """## Moderate
None

## Minor
N/A
"""
    assert total_findings(body) == 0


def test_bold_severity_heading_without_hashes_still_parses():
    body = """**Critical**

**`c.py:3`** — wrong
"""
    assert len(parse_findings(body)["critical"]) == 1


# --- Severity parsing: emoji shortcodes, numbered bullets, section
# --- boundaries (sun-qa-wiremock#66) ---------------------------------

# --- the regression that prompted these tests ----------------------------


def test_emoji_decorated_heading_still_opens_the_section() -> None:
    body = "#### ⚠️ Minor\n\n1. **sed unescaped** (line 237): would break on a slash.\n"
    assert review_gate.parse_findings(body)["minor"] == [
        "**sed unescaped** (line 237): would break on a slash."
    ]


def test_shortcode_decorated_heading_still_opens_the_section() -> None:
    """GitHub renders ":warning:" but the API returns it verbatim.

    A bot that writes the shortcode rather than the glyph hits the same
    invisible-section bug as the emoji case above.
    """
    body = "#### :warning: Minor\n\n1. unescaped sed on line 237.\n"
    assert review_gate.parse_findings(body)["minor"] == ["unescaped sed on line 237."]


def test_numbered_findings_are_counted() -> None:
    body = "### Must Fix\n\n1. first problem\n2. second problem\n"
    assert review_gate.parse_findings(body)["critical"] == [
        "first problem",
        "second problem",
    ]


def test_a_praise_section_after_findings_is_not_counted() -> None:
    """A non-severity heading must close the open section.

    Scoping the reset to "## " alone let "#### Strengths" inherit an earlier
    severity bucket, so compliments were scored as findings.
    """
    body = (
        "#### ⚠️ Minor\n\n1. the one real finding\n\n"
        "#### ✅ Strengths\n\n1. nice error handling\n2. good fallback\n"
    )
    found = review_gate.parse_findings(body)
    assert found["minor"] == ["the one real finding"]
    assert total_findings(body) == 1


def test_praise_before_findings_is_not_counted() -> None:
    body = (
        "#### ✅ Strengths\n\n1. clean migration\n2. clear errors\n\n"
        "#### ⚠️ Minor\n\n1. the one real finding\n"
    )
    assert total_findings(body) == 1


# --- shapes that already worked, pinned so the fix did not widen them -----


@pytest.mark.parametrize(
    "heading,bucket",
    [
        ("## Critical", "critical"),
        ("**Must Fix**", "critical"),
        ("### Moderate", "moderate"),
        ("#### Should Fix", "moderate"),
        ("## Minor", "minor"),
        ("### Consider", "minor"),
    ],
)
def test_severity_aliases_map_to_buckets(heading: str, bucket: str) -> None:
    found = review_gate.parse_findings(f"{heading}\n\n- a finding\n")
    assert found[bucket] == ["a finding"]


def test_dash_and_star_bullets_both_count() -> None:
    body = "## Minor\n\n- dash item\n* star item\n"
    assert total_findings(body) == 2


def test_continuation_lines_join_the_preceding_bullet() -> None:
    body = "## Minor\n\n- first line\n  wrapped onto a second\n"
    assert review_gate.parse_findings(body)["minor"] == [
        "first line wrapped onto a second"
    ]


def test_a_clean_review_yields_nothing() -> None:
    body = (
        "## Code Review\n\n### Overview\nLooks good to me.\n\n"
        "No issues found. Nice work.\n"
    )
    assert total_findings(body) == 0


def test_prose_mentioning_a_severity_word_opens_nothing() -> None:
    """The word alone must not open a section, or ordinary prose leaks in."""
    body = "## Summary\n\nNo critical issues were found here.\n\n- just a list item\n"
    assert total_findings(body) == 0


def test_horizontal_rule_closes_the_section() -> None:
    body = "## Minor\n\n- counted\n\n---\n\n- not counted\n"
    assert review_gate.parse_findings(body)["minor"] == ["counted"]


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v"]))
