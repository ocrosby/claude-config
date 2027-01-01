#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# ///
"""Survey every repo under a multi-repo clone root and report portfolio-wide trends.

Answers the questions a `CLAUDE.md` repo map has to keep current — which repos
are active, what the build entrypoint is, which toolchains and CI shapes
recur, which checkouts are dirty, and which directories are not repos at all —
in one pass instead of N per-repo tool calls.

Complements the single-repo scripts: git_status.py is one repo's snapshot and
audit_repo.py is one repo's history health. This one only looks across repos,
and deliberately stays shallow per repo so a 100-repo root stays cheap.

Emits a human-readable report by default, or the raw per-repo records with
--json so a caller can re-aggregate.
"""

from __future__ import annotations

import json
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from _lib import cli as _cli  # noqa: E402  # type: ignore[import-not-found]
from _lib import git as _git  # noqa: E402  # type: ignore[import-not-found]

# Cap on directories examined in one run. The root is external input (an
# arbitrary directory someone points us at), so the walk is bounded rather
# than trusting it to be a sane clone root.
MAX_DIRS = 2000

# Timeout for any single git invocation. A corrupt or huge repo must not
# stall a whole-portfolio survey.
GIT_TIMEOUT = 20.0

# Commits sampled per repo when tallying conventional-commit types.
COMMIT_SAMPLE = 200

# filename -> the fact its presence establishes.
MARKERS = {
    "go.mod": "go",
    "go.work": "go-workspace",
    "Taskfile.yml": "task",
    "Taskfile.yaml": "task",
    "Makefile": "make",
    "justfile": "just",
    "pyproject.toml": "python",
    "uv.lock": "uv",
    "poetry.lock": "poetry",
    "requirements.txt": "pip",
    "package.json": "node",
    "pnpm-lock.yaml": "pnpm",
    "yarn.lock": "yarn",
    "bun.lockb": "bun",
    "package-lock.json": "npm",
    "Cargo.toml": "rust",
    "Dockerfile": "docker",
    "docker-compose.yml": "compose",
    "CLAUDE.md": "claude-md",
    "LEARNINGS.md": "learnings",
    "TODO.md": "todo",
    "README.md": "readme",
    ".golangci.yml": "golangci",
    ".golangci.yaml": "golangci",
    "ruff.toml": "ruff",
    ".pre-commit-config.yaml": "pre-commit",
    "stylua.toml": "stylua",
    ".luacheckrc": "luacheck",
    "mise.toml": "mise",
    ".tool-versions": "asdf",
    "renovate.json": "renovate",
    "commitlint.config.js": "commitlint",
    ".commitlintrc.yaml": "commitlint",
    "codecov.yml": "codecov",
    "catalog-info.yaml": "backstage",
    "openapi.yaml": "openapi",
    "openapi.json": "openapi",
    "tsconfig.json": "typescript",
    "Chart.yaml": "helm",
    "kustomization.yaml": "kustomize",
    ".mcp.json": "mcp-project-scope",
    "hugo.toml": "hugo",
}

ADR_DIRS = ("adr", "adrs", "decisions", "architecture")
TEST_DIRS = ("tests", "test", "spec", "features")

# Conventional-commit types. Anything else found in a subject line is drift
# worth reporting rather than copying.
VALID_TYPES = {
    "feat",
    "fix",
    "docs",
    "style",
    "refactor",
    "perf",
    "test",
    "build",
    "ci",
    "chore",
    "revert",
}


def _first_group(path: Path, pattern: str) -> str | None:
    """Return the first regex group matched in `path`'s text, or None."""
    import re

    if not path.exists():
        return None
    try:
        m = re.search(pattern, path.read_text(errors="replace"), re.M)
    except OSError:
        return None
    return m.group(1) if m else None


def _targets(path: Path, pattern: str) -> list[str]:
    """Return every first-group match of `pattern` in `path`, in file order."""
    import re

    if not path.exists():
        return []
    try:
        return re.findall(pattern, path.read_text(errors="replace"), re.M)
    except OSError:
        return []


