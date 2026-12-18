#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# ///
"""Declare, lift, or inspect a code freeze.

The freeze is a single file, ~/.claude/code-freeze.json. Its *presence* is what
hooks/code-freeze-guard.sh reads: while it exists, every command that would
publish code to a frozen owner's repos is blocked, in any directory and any
clone. There is deliberately no `active: false` field -- a freeze you can switch
off by editing one boolean is a freeze a typo can lift.

Exit codes: 0 success (and, for `status`, frozen), 1 usage error,
2 `status` found no freeze. So `code_freeze.py status` is usable as a test.
"""

from __future__ import annotations

import json
import shutil
import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from _lib import cli as _cli  # noqa: E402  # type: ignore[import-not-found]

FREEZE_FILE = Path.home() / ".claude" / "code-freeze.json"
ARCHIVE_DIR = Path.home() / ".claude" / "code-freeze-history"

# There is deliberately no default owner list. Baking one in would put a
# specific organisation's name in this script, and would make a freeze file
# whose owner list failed to parse silently narrow to that one org. An empty
# owner list means the freeze covers EVERY owner -- see the matching
# fail-closed branch in hooks/code-freeze-guard.sh.
ALL_OWNERS_LABEL = "every owner (the freeze file names none)"

EXAMPLES = """\
Examples:
  code_freeze.py on --reason "Q4 release freeze" --until 2027-01-05
  code_freeze.py on --owner my-org --owner another-org
  code_freeze.py status
  code_freeze.py off

While frozen, these are blocked for a frozen owner's repos: git push,
gh pr create / merge / ready, gh release create / upload, and gh api with a
mutating method. Local commits and branches are never blocked.
"""


def cmd_on(args) -> int:
    if FREEZE_FILE.exists():
        existing = _read()
        print(f"Already frozen since {existing.get('declared', 'unknown')}.")
        print(f"  Owners: {', '.join(existing.get('owners', []))}")
        if existing.get("reason"):
            print(f"  Reason: {existing['reason']}")
        print(f"\nTo change it, lift it first: {Path(__file__).name} off")
        return 0

    payload = {
        "declared": date.today().isoformat(),
        "owners": args.owner or [],
        "reason": args.reason or "",
        "expected_lift": args.until or "",
    }
    FREEZE_FILE.parent.mkdir(parents=True, exist_ok=True)
    FREEZE_FILE.write_text(json.dumps(payload, indent=2) + "\n")
    print(f"Code freeze declared. {FREEZE_FILE}")
    print(f"  Owners: {', '.join(payload['owners']) or ALL_OWNERS_LABEL}")
    if not payload["owners"]:
        print("  No --owner was given, so this freeze blocks publishing to any")
        print("  repository, personal ones included. Re-declare with --owner to")
        print("  scope it.")
    if payload["reason"]:
        print(f"  Reason: {payload['reason']}")
    if payload["expected_lift"]:
        print(f"  Expected lift: {payload['expected_lift']}")
    print("\nBlocked for these owners: git push, gh pr create/merge/ready,")
    print("gh release create/upload, gh api with a mutating method.")
    print("Local commits and branches are unaffected.")
    return 0


def cmd_off(args) -> int:
    if not FREEZE_FILE.exists():
        print("No code freeze is in effect.")
        return 0
    payload = _read()
    # Archive rather than discard: "when was the freeze, and why" is the
    # question asked afterwards, and deleting the file is the only way to lift.
    ARCHIVE_DIR.mkdir(parents=True, exist_ok=True)
    stamp = payload.get("declared") or date.today().isoformat()
    archive = ARCHIVE_DIR / f"{stamp}-lifted-{date.today().isoformat()}.json"
    payload["lifted"] = date.today().isoformat()
    archive.write_text(json.dumps(payload, indent=2) + "\n")
    FREEZE_FILE.unlink()
    print(f"Code freeze lifted. Archived to {archive}")
    return 0


def cmd_status(args) -> int:
    if not FREEZE_FILE.exists():
        print("No code freeze is in effect. Pushes are allowed.")
        return 2
    payload = _read()
    owners = payload.get("owners") or []
    print(f"CODE FREEZE IN EFFECT since {payload.get('declared', 'unknown')}.")
    print(f"  Owners: {', '.join(owners) or ALL_OWNERS_LABEL}")
    if payload.get("reason"):
        print(f"  Reason: {payload['reason']}")
    if payload.get("expected_lift"):
        print(f"  Expected lift: {payload['expected_lift']}")
    print(f"  File: {FREEZE_FILE}")
    if not shutil.which("jq"):
        print("\n  WARNING: jq is not on PATH. The guard hook needs it to read")
        print("  this file's owner list, and without it the freeze widens to")
        print("  every owner rather than narrowing to none.")
    return 0


def _read() -> dict:
    """Parse the freeze file, tolerating a malformed one.

    Callers must not treat an unreadable file as "not frozen" -- the guard
    keys off the file's existence precisely so a corrupt file still blocks.
    """
    try:
        data = json.loads(FREEZE_FILE.read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def main(argv: list[str] | None = None) -> int:
    parser = _cli.make_parser(__doc__, examples=EXAMPLES)
    sub = parser.add_subparsers(dest="action", required=True)

    on = sub.add_parser("on", help="declare a code freeze")
    on.add_argument("--reason", help="why the freeze is in place")
    on.add_argument("--until", help="expected lift date, e.g. 2027-01-05")
    on.add_argument(
        "--owner",
        action="append",
        help="GitHub owner to freeze (repeatable; omit to freeze every owner)",
    )
    on.set_defaults(func=cmd_on)

    sub.add_parser("off", help="lift the freeze and archive it").set_defaults(
        func=cmd_off
    )
    sub.add_parser("status", help="report the current freeze").set_defaults(
        func=cmd_status
    )

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
