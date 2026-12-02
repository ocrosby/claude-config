#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# ///
"""Gate a PR merge on the review bot's current findings.

Reads a PR's comments and reviews with `gh`, parses the severity sections
(Critical / Moderate / Minor, or Must Fix / Should Fix / Consider) of every
post each bot made for the current head, and reports whether anything is
still open.

Findings and verdict can arrive as separate posts: twc-mercury-reviewer posts
its findings as an issue comment and its verdict ("Auto-approved: score 7/10")
as a review body seconds later. Reading only the newest post reads the verdict
and reports CLEAN over the findings under it, so all of the round's posts are
unioned. Posts older than the head commit are superseded and ignored — the bot
re-reviews on every push.

Exit codes
  0  clean: every bot's current review has no findings (or nothing reviews this
     repo at all -- no review check and no bot post)
  2  open findings: at least one bullet under a severity section
  3  cannot assess: a review is still running, errored, or older than the last
     commit (the bot re-reviews on every push; wait for it)

A review check that is still queued or in progress is exit 3 even when the bot
has posted nothing yet, and even when an earlier post looks clean -- "not
reviewed yet" must never read as "reviewed, nothing found".

Never decide to merge on exit 2 or 3. Fix the finding (a new commit triggers a
fresh review) or get the user's explicit decision to decline it, and reply on
the PR with the reason.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from datetime import datetime
from itertools import pairwise

SEVERITY_ALIASES = {
    "critical": "critical",
    "must fix": "critical",
    "moderate": "moderate",
    "should fix": "moderate",
    "minor": "minor",
    "consider": "minor",
}
# The two optional groups absorb whatever sits between the # markers and the
# severity word: `(?::[\w+-]+:\s*)*` eats GitHub emoji shortcodes (the raw
# comment body holds a literal ":warning:", not the rendered glyph), and
# `[\W_]*?` eats bold asterisks and literal Unicode emoji -- both forms of the
# "#### <warning> Minor" that twc-mercury-reviewer emits. Without them the
# section never opens and every finding under it is invisible to the gate,
# which reports CLEAN while criticals are still open.
HEADING = re.compile(
    r"^\s*(?:#{1,6}\s*)?(?::[\w+-]+:\s*)*[\W_]*?"
    r"(critical|must fix|moderate|should fix|minor|consider)\b[^\n]*$",
    re.IGNORECASE,
)
# Any other heading, or a bold-only line, closes the section that is open.
# Scoping this to "## " alone let a deeper non-severity heading (e.g.
# "#### Strengths") keep an earlier severity section open, so its bullets were
# counted as findings. HEADING is tried first, so a severity heading still
# opens a bucket rather than closing one.
ANY_HEADING = re.compile(r"^\s*(?:#{1,6}\s+\S|\*\*[^*]+\*\*\s*$)")
# Findings arrive as "- item", "* item" or "1. item" depending on the bot.
BULLET = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+\S")
BULLET_PREFIX = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+")
# A finding written as a bold-led paragraph rather than a list item, e.g.
# "**`path/to/file:61-65`** -- stale comment". Bullets are matched separately.
# A line that is *only* bold is a heading (above), not a finding.
BOLD_FINDING = re.compile(r"^\s*\*\*\S")
# "None", "n/a", "none found" under a severity heading is an empty bucket, not a finding.
EMPTY_BUCKET = re.compile(
    r"^\s*\**\s*(none|n/?a|nothing|no findings|none found)\b", re.IGNORECASE
)
STATUS_ONLY = re.compile(
    r"encountered an error|is reviewing|in progress|- \[ \]", re.IGNORECASE
)
NO_FINDINGS = re.compile(
    r"looks good|no issues found|no new issues|all prior findings", re.IGNORECASE
)
REVIEW_SHAPE = re.compile(r"review|issues|looks good", re.IGNORECASE)
# A rollup entry whose name/context looks like the review bot's own check. Only
# these gate; an unrelated slow check (Checkmarx, a deploy) must not block.
REVIEW_CHECK = re.compile(r"review", re.IGNORECASE)
# CheckRun.status / StatusContext.state values that mean "no verdict yet".
RUNNING = {"QUEUED", "IN_PROGRESS", "WAITING", "REQUESTED", "PENDING", "EXPECTED"}


def gh(*args: str) -> str:
    out = subprocess.run(["gh", *args], capture_output=True, text=True, check=False)
    assert out.returncode == 0, f"gh {' '.join(args)} failed: {out.stderr[:200]}"
    return out.stdout


def ts(value: str) -> datetime:
    return datetime.fromisoformat(value)


def parse_findings(body: str) -> dict[str, list[str]]:
    """Bullets under each severity heading; continuation lines are joined."""
    found: dict[str, list[str]] = {"critical": [], "moderate": [], "minor": []}
    current: str | None = None
    for line in body.split("\n"):
        m = HEADING.match(line)
        if m and len(line) < 140 and not BULLET.match(line):
            current = SEVERITY_ALIASES[m.group(1).lower()]
            continue
        # Any other heading, or a horizontal rule, closes the current section.
        # Scoping this to "## " alone let a deeper non-severity heading (e.g.
        # "#### Strengths") keep an earlier severity section open, so its
        # bullets were counted as findings.
        if ANY_HEADING.match(line) or line.strip() == "---":
            current = None
            continue
        if current is None:
            continue
        if EMPTY_BUCKET.match(line):
            continue
        if BULLET.match(line):
            found[current].append(BULLET_PREFIX.sub("", line).strip())
        elif BOLD_FINDING.match(line):
            found[current].append(line.strip())
        elif line.strip() and found[current] and not line.startswith("<!--"):
            found[current][-1] += " " + line.strip()
    return found


def running_review_checks(rollup: list[dict]) -> list[str]:
    """Names of review checks on the head that have not reported a verdict.

    A check run reports `status`; a legacy status context reports `state`. An
    entry with neither (Checkmarx posts name-only) has not started and is only
    held against the PR when its name says it is the review.
    """
    names = []
    for entry in rollup or []:
        name = entry.get("name") or entry.get("context") or ""
        if not REVIEW_CHECK.search(name):
            continue
        state = (entry.get("status") or entry.get("state") or "").upper()
        if state in RUNNING or not state:
            names.append(name)
    return names


def assess(items: list[tuple], last_commit: datetime) -> dict:
    """Reduce one bot's posts to a state and the findings still open.

    One review round can be spread across several posts. twc-mercury-reviewer
    posts its findings as an issue comment and its verdict as a review body
    seconds later, so reading only the newest post reads the verdict
    ("Auto-approved: score 7/10") and misses every finding under it. Every
    post from the current round is therefore parsed and the findings unioned.

    "Current round" is everything at or after the last commit: the bot
    re-reviews on each push, so earlier posts were answered by the commit
    that followed them and must not be resurrected here.

    Args:
        items: This bot's `(created_at, post_id, body)` posts, oldest first.
        last_commit: Commit time of the PR's head.

    Returns:
        A dict with `state` (none/pending/stale/current), `review_id`,
        and — when current — `findings` keyed by severity.
    """
    assert all(a[0] <= b[0] for a, b in pairwise(items)), (
        "items must be sorted oldest first"
    )

    completed = [
        i
        for i in items
        if not STATUS_ONLY.search(i[2][:400]) and REVIEW_SHAPE.search(i[2][:600])
    ]
    newest = items[-1] if items else None
    entry: dict = {"review_id": None, "state": "none"}

    if completed:
        latest_at, latest_id, _ = completed[-1]
        entry.update(review_id=latest_id, created_at=latest_at.isoformat())
        if latest_at < last_commit:
            # Stale blocks on its own (exit 3); its findings were answered by
            # the push that superseded it, so they are not reported.
            entry["state"] = "stale"
        else:
            entry["state"] = "current"
            round_posts = [i for i in completed if i[0] >= last_commit]
            findings: dict[str, list[str]] = {
                "critical": [],
                "moderate": [],
                "minor": [],
            }
            carrier = None
            for created, pid, body in round_posts:
                parsed = parse_findings(body)
                if any(parsed.values()) and carrier is None:
                    carrier = pid
                for sev, items_ in parsed.items():
                    # Dedupe: the verdict post may restate the comment's list.
                    findings[sev].extend(x for x in items_ if x not in findings[sev])
            entry["findings"] = findings
            entry["round_post_ids"] = [i[1] for i in round_posts]
            if carrier is not None:
                entry["review_id"] = carrier
            entry["clean_marker"] = any(
                NO_FINDINGS.search(i[2]) for i in round_posts
            ) and not any(findings.values())

    if (
        newest is not None
        and newest is not (completed[-1] if completed else None)
        and (not completed or newest[0] > completed[-1][0])
        and STATUS_ONLY.search(newest[2][:400])
    ):
        entry["state"] = "pending"
    return entry


def collect(repo: str, pr: int) -> dict:
    head = json.loads(
        gh(
            "pr",
            "view",
            str(pr),
            "--repo",
            repo,
            "--json",
            "headRefOid,commits,state,statusCheckRollup",
        )
    )
    last_commit = max(ts(c["committedDate"]) for c in head["commits"])
    comments = json.loads(gh("api", "--paginate", f"repos/{repo}/issues/{pr}/comments"))
    reviews = json.loads(gh("api", "--paginate", f"repos/{repo}/pulls/{pr}/reviews"))
    posts = []
    for c in comments:
        if c["user"]["type"] == "Bot":
            posts.append(
                (c["user"]["login"], ts(c["created_at"]), c["id"], c["body"] or "")
            )
    for r in reviews:
        if r["user"]["type"] == "Bot" and (r.get("body") or "").strip():
            posts.append(
                (r["user"]["login"], ts(r["submitted_at"]), r["id"], r["body"])
            )
    bots: dict[str, list] = {}
    for login, created, pid, body in sorted(posts, key=lambda p: p[1]):
        bots.setdefault(login, []).append((created, pid, body))
    report = []
    for login, items in bots.items():
        report.append({"bot": login, **assess(items, last_commit)})
    return {
        "pr": pr,
        "head": head["headRefOid"],
        "last_commit": last_commit.isoformat(),
        "running_checks": running_review_checks(head.get("statusCheckRollup", [])),
        "bots": report,
    }


def verdict(data: dict) -> tuple[int, str]:
    # Checked before anything else: while the review check is in flight there is
    # no verdict to read, whatever the bot has or has not posted so far.
    running = data.get("running_checks", [])
    if running:
        return 3, f"review check still running: {', '.join(running)}"
    reviewers = [b for b in data["bots"] if b["state"] != "none"]
    if not reviewers:
        return 0, "no bot review found (nothing to gate)"
    waiting = [b["bot"] for b in reviewers if b["state"] in ("pending", "stale")]
    if waiting:
        return 3, f"review pending or older than the last commit: {', '.join(waiting)}"
    open_n = sum(len(v) for b in reviewers for v in b.get("findings", {}).values())
    if open_n:
        return 2, f"{open_n} open finding(s) in the current review"
    return 0, "current review has no findings"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("pr", type=int)
    ap.add_argument("--repo", help="owner/name (default: current repo)")
    ap.add_argument("--json", action="store_true", help="print JSON only")
    args = ap.parse_args()
    repo = (
        args.repo
        or json.loads(gh("repo", "view", "--json", "nameWithOwner"))["nameWithOwner"]
    )
    data = collect(repo, args.pr)
    code, why = verdict(data)
    data["verdict"] = {0: "CLEAN", 2: "OPEN FINDINGS", 3: "CANNOT ASSESS"}[code]
    data["reason"] = why
    if args.json:
        print(json.dumps(data, indent=1))
        return code
    print(f"PR #{args.pr} {data['verdict']}: {why}")
    for b in data["bots"]:
        print(
            f"  {b['bot']}: {b['state']}"
            + (
                f" (review {b['review_id']} at {b.get('created_at', '')[:16]})"
                if b["review_id"]
                else ""
            )
        )
        for sev in ("critical", "moderate", "minor"):
            for item in b.get("findings", {}).get(sev, []):
                print(f"    [{sev}] {item[:160]}")
    return code


if __name__ == "__main__":
    sys.exit(main())