def survey_repo(d: Path, since: str) -> dict:
    """Collect one directory's facts. Cheap: no full-history walks.

    `since` is a git date expression (e.g. '90.days') bounding the activity
    count. Returns a record whose 'is_git' key tells the caller whether the
    git-derived fields are meaningful.
    """
    assert d.is_dir(), f"survey_repo needs a directory, got {d}"
    assert since, "since must be a non-empty git date expression"

    info: dict = {"repo": d.name, "is_git": (d / ".git").exists()}

    try:
        names = {p.name for p in d.iterdir()}
    except OSError:
        names = set()

    info["markers"] = sorted({v for k, v in MARKERS.items() if k in names})
    info["fly"] = sorted(
        n for n in names if n.startswith("fly") and n.endswith(".toml")
    )

    if info["is_git"]:
        g = lambda a: _git.run(a, cwd=d, timeout=GIT_TIMEOUT).strip()  # noqa: E731
        info["last_commit"] = g(["log", "-1", "--format=%cs"])
        info["commits_window"] = g(["rev-list", "--count", f"--since={since}", "HEAD"])
        info["commits_total"] = g(["rev-list", "--count", "HEAD"])
        info["default_branch"] = g(
            ["symbolic-ref", "--short", "refs/remotes/origin/HEAD"]
        ).replace("origin/", "")
        info["current_branch"] = g(["branch", "--show-current"])
        info["dirty"] = bool(g(["status", "--porcelain"]))
        info["local_branches"] = g(
            ["for-each-ref", "--format=%(refname:short)", "refs/heads"]
        ).split()

        types: Counter = Counter()
        for line in g(["log", f"-{COMMIT_SAMPLE}", "--format=%s"]).splitlines():
            head = line.split(":")[0].split("(")[0].strip().lower()
            if head and len(head) < 12 and head.isalpha():
                types[head] += 1
        info["commit_types"] = dict(types.most_common(8))

    wf = d / ".github" / "workflows"
    info["workflows"] = sorted(p.name for p in wf.glob("*.y*ml")) if wf.is_dir() else []

    cd = d / ".claude"
    if cd.is_dir():
        try:
            info["dot_claude"] = sorted(p.name for p in cd.iterdir())
        except OSError:
            pass

    docs = d / "docs"
    if docs.is_dir():
        info["docs_md"] = len(list(docs.rglob("*.md")))
        info["has_adr"] = any((docs / n).is_dir() for n in ADR_DIRS)

    info["test_dirs"] = [t for t in TEST_DIRS if (d / t).is_dir()]

    for tf in ("Taskfile.yml", "Taskfile.yaml"):
        t = _targets(d / tf, r"^  ([a-z][a-z0-9:_-]*):\s*$")
        if t:
            info["task_targets"] = t
            break
    mk = _targets(d / "Makefile", r"^([a-z][a-z0-9_-]*):")
    if mk:
        info["make_targets"] = mk

    gv = _first_group(d / "go.mod", r"^go (\S+)")
    if gv:
        info["go_version"] = gv
    pv = _first_group(d / "pyproject.toml", r'requires-python\s*=\s*"([^"]+)"')
    if pv:
        info["python_version"] = pv

    return info


def collect(root: Path, since: str) -> list[dict]:
    """Survey every immediate subdirectory of `root`, skipping dotfiles."""
    assert root.is_dir(), f"{root} is not a directory"
    out: list[dict] = []
    for d in sorted(root.iterdir()):
        if len(out) >= MAX_DIRS:
            print(
                f"warning: stopped at MAX_DIRS={MAX_DIRS}; {root} has more",
                file=sys.stderr,
            )
            break
        if d.is_dir() and not d.name.startswith("."):
            out.append(survey_repo(d, since))
    return out


def _counter_block(title: str, counts: Counter, top: int = 30) -> list[str]:
    """Render a Counter as an indented, count-sorted block."""
    lines = [f"== {title} =="]
    lines += [f"  {v:>4}  {k}" for k, v in counts.most_common(top)]
    return lines + [""]


