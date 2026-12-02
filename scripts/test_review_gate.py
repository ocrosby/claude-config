"""Black-box tests for review_gate's finding parser.

The parser decides whether a PR may be merged, so a false negative is the
expensive direction: a missed finding reads as "CLEAN" and the merge proceeds.
Both cases below are real bot output that the parser used to report as clean.
"""

import importlib.util
import pathlib

_spec = importlib.util.spec_from_file_location(
    "review_gate", pathlib.Path(__file__).with_name("review_gate.py")
)
review_gate = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(review_gate)

parse_findings = review_gate.parse_findings


def total(body: str) -> int:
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
    assert total(EMOJI_HEADING_BOLD_PARAGRAPH) == 1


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
    assert total(CLEAN_REVIEW) == 0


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
    assert total(body) == 0


def test_bold_severity_heading_without_hashes_still_parses():
    body = """**Critical**

**`c.py:3`** — wrong
"""
    assert len(parse_findings(body)["critical"]) == 1
