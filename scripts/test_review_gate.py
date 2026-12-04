#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["pytest>=8"]
# ///
"""Tests for review_gate.py's per-bot reduction.

Run: scripts/test_review_gate.py
"""

from __future__ import annotations

import sys
from datetime import datetime
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
import review_gate  # noqa: E402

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

APPROVAL_REVIEW = (
    "✅ Auto-approved: Claude review score 7/10 meets threshold (7/10)."
)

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


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v"]))