def render(records: list[dict], since: str, top: int) -> str:
    """Build the human-readable trend report."""
    repos = [r for r in records if r["is_git"]]
    non_repos = [r for r in records if not r["is_git"]]

    def window(r: dict) -> int:
        try:
            return int(r.get("commits_window") or 0)
        except ValueError:
            return 0

    active = sorted((r for r in repos if window(r) > 0), key=window, reverse=True)

    L: list[str] = []
    L.append(
        f"{len(records)} directories | {len(repos)} git repos | "
        f"{len(non_repos)} not repos | {len(active)} active since {since}"
    )
    L.append("")

    if non_repos:
        L.append("== NOT GIT REPOS (nothing to branch or push) ==")
        L.append("  " + " ".join(r["repo"] for r in non_repos))
        L.append("")

    L += _counter_block(
        "MARKERS (all repos)", Counter(m for r in repos for m in r["markers"]), top
    )
    L += _counter_block(
        "MARKERS (active only)", Counter(m for r in active for m in r["markers"]), top
    )
    L += _counter_block(
        "WORKFLOWS", Counter(w for r in records for w in r.get("workflows", [])), top
    )

    ctypes: Counter = Counter()
    for r in records:
        ctypes.update(r.get("commit_types") or {})
    L += _counter_block(f"COMMIT TYPES (last {COMMIT_SAMPLE}/repo)", ctypes, top)
    drift = sorted(set(ctypes) - VALID_TYPES)
    if drift:
        L.append(f"  non-conventional types in use (do not copy): {' '.join(drift)}")
        L.append("")

    L += _counter_block(
        "TASKFILE TARGETS",
        Counter(t for r in records for t in r.get("task_targets", [])),
        top,
    )
    L += _counter_block(
        "MAKEFILE TARGETS",
        Counter(t for r in records for t in r.get("make_targets", [])),
        top,
    )
    L += _counter_block(
        "go directive", Counter(r["go_version"] for r in records if r.get("go_version"))
    )
    L += _counter_block(
        "requires-python",
        Counter(r["python_version"] for r in records if r.get("python_version")),
    )
    L += _counter_block(
        "default branch",
        Counter(r.get("default_branch") or "(unset)" for r in repos),
    )

    fan = Counter(
        b
        for r in repos
        for b in r.get("local_branches", [])
        if b not in ("main", "master")
    )
    shared = [(b, n) for b, n in fan.most_common() if n > 1]
    if shared:
        L.append("== FAN-OUT: same branch name in >1 repo ==")
        L += [f"  {n:>4}  {b}" for b, n in shared[:top]]
        L.append("")

    fly = [r for r in records if r.get("fly")]
    if fly:
        L.append("== FLY APPS ==")
        L += [f"  {len(r['fly']):>4}  {r['repo']}: {' '.join(r['fly'])}" for r in fly]
        L.append("")

    messy = [
        r
        for r in repos
        if r.get("dirty")
        or (r.get("current_branch") or "main") not in ("main", "master")
    ]
    if messy:
        L.append(f"== NOT ON CLEAN main ({len(messy)}/{len(repos)}) ==")
        L += [
            f"  {r['repo']:<34} branch={r.get('current_branch') or '(detached)':<38}"
            f" dirty={str(bool(r.get('dirty'))).lower()}"
            for r in messy
        ]
        L.append("")

    L.append("== ACTIVE REPOS ==")
    for r in active:
        L.append(
            f"  {window(r):>5}/win  total={r.get('commits_total', '?'):>5}  "
            f"{r['repo']:<32} last={r.get('last_commit', '?')}  "
            f"{','.join(r['markers'])}"
        )
    L.append("")

    docsy = sorted(
        (r for r in records if r.get("docs_md")),
        key=lambda r: -r["docs_md"],
    )
    if docsy:
        L.append("== DOCS VOLUME (docs/*.md, adr=has ADR dir) ==")
        L += [
            f"  {r['docs_md']:>4}  {r['repo']:<34} adr={str(bool(r.get('has_adr'))).lower()}"
            for r in docsy[:top]
        ]
        L.append("")

    have = sorted(r["repo"] for r in records if "claude-md" in r["markers"])
    missing = sorted(r["repo"] for r in active if "claude-md" not in r["markers"])
    L.append(f"== CLAUDE.md: {len(have)} repos ==")
    L.append("  " + " ".join(have))
    if missing:
        L.append("  MISSING in active repos:")
        L.append("  " + " ".join(missing))
    L.append("")

    return "\n".join(L)


def main() -> int:
    parser = _cli.make_parser(
        __doc__,
        examples=(
            "Examples:\n"
            "  scripts/survey_workspace.py --root ~/src/github.com/jedi-knights\n"
            "  scripts/survey_workspace.py --since 30.days\n"
            "  scripts/survey_workspace.py --json | jq '.[] | select(.dirty)'\n"
        ),
    )
    parser.add_argument(
        "--root", default=".", help="Clone root holding many repos (default: cwd)."
    )
    parser.add_argument(
        "--since",
        default="90.days",
        help="Git date expression bounding the activity window (default: 90.days).",
    )
    parser.add_argument(
        "--top", type=int, default=30, help="Rows per frequency table (default: 30)."
    )
    _cli.add_json_flag(parser, "Emit the raw per-repo records instead of the report")
    args = parser.parse_args()

    root = Path(args.root).expanduser().resolve()
    if not root.is_dir():
        return _cli.die(f"not a directory: {root}")
    if args.top < 1:
        return _cli.die("--top must be >= 1")

    records = collect(root, args.since)
    assert all("repo" in r and "is_git" in r for r in records), "malformed record"

    if args.json:
        print(json.dumps(records, indent=1))
    else:
        print(render(records, args.since, args.top))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
