#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["pytest>=8"]
# ///
"""Tests for review_gate.py severity-section parsing.

Black-box: every test calls parse_findings with a realistic review-bot
comment body and asserts on the returned severity buckets. No internal
regex is referenced by name, so the parser can be rewritten freely as
long as the observable bucketing holds.

Run: scripts/test_review_gate.py
"""

from __future__ import annotations

import sys
from pathlib import Path
from textwrap import dedent

import pytest

sys.path.insert(0, str(Path(__file__).parent))
import review_gate  # noqa: E402 — sys.path must be set before this import


def test_plain_heading_opens_section():
    body = dedent("""\
        ## Critical
        - handler drops the error return
        """)
    assert review_gate.parse_findings(body)["critical"] == [
        "handler drops the error return"
    ]


@pytest.mark.parametrize(
    "heading",
    [
        "#### ⚠️ Minor",
        "#### :warning: Minor",
        "### **Minor**",
        "## \U0001f539 Consider",
    ],
)
def test_decorated_heading_opens_section(heading):
    """Emoji and bold markers between the # markers and the severity word.

    twc-mercury-reviewer emits "#### <emoji> Minor"; if the section never
    opens, every finding under it is silently invisible to the gate.
    """
    body = f"{heading}\n- prefer a set for the membership test\n"
    assert review_gate.parse_findings(body)["minor"] == [
        "prefer a set for the membership test"
    ]


def test_non_severity_heading_closes_section():
    """A deeper non-severity heading must not keep the section open.

    Otherwise bullets under "Strengths" get counted as open findings and
    the gate blocks a clean PR.
    """
    body = dedent("""\
        ## Critical
        - unbounded loop over request.items

        #### Strengths
        - clear naming throughout
        - good test coverage
        """)
    found = review_gate.parse_findings(body)
    assert found["critical"] == ["unbounded loop over request.items"]


def test_numbered_bullets_are_findings():
    """Bots differ: "- item", "* item" and "1. item" all occur."""
    body = dedent("""\
        ## Should Fix
        1. missing assertion on the postcondition
        2) cache has no size bound
        """)
    assert review_gate.parse_findings(body)["moderate"] == [
        "missing assertion on the postcondition",
        "cache has no size bound",
    ]


def test_continuation_lines_join_onto_previous_finding():
    body = dedent("""\
        ## Must Fix
        - query is built by string interpolation
          and the input is user-controlled
        """)
    assert review_gate.parse_findings(body)["critical"] == [
        "query is built by string interpolation and the input is user-controlled"
    ]


def test_clean_review_yields_no_findings():
    body = "## Review\n\nLooks good to me, no issues found.\n"
    assert review_gate.parse_findings(body) == {
        "critical": [],
        "moderate": [],
        "minor": [],
    }


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v"]))
