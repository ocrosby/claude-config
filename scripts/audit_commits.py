#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["PyYAML>=6"]
# ///
"""Scan git history across a named repo list for suspicious commits.

Covers four signal families — identity/provenance, process bypass, content
risk, and timing — and emits a severity-ranked finding list as JSON (default)
or Markdown. The deterministic detection lives here; triage and prose stay in
skills/audit/commits.md.

SECURITY INVARIANT: a matched credential value never enters a Finding, the
JSON, the Markdown, or any log line. Detectors report the rule, the path, and
a human label for what pattern hit — never the text that matched. There is
deliberately no --show-match flag.
"""

from __future__ import annotations

import argparse
import fnmatch
import json
import os
import re
import subprocess
import sys
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from _lib import cli as _cli  # noqa: E402  # type: ignore[import-not-found]
from _lib import git as _git  # noqa: E402  # type: ignore[import-not-found]

# ---------------------------------------------------------------------------
# Severity
# ---------------------------------------------------------------------------
# _lib.findings uses the docs-review tiers (Must Fix / Should Fix / Consider)
# keyed by file path. A commit finding needs repo/sha/author/date/timing and a
# security-grade scale, so this script carries its own model. audit_repo.py --
# the closest sibling -- is likewise self-contained.

CRITICAL, HIGH, MEDIUM, LOW = "critical", "high", "medium", "low"
SEVERITY_RANK = {CRITICAL: 4, HIGH: 3, MEDIUM: 2, LOW: 1}
SEVERITY_ORDER = (CRITICAL, HIGH, MEDIUM, LOW)

IDENTITY, BYPASS, CONTENT, TIMING = "identity", "bypass", "content", "timing"
ALL_FAMILIES = (IDENTITY, BYPASS, CONTENT, TIMING)

# Field and record separators for git log --format. ASCII unit/record
# separators cannot appear in an email, a subject line, or a ref name.
FS, RS = "\x1f", "\x1e"


def _bump(severity: str) -> str:
    """Raise `severity` one step, saturating at critical."""
    assert severity in SEVERITY_RANK, f"unknown severity {severity!r}"
    higher = {LOW: MEDIUM, MEDIUM: HIGH, HIGH: CRITICAL, CRITICAL: CRITICAL}
    return higher[severity]


# ---------------------------------------------------------------------------
# Detector patterns
# ---------------------------------------------------------------------------
# Credential patterns are the set already used by hooks/secret-scan.sh, kept
# byte-identical so the hook and this scanner never disagree about what counts
# as a credential, plus fine-grained GitHub PATs. Labels only -- the matched
# text is discarded.
# Organisation-specific credential patterns live in the scope file's
# `extra_secret_patterns`, never here. A named internal cookie, header or token
# is itself information about the organisation that uses it, so this repo is
# kept free of them -- see audit/commits-scope.example.yaml.
#
# (pattern, label, severity, code_only). `code_only` rules are skipped in
# documentation, because a README showing `API_KEY=<your-key>` is instructions,
# not a leak.
SECRET_PATTERNS: tuple[tuple[str, str, str, bool], ...] = (
    (r"sk-[a-zA-Z0-9]{20,}", "OpenAI API key", CRITICAL, False),
    (r"gh[poas]_[a-zA-Z0-9]{36,}", "GitHub token", CRITICAL, False),
    (r"github_pat_[a-zA-Z0-9_]{22,}", "GitHub fine-grained PAT", CRITICAL, False),
    (r"AKIA[A-Z0-9]{16}", "AWS access key", CRITICAL, False),
    (r"xox[bpsa]-[a-zA-Z0-9-]+", "Slack token", CRITICAL, False),
    (r"AIza[0-9A-Za-z_-]{35}", "Google API key", CRITICAL, False),
    (r"-----BEGIN [A-Z ]*PRIVATE KEY-----", "private key", CRITICAL, False),
    # Shape-only, so lower confidence and lower severity than a key with a
    # known vendor prefix. Docs are excluded and placeholders are filtered.
    (
        r"(?i)\b(api[_-]?key|apikey|token|password|passwd|secret)\b\s*[=:]\s*"
        r"['\"]?[A-Za-z0-9+/_=-]{16,}",
        "hardcoded credential assignment",
        HIGH,
        True,
    ),
)

# Values that are obviously illustrative rather than live. Checked before any
# shape-only rule fires -- `API_KEY=your-key-here` is a docs example, and a
# scanner that calls it critical trains the reader to ignore the report.
PLACEHOLDER_RE = re.compile(
    r"(?i)(your[-_]|my[-_]|<[^>]{3,}>|\{\{|\$\{|xxx+|change[-_]?me|placeholder|"
    r"example|redacted|dummy|sample|insert[-_]|replace[-_]|f+a+k+e+|todo|"
    r"\*{3,}|\.{3,}|here[-_]?goes|goes[-_]?here)"
)

# `secret_key_name`, `secret_manager_arn`, `token_expiration_seconds` -- these
# name, locate or configure a credential rather than contain one. Checked
# before the shape-only rule, which otherwise fires across every Terraform
# locals.tf in the fleet.
CREDENTIAL_REFERENCE_RE = re.compile(
    r"(?i)\b\w*(secret|token|password|passwd|api[_-]?key|key)\w*[_-]"
    r"(name|names|arn|arns|id|ids|path|paths|file|files|url|uri|ref|refs|var|vars|"
    r"env|header|headers|field|fields|param|params|prefix|suffix|pattern|regex|"
    r"expiration|expiry|ttl|timeout|schedule|rotation|length|count|enabled|required|"
    r"source|selection|policy|alias|label|type|version|provider|store|manager)\b\s*[=:]"
)

# Paths where a credential-shaped string is illustrative rather than live:
# documentation, and test fixtures. Only the shape-only rule is skipped here --
# a vendor-prefixed key (AKIA..., ghp_...) in a test is still a real leak.
DOC_PATH_RE = re.compile(
    r"(?i)(^|/)(docs?|examples?|tests?|fixtures?|testdata|__tests__|spec)/|"
    r"\.(md|rst|txt|adoc)$|readme|(^|/)(test_|conftest)|_test\.(py|go|js|ts)$"
)

# Env files that must never be committed. Templates are the exception.
ENV_TEMPLATE_SUFFIXES = (".example", ".sample", ".template", ".dist", ".tpl")

# Deliberately NOT here: `uses: ...@v4` mutable action refs. That is real
# supply-chain hygiene, but it fires on virtually every workflow commit in the
# fleet, and a triage report nobody reads is worse than no report. Action
# version pinning is `/audit actions`' job.
WORKFLOW_RISKS: tuple[tuple[str, str, str], ...] = (
    (
        r"^\s*(-\s*)?pull_request_target\s*:?\s*$|on:.*pull_request_target",
        HIGH,
        "workflow triggers on pull_request_target, so it runs with a write "
        "token and repo secrets -- confirm it does not check out PR code "
        "(if it does, the checkout rule below fires critical alongside this)",
    ),
    (
        r"ref:\s*\$\{\{\s*github\.event\.pull_request\.head",
        CRITICAL,
        "checks out untrusted PR head ref -- with pull_request_target this "
        "executes fork-controlled code against repo secrets",
    ),
    (
        r"curl[^|\n]*\|\s*(sudo\s+)?(ba|z|k)?sh\b|wget[^|\n]*\|\s*(sudo\s+)?(ba|z|k)?sh\b",
        HIGH,
        "pipes a downloaded script straight into a shell",
    ),
    (r"runs-on:.*self-hosted", HIGH, "schedules onto a self-hosted runner"),
    (
        r"(?i)(echo|printf|cat)\b[^\n]*\$\{\{\s*secrets\.",
        HIGH,
        "echoes a secrets.* expression into the build log",
    ),
)

DEPENDENCY_MANIFESTS = (
    "pyproject.toml",
    "package.json",
    "package-lock.json",
    "go.mod",
    "Cargo.toml",
    "Gemfile",
    "requirements.txt",
)

# A dependency line that names a network location or a VCS ref rather than a
# plain version is how a package gets silently repointed at attacker infra.
DEPENDENCY_SOURCE_RE = re.compile(
    r"(git\+(https?|ssh)://|git@[\w.-]+:|https?://(?!(pypi\.org|files\.pythonhosted\.org|"
    r"registry\.npmjs\.org|proxy\.golang\.org|crates\.io|static\.crates\.io|"
    r"rubygems\.org|[\w.-]*\.jfrog\.io|[\w.-]*artifactory[\w.-]*))|"
    r"--(extra-)?index-url|\"resolved\"\s*:\s*\"https?://(?!registry\.npmjs\.org))",
    re.IGNORECASE,
)

# `compile` is deliberately absent: it matched `re.compile(`, which appears in
# almost every Python file and made this rule pure noise. The leading (?<![.\w])
# guard likewise keeps `self.eval(` and `pd.eval(` out.
OBFUSCATION_RE = re.compile(
    r"(?<![.\w])(eval|exec|atob|__import__)\s*\(|"
    r"\bnew\s+Function\s*\(|"
    r"base64\.(b64|urlsafe_b64)?decode|FromBase64String"
)
LONG_BLOB_RE = re.compile(r"[A-Za-z0-9+/=]{300,}")

# Bot identities whose committer!=author is normal (squash merges, autobumps).
DEFAULT_BOTS = (
    "noreply@github.com",
    "dependabot[bot]",
    "github-actions[bot]",
    "web-flow",
)


# ---------------------------------------------------------------------------
# Data model
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class Commit:
    sha: str
    author_name: str
    author_email: str
    committer_name: str
    committer_email: str
    author_date: str  # strict ISO-8601 with the author's own UTC offset
    signature: str  # git %G? -- G good, B bad, U unknown-trust, N none, E error
    subject: str
    parents: tuple[str, ...]

    @property
    def is_merge(self) -> bool:
        return len(self.parents) > 1


@dataclass
class Finding:
    repo: str
    sha: str
    rule: str
    severity: str
    family: str
    summary: str
    author: str
    author_email: str
    date: str
    subject: str
    path: str = ""
    off_hours: bool = False
    weekend: bool = False

    def key(self) -> tuple[str, str, str, str, str]:
        """Dedup identity.

        `summary` is part of the key deliberately: one workflow file can trip
        several distinct ci-workflow-risk patterns (pull_request_target *and*
        a self-hosted runner), and collapsing those to one finding would hide
        the second. Repeats of the *same* pattern in one file still collapse.
        """
        return (self.repo, self.sha, self.rule, self.path, self.summary)


@dataclass
class Scope:
    repos: list[str] = field(default_factory=list)
    protected_branches: list[str] = field(
        default_factory=lambda: ["main", "master", "stage", "develop"]
    )
    promotion_gated_repos: list[str] = field(default_factory=list)
    extra_secret_patterns: list[dict] = field(default_factory=list)
    allowed_domains: list[str] = field(default_factory=list)
    allowed_emails: list[str] = field(default_factory=list)
    known_bots: list[str] = field(default_factory=lambda: list(DEFAULT_BOTS))
    workday_start: int = 7
    workday_end: int = 20
    weekend_days: list[int] = field(default_factory=lambda: [5, 6])
    suppressions: list[dict] = field(default_factory=list)
    search_roots: list[str] = field(default_factory=lambda: ["~/src"])
    # {repo-glob: {"allowed_domains": [...], "allowed_emails": [...]}}
    repo_overrides: dict[str, dict] = field(default_factory=dict)

    def identity_for(self, repo: str) -> tuple[set[str], set[str]]:
        """(allowed_domains, allowed_emails) for `repo`, global plus overrides.

        Overrides are additive and repo-scoped on purpose: a vendor who
        legitimately commits to one repo should not be silently trusted in
        every other repo on the list.
        """
        domains = set(self.allowed_domains)
        emails = set(self.allowed_emails)
        name = short_name(repo)
        for pattern, extra in self.repo_overrides.items():
            if fnmatch.fnmatch(name, pattern) or fnmatch.fnmatch(repo, pattern):
                domains |= {
                    d.lower().lstrip("@") for d in (extra.get("allowed_domains") or [])
                }
                emails |= {e.lower() for e in (extra.get("allowed_emails") or [])}
        return domains, emails

    def is_suppressed(self, f: Finding) -> bool:
        """True when a triaged suppression covers this finding.

        A suppression matches on any subset of {repo, sha, rule, path}; an
        omitted or empty key is a wildcard. `sha` matches on prefix so a short
        sha in the config still works.
        """
        for s in self.suppressions:
            if not any(s.get(k) for k in ("repo", "sha", "rule", "path")):
                continue  # the all-empty template row never suppresses anything
            if (r := s.get("repo")) and not fnmatch.fnmatch(f.repo, r):
                continue
            if (sha := s.get("sha")) and not f.sha.startswith(sha):
                continue
            if (rule := s.get("rule")) and rule != f.rule:
                continue
            if (path := s.get("path")) and not fnmatch.fnmatch(f.path, path):
                continue
            return True
        return False


# ---------------------------------------------------------------------------
# Scope loading
# ---------------------------------------------------------------------------
# The scope file names real repositories and real people, so it lives outside
# this repository -- in ~/.claude-private/, which is never a stow target and
# never committed. audit/commits-scope.example.yaml is the tracked template.
DEFAULT_SCOPE = Path.home() / ".claude-private" / "audit" / "commits-scope.yaml"


def load_scope(path: Path) -> Scope:
    """Parse the scope YAML into a Scope, applying defaults for absent keys."""
    import yaml

    raw = yaml.safe_load(path.read_text()) or {}
    assert isinstance(raw, dict), f"{path}: top level must be a mapping"
    identity = raw.get("identity") or {}
    timing = raw.get("timing") or {}
    s = Scope()
    s.repos = list(raw.get("repos") or [])
    s.protected_branches = list(raw.get("protected_branches") or s.protected_branches)
    s.search_roots = list(raw.get("search_roots") or s.search_roots)
    s.allowed_domains = [
        d.lower().lstrip("@") for d in (identity.get("allowed_domains") or [])
    ]
    s.allowed_emails = [e.lower() for e in (identity.get("allowed_emails") or [])]
    s.known_bots = [b.lower() for b in (identity.get("known_bots") or DEFAULT_BOTS)]
    s.workday_start = int(timing.get("workday_start", s.workday_start))
    s.workday_end = int(timing.get("workday_end", s.workday_end))
    s.weekend_days = list(timing.get("weekend_days") or s.weekend_days)
    s.suppressions = [x for x in (raw.get("suppressions") or []) if isinstance(x, dict)]
    s.promotion_gated_repos = list(raw.get("promotion_gated_repos") or [])
    s.extra_secret_patterns = [
        x for x in (raw.get("extra_secret_patterns") or []) if isinstance(x, dict)
    ]
    s.repo_overrides = {
        k: v
        for k, v in (raw.get("repo_overrides") or {}).items()
        if isinstance(v, dict)
    }
    assert 0 <= s.workday_start <= 24, "workday_start out of range"
    assert 0 <= s.workday_end <= 24, "workday_end out of range"
    return s


# ---------------------------------------------------------------------------
# Repo resolution
# ---------------------------------------------------------------------------
CACHE_ROOT = Path.home() / ".cache" / "example-repo" / "audit-commits"


def short_name(repo: str) -> str:
    """'example-org/example-repo' -> 'example-repo'."""
    return repo.rsplit("/", 1)[-1]


def find_local_checkout(repo: str, search_roots: list[str]) -> Path | None:
    """Locate an existing clone of `repo` under the configured search roots.

    checkouts are often not flat -- several live under qa/core/,
    qa/testing/, indices/ and infrastructure/ -- so this walks to depth 3 the
    way a project CLAUDE.md prescribes. When a repo has duplicate checkouts,
    the shallowest path wins and the rest are returned by `all_local_checkouts`
    for the caller to warn about.
    """
    candidates = all_local_checkouts(repo, search_roots)
    return candidates[0] if candidates else None


def all_local_checkouts(repo: str, search_roots: list[str]) -> list[Path]:
    """Every local clone of `repo`, best candidate first.

    Ranking, in order:
      1. A standalone clone (`.git` is a directory) beats a submodule (`.git`
         is a file). `a vendored shared repo` is vendored as a submodule into 40+
         acceptance-test repos, and auditing one of those copies instead of
         the real clone is both arbitrary and misleading.
      2. The clone with the most recent commit wins. Duplicate checkouts sit
         on different branches with different content -- a project CLAUDE.md
         is explicit about that -- so for an audit the freshest history is the
         one worth reading. Path depth, the earlier tiebreak, picked
         `architecture/a large infra repo` over `infrastructure/` purely on
         alphabetical order.
    """
    name = short_name(repo)
    found: set[Path] = set()
    for root in search_roots:
        base = Path(os.path.expanduser(root))
        if not base.is_dir():
            continue
        for depth in range(1, 5):
            for p in base.glob("/".join(["*"] * depth)):
                if p.name.lower() == name.lower() and (p / ".git").exists():
                    found.add(p)

    return sorted(found, key=_checkout_rank)


def _checkout_depth(p: Path) -> tuple[int, int]:
    """(commits reachable from any ref, number of origin refs) for a clone.

    Used to pick the most complete copy. Verified 2026-12-18: the three
    a large infra repo checkouts are identical at 15,760 commits each, while the
    `qa/testing/demo.txt/a vendored shared repo` copy holds 143 commits against the real
    clone's 391 -- so completeness, not recency, is what distinguishes a
    canonical checkout from a partial one.
    """
    count = _git.run(["rev-list", "--count", "--all"], cwd=p, timeout=60).strip()
    refs = _git.run(
        ["for-each-ref", "--format=%(refname)", "refs/remotes/origin"],
        cwd=p,
        timeout=30,
    )
    return (int(count) if count.isdigit() else 0, len(refs.splitlines()))


def _checkout_rank(p: Path) -> tuple[int, int, int, int, str]:
    standalone = 0 if (p / ".git").is_dir() else 1
    commits, refs = _checkout_depth(p)
    # Negated so the fullest history sorts first under an ascending sort.
    return (standalone, -commits, -refs, len(p.parts), str(p))


def ensure_repo(repo: str, scope: Scope, *, fetch: bool, verbose: bool) -> Path | None:
    """Return a path to a usable clone of `repo`, cloning into the cache if needed.

    Never touches the working tree of a local checkout: fetch only, never pull,
    never checkout. Several example-org checkouts carry stashed WIP.
    """
    local = find_local_checkout(repo, scope.search_roots)
    if local is not None:
        if fetch:
            r = _git.run_checked(["fetch", "--quiet", "origin"], cwd=local, timeout=120)
            if r.returncode != 0 and verbose:
                print(
                    f"warn: {repo}: fetch failed, scanning stale history",
                    file=sys.stderr,
                )
        return local

    cache_dir = CACHE_ROOT / short_name(repo)
    if (cache_dir / ".git").exists():
        if fetch:
            _git.run_checked(["fetch", "--quiet", "origin"], cwd=cache_dir, timeout=300)
        return cache_dir

    CACHE_ROOT.mkdir(parents=True, exist_ok=True)
    url = (
        repo if repo.startswith(("http", "git@")) else f"https://github.com/{repo}.git"
    )
    # blob:none keeps the full commit graph (needed for history scanning) while
    # fetching file contents lazily. --depth=1 would make this scanner useless.
    r = _git.run_checked(
        ["clone", "--filter=blob:none", "--no-checkout", url, str(cache_dir)],
        timeout=600,
    )
    if r.returncode != 0:
        if verbose:
            print(f"warn: {repo}: clone failed, skipping", file=sys.stderr)
        return None
    return cache_dir


# ---------------------------------------------------------------------------
# Commit collection
# ---------------------------------------------------------------------------
LOG_FORMAT = FS.join(["%H", "%an", "%ae", "%cn", "%ce", "%aI", "%G?", "%P", "%s"]) + RS


def normalize_since(since: str) -> str:
    """Turn a compact window ('30d', '6m', '1y') into a git --since expression.

    Anything else is passed through untouched so git's own parser handles
    absolute dates and phrases like '1 year ago'.
    """
    m = re.fullmatch(r"(\d+)\s*([dwmy])", since.strip(), re.IGNORECASE)
    if not m:
        return since
    unit = {"d": "days", "w": "weeks", "m": "months", "y": "years"}[m.group(2).lower()]
    return f"{m.group(1)} {unit} ago"


def collect_commits(
    repo_path: Path, since: str, limit: int, refs: list[str]
) -> list[Commit]:
    """Read commit metadata for `refs` within the window, newest first.

    `limit` caps the scan -- an unbounded `git log` on a large monorepo is the
    one way this scanner can hang.
    """
    assert limit > 0, "limit must be positive"
    args = [
        "log",
        f"--since={since}",
        f"--max-count={limit}",
        f"--format={LOG_FORMAT}",
        *refs,
    ]
    out = _git.run(args, cwd=repo_path, timeout=180)
    commits: list[Commit] = []
    for record in out.split(RS):
        record = record.strip("\n")
        if not record:
            continue
        parts = record.split(FS)
        if len(parts) < 9:
            continue
        sha, an, ae, cn, ce, aiso, sig, parents, subject = parts[:9]
        commits.append(
            Commit(
                sha=sha,
                author_name=an,
                author_email=ae.lower(),
                committer_name=cn,
                committer_email=ce.lower(),
                author_date=aiso,
                signature=sig or "N",
                subject=subject,
                parents=tuple(p for p in parents.split() if p),
            )
        )
    assert len(commits) <= limit, "collect_commits returned more than the cap"
    return commits


def resolve_refs(repo_path: Path, protected: list[str]) -> list[str]:
    """Return the protected refs that actually exist in this clone.

    Falls back to HEAD when none of the configured protected branches are
    present, so the scan still runs on a repo with a different branch naming
    convention instead of silently reporting zero commits.
    """
    refs: list[str] = []
    for branch in protected:
        for candidate in (f"refs/remotes/origin/{branch}", f"refs/heads/{branch}"):
            if (
                _git.run_checked(
                    ["rev-parse", "--verify", "--quiet", candidate], cwd=repo_path
                ).returncode
                == 0
            ):
                refs.append(candidate)
                break
    return refs or ["HEAD"]


def branch_of_ref(ref: str) -> str:
    """'refs/remotes/origin/stage' -> 'stage'."""
    return ref.rsplit("/", 1)[-1]


# ---------------------------------------------------------------------------
# Timing
# ---------------------------------------------------------------------------
def timing_flags(commit: Commit, scope: Scope) -> tuple[bool, bool]:
    """(off_hours, weekend) evaluated in the author's own local offset.

    Using %aI's embedded offset rather than UTC is deliberate: a 23:00 commit
    from a colleague in Europe is their evening, not an anomaly.
    """
    try:
        dt = datetime.fromisoformat(commit.author_date)
    except ValueError:
        return (False, False)
    off_hours = not (scope.workday_start <= dt.hour < scope.workday_end)
    weekend = dt.weekday() in scope.weekend_days
    return (off_hours, weekend)


def make_finding(
    repo: str,
    commit: Commit,
    scope: Scope,
    *,
    rule: str,
    severity: str,
    family: str,
    summary: str,
    path: str = "",
) -> Finding:
    """Build a Finding, attaching timing context and escalating risky timing.

    An off-hours or weekend content-risk commit is escalated one severity step:
    a credential added at 03:00 on a Sunday deserves to outrank the same
    credential added on a Tuesday afternoon.
    """
    off_hours, weekend = timing_flags(commit, scope)
    if family == CONTENT and (off_hours or weekend):
        severity = _bump(severity)
    return Finding(
        repo=repo,
        sha=commit.sha,
        rule=rule,
        severity=severity,
        family=family,
        summary=summary,
        author=commit.author_name,
        author_email=commit.author_email,
        date=commit.author_date,
        subject=commit.subject,
        path=path,
        off_hours=off_hours,
        weekend=weekend,
    )


# ---------------------------------------------------------------------------
# Identity & provenance detectors
# ---------------------------------------------------------------------------
def is_bot(name: str, email: str, bots: list[str]) -> bool:
    """True when either identity matches a configured bot marker."""
    hay = f"{name} {email}".lower()
    return any(b in hay for b in bots)


def detect_identity(
    repo: str, commits: list[Commit], scope: Scope, first_seen: dict[str, str]
) -> list[Finding]:
    """Flag commits whose authorship looks unusual for this repo."""
    findings: list[Finding] = []

    # Earliest scanned commit per author, used for the first-contributor test
    # below. An author is new iff their earliest commit in *all* history is at
    # or after their earliest commit in this window -- i.e. their first commit
    # ever falls inside the window. Comparing against a separately derived
    # "window start" timestamp was the earlier approach and it failed open:
    # when that lookup came back empty (a stale checkout, so HEAD had nothing
    # in the window while origin/main had 414 commits) the sentinel made every
    # commit look like a new contributor.
    earliest_in_window: dict[str, str] = {}
    for c in commits:
        prev = earliest_in_window.get(c.author_email)
        if prev is None or c.author_date < prev:
            earliest_in_window[c.author_email] = c.author_date
    reported_new: set[str] = set()

    # An unverified-signature finding is only meaningful where signing is the
    # norm. On a repo that mostly does not sign, every commit would fire.
    signed = sum(1 for c in commits if c.signature in ("G", "U"))
    signing_is_normal = commits and (signed / len(commits)) >= 0.5

    allowed_domains, allowed_emails = scope.identity_for(repo)

    for c in commits:
        bot = is_bot(c.author_name, c.author_email, scope.known_bots)

        domain = c.author_email.rsplit("@", 1)[-1] if "@" in c.author_email else ""
        if (
            not bot
            and allowed_domains
            and c.author_email not in allowed_emails
            and domain not in allowed_domains
        ):
            findings.append(
                make_finding(
                    repo,
                    c,
                    scope,
                    rule="author-email-unknown-domain",
                    severity=LOW,
                    family=IDENTITY,
                    summary=f"author email domain '{domain or '(none)'}' is not an allowed domain",
                )
            )

        # A rebased or squash-merged bot PR keeps the bot as author and puts a
        # human on the committer line. That is the normal shape of landing a
        # dependabot bump, so a bot on *either* side exempts the commit.
        if (
            c.author_email != c.committer_email
            and not bot
            and not is_bot(c.committer_name, c.committer_email, scope.known_bots)
            and not c.is_merge
        ):
            findings.append(
                make_finding(
                    repo,
                    c,
                    scope,
                    rule="committer-author-mismatch",
                    severity=MEDIUM,
                    family=IDENTITY,
                    summary=(
                        f"committed by {c.committer_name} <{c.committer_email}> but "
                        f"authored by {c.author_name} -- authorship can be set freely, "
                        "so verify this was a rebase or cherry-pick and not impersonation"
                    ),
                )
            )

        if signing_is_normal and c.signature in ("N", "U", "E", "B"):
            label = {
                "N": "is unsigned",
                "U": "has an untrusted signature",
                "E": "has a signature that could not be checked",
                "B": "has a BAD signature",
            }[c.signature]
            findings.append(
                make_finding(
                    repo,
                    c,
                    scope,
                    rule="unverified-signature",
                    severity=HIGH if c.signature == "B" else MEDIUM,
                    family=IDENTITY,
                    summary=f"commit {label} in a repo where {signed}/{len(commits)} commits are signed",
                )
            )

        first_ever = first_seen.get(c.author_email)
        if (
            not bot
            and c.author_email not in reported_new
            and first_ever is not None
            and first_ever >= earliest_in_window.get(c.author_email, "9999")
        ):
            # One finding per new author. 414 commits by 12 people is 12
            # findings, not 414 -- the person is the signal, not each commit.
            reported_new.add(c.author_email)
            findings.append(
                make_finding(
                    repo,
                    c,
                    scope,
                    rule="first-time-contributor",
                    severity=LOW,
                    family=IDENTITY,
                    summary=f"{c.author_name} has no commits in this repo before this window",
                )
            )

    return findings


def first_commit_per_author(repo_path: Path, refs: list[str]) -> dict[str, str]:
    """Map author email -> ISO date of their earliest commit across all history.

    Walks the whole graph deliberately: 'first-time contributor' is only true
    relative to the repo's entire history, not the scan window.
    """
    out = _git.run(
        ["log", "--reverse", f"--format=%ae{FS}%aI", *refs], cwd=repo_path, timeout=180
    )
    first: dict[str, str] = {}
    for line in out.splitlines():
        if FS not in line:
            continue
        email, _, iso = line.partition(FS)
        first.setdefault(email.lower(), iso)
    return first


# ---------------------------------------------------------------------------
# Content-risk detectors
# ---------------------------------------------------------------------------
_SECRET_RES = tuple(
    (re.compile(p), label, sev, code_only)
    for p, label, sev, code_only in SECRET_PATTERNS
)
_WORKFLOW_RES = tuple((re.compile(p), sev, why) for p, sev, why in WORKFLOW_RISKS)


def is_env_file(path: str) -> bool:
    """True for a real env file, False for a template.

    Matches `.env` and every `.env.<suffix>` variant at any depth -- a nested
    `<subdir>/.env` is the exact shape that has shipped a live token before.
    """
    name = Path(path).name
    if name != ".env" and not name.startswith(".env."):
        return False
    return not any(name.endswith(sfx) for sfx in ENV_TEMPLATE_SUFFIXES)


def compile_extra_patterns(scope: Scope) -> tuple:
    """Compile the scope file's organisation-specific credential patterns.

    Each entry is {pattern, label, severity, code_only}. Kept out of this repo
    deliberately: an internal credential's name is itself information about the
    organisation that uses it.
    """
    out = []
    for spec in scope.extra_secret_patterns:
        pat, label = spec.get("pattern"), spec.get("label")
        if not pat or not label:
            continue
        sev = spec.get("severity", CRITICAL)
        if sev not in SEVERITY_RANK:
            sev = CRITICAL
        out.append((re.compile(pat), label, sev, bool(spec.get("code_only", True))))
    return tuple(out)


def scan_added_line(
    path: str, line: str, extra: tuple = ()
) -> list[tuple[str, str, str]]:
    """Classify one added diff line. Returns (rule, severity, summary) triples.

    NEVER returns the matched text -- only the label of the pattern that hit.
    This is the single most important invariant in this file.
    """
    hits: list[tuple[str, str, str]] = []

    is_doc = bool(DOC_PATH_RE.search(path))
    looks_illustrative = bool(
        PLACEHOLDER_RE.search(line) or CREDENTIAL_REFERENCE_RE.search(line)
    )
    for rx, label, sev, code_only in _SECRET_RES + tuple(extra):
        if code_only and (is_doc or looks_illustrative):
            continue
        if rx.search(line):
            hits.append(
                (
                    "secret-added",
                    sev,
                    f"adds what looks like a {label} (value withheld; open the commit to confirm, "
                    "and if real, rotate the credential -- removing the line does not unpublish it)",
                )
            )
            break  # one finding per line is enough; more just repeats the location

    if _is_workflow(path):
        for rx, sev, why in _WORKFLOW_RES:
            if rx.search(line):
                hits.append(("ci-workflow-risk", sev, why))

    if Path(path).name in DEPENDENCY_MANIFESTS or re.match(
        r"requirements.*\.txt$", Path(path).name
    ):
        if DEPENDENCY_SOURCE_RE.search(line):
            hits.append(
                (
                    "dependency-source-change",
                    HIGH,
                    "dependency points at a VCS ref, a custom index, or a non-canonical "
                    "registry host rather than a plain version",
                )
            )

    if OBFUSCATION_RE.search(line) or (LONG_BLOB_RE.search(line) and not is_doc):
        hits.append(
            (
                # Dynamic evaluation inside a test or doc is usually a test
                # harness, so it is reported at low rather than suppressed --
                # a payload could still hide there.
                "obfuscation",
                LOW if is_doc else HIGH,
                "adds dynamic evaluation or a long encoded blob -- the standard shape "
                "of a payload hidden in an otherwise ordinary change",
            )
        )

    return hits


def _is_workflow(path: str) -> bool:
    return path.startswith(".github/workflows/") or bool(
        re.search(r"(^|/)(Jenkinsfile|\.gitlab-ci\.yml|azure-pipelines\.ya?ml)$", path)
    )


def detect_content(
    repo: str,
    repo_path: Path,
    commits: list[Commit],
    scope: Scope,
    max_diff_lines: int,
    extra_patterns: tuple = (),
) -> list[Finding]:
    """Stream `git log -p` once per repo and classify added lines.

    One streamed pass rather than N `git show` calls -- and streaming rather
    than capturing, because a wide window on a large repo produces a diff far
    larger than it is sensible to hold in memory. `max_diff_lines` caps the
    stream so a single enormous commit cannot stall the run.
    """
    assert max_diff_lines > 0, "max_diff_lines must be positive"
    if not commits:
        return []
    by_sha = {c.sha: c for c in commits}
    findings: list[Finding] = []
    seen: set[tuple[str, str, str, str, str]] = set()

    proc = subprocess.Popen(
        [
            "git",
            "log",
            "--patch",
            "--unified=0",
            "--no-color",
            "--no-renames",
            f"--format={RS}%H",
            "--no-walk=unsorted",
            "--stdin",
        ],
        cwd=repo_path,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        errors="replace",
    )
    assert proc.stdin is not None and proc.stdout is not None
    try:
        proc.stdin.write("\n".join(by_sha) + "\n")
        proc.stdin.close()

        current: Commit | None = None
        path = ""
        consumed = 0
        for raw in proc.stdout:
            consumed += 1
            if consumed > max_diff_lines:
                findings.append(
                    Finding(
                        repo=repo,
                        sha="",
                        rule="scan-truncated",
                        severity=LOW,
                        family=CONTENT,
                        summary=(
                            f"diff scan stopped after {max_diff_lines} lines; content-risk "
                            "coverage for this repo is incomplete. Re-run with a narrower "
                            "--since or a larger --max-diff-lines."
                        ),
                        author="",
                        author_email="",
                        date="",
                        subject="",
                    )
                )
                break
            line = raw.rstrip("\n")

            if line.startswith(RS):
                current = by_sha.get(line[1:].strip())
                path = ""
                continue
            if current is None:
                continue
            if line.startswith("+++ b/"):
                path = line[6:]
                continue
            if line.startswith("diff --git "):
                # A binary diff has no `+++ b/` line, so seed the path here;
                # a following `+++ b/` overrides it for text hunks.
                m = re.match(r"diff --git a/(.*) b/(.*)$", line)
                path = m.group(2) if m else ""
                continue
            if line.startswith("--- "):
                continue
            if line.startswith("Binary files ") and " differ" in line:
                findings.append(
                    make_finding(
                        repo,
                        current,
                        scope,
                        rule="binary-blob-added",
                        severity=LOW,
                        family=CONTENT,
                        path=path or "(binary)",
                        summary="commit adds or replaces a binary file -- review what it actually is",
                    )
                )
                continue
            if not line.startswith("+") or line.startswith("+++"):
                continue

            added = line[1:]
            if not added.strip():
                continue
            if path and is_env_file(path):
                key = (repo, current.sha, "env-file-committed", path, "")
                if key not in seen:
                    seen.add(key)
                    findings.append(
                        make_finding(
                            repo,
                            current,
                            scope,
                            rule="env-file-committed",
                            severity=CRITICAL,
                            family=CONTENT,
                            path=path,
                            summary=(
                                "commits a real .env file. Untracking it later does not unpublish "
                                "it -- history and the remote still have it, so every credential "
                                "inside must be rotated."
                            ),
                        )
                    )
            for rule, sev, why in scan_added_line(path, added, extra_patterns):
                key = (repo, current.sha, rule, path, why)
                if key in seen:
                    continue
                seen.add(key)
                findings.append(
                    make_finding(
                        repo,
                        current,
                        scope,
                        rule=rule,
                        severity=sev,
                        family=CONTENT,
                        path=path,
                        summary=why,
                    )
                )
    finally:
        proc.stdout.close()
        proc.wait(timeout=60)

    return findings


# ---------------------------------------------------------------------------
# Process-bypass detectors (GitHub API)
# ---------------------------------------------------------------------------
class ApiBudget:
    """A hard cap on `gh api` calls, shared across every repo in one run.

    The PR-association phase is one call per protected-branch commit. Without a
    cap, a wide window across a long repo list silently grinds through the
    hourly rate limit; `exhausted` lets the caller report the truncation
    instead of reporting a clean scan it never finished.
    """

    def __init__(self, limit: int) -> None:
        assert limit >= 0, "api budget cannot be negative"
        self.limit = limit
        self.used = 0

    @property
    def exhausted(self) -> bool:
        return self.used >= self.limit

    def call(self, endpoint: str, jq: str | None = None) -> object | None:
        """Spend one unit of budget on `gh api <endpoint>`; None on failure/exhaustion."""
        if self.exhausted:
            return None
        self.used += 1
        args = ["gh", "api", endpoint]
        if jq:
            args += ["--jq", jq]
        try:
            # check=False: a failed `gh` call is an expected outcome here (a
            # deleted PR, a permission gap, a rate limit), handled by the
            # returncode test below rather than by an exception.
            r = subprocess.run(
                args, capture_output=True, text=True, timeout=60, check=False
            )
        except (FileNotFoundError, subprocess.TimeoutExpired):
            return None
        if r.returncode != 0 or not r.stdout.strip():
            return None
        try:
            return json.loads(r.stdout)
        except json.JSONDecodeError:
            return None


def is_fleet_repo(repo: str, scope: "Scope | None" = None) -> bool:
    """True when `repo` only advances its default branch via a promotion PR.

    Which repos those are is a naming convention of the organisation, so it
    comes from the scope file's `promotion_gated_repos` globs rather than being
    hardcoded here. With none configured, no repo is treated as promotion-gated
    and the promote exemption simply does not apply.
    """
    if scope is None:
        return False
    name = short_name(repo)
    return any(
        fnmatch.fnmatch(name, pat) or fnmatch.fnmatch(repo, pat)
        for pat in scope.promotion_gated_repos
    )


def detect_bypass(
    repo: str,
    commits: list[Commit],
    branch: str,
    scope: Scope,
    budget: ApiBudget,
) -> list[Finding]:
    """Flag commits that reached a protected branch outside the PR process.

    Uses repos/{owner}/{repo}/commits/{sha}/pulls, which is available at this
    permission level -- unlike the org audit log, which would answer this
    directly but returns 403.
    """
    findings: list[Finding] = []
    pr_cache: dict[int, dict] = {}

    for c in commits:
        if budget.exhausted:
            findings.append(
                Finding(
                    repo=repo,
                    sha="",
                    rule="api-budget-exhausted",
                    severity=LOW,
                    family=BYPASS,
                    summary=(
                        f"stopped after {budget.limit} API calls; process-bypass coverage "
                        "is incomplete. Re-run with --max-api-calls raised or --since narrowed."
                    ),
                    author="",
                    author_email="",
                    date="",
                    subject="",
                )
            )
            break

        prs = budget.call(
            f"repos/{repo}/commits/{c.sha}/pulls",
            jq="[.[] | {number, head: .head.ref, base: .base.ref, "
            "author: .user.login, merged_by: (.merged_by.login // null)}]",
        )
        if prs is None:
            continue
        assert isinstance(prs, list), "unexpected /pulls payload shape"

        if not prs:
            if c.is_merge and is_fleet_repo(repo, scope) and branch == "main":
                continue  # promote merges can predate the PR index; see promote check below
            findings.append(
                make_finding(
                    repo,
                    c,
                    scope,
                    rule="direct-push-to-protected",
                    severity=HIGH,
                    family=BYPASS,
                    summary=(
                        f"commit is on protected branch '{branch}' with no associated pull "
                        "request -- it was pushed directly, bypassing review"
                    ),
                )
            )
            continue

        for pr in prs:
            num = pr.get("number")
            head = pr.get("head") or ""
            base = pr.get("base") or ""
            if num in pr_cache:
                continue
            pr_cache[num] = pr

            if (
                is_fleet_repo(repo, scope)
                and base == "main"
                and not head.startswith("promote/")
            ):
                findings.append(
                    make_finding(
                        repo,
                        c,
                        scope,
                        rule="pr-targets-main-non-promote",
                        severity=MEDIUM,
                        family=BYPASS,
                        summary=(
                            f"PR #{num} ('{head}') targets main. "
                            "This repo is configured as promotion-gated: only promote/* PRs "
                            "may target main; feature work goes to the integration branch."
                        ),
                    )
                )

            merged_by = pr.get("merged_by")
            if merged_by and merged_by == pr.get("author"):
                findings.append(
                    make_finding(
                        repo,
                        c,
                        scope,
                        rule="self-merged-pr",
                        severity=MEDIUM,
                        family=BYPASS,
                        summary=f"PR #{num} was opened and merged by the same account ({merged_by})",
                    )
                )

            timeline = budget.call(
                f"repos/{repo}/issues/{num}/timeline?per_page=100",
                jq='[.[] | select(.event == "head_ref_force_pushed") | .actor.login]',
            )
            if isinstance(timeline, list) and timeline:
                findings.append(
                    make_finding(
                        repo,
                        c,
                        scope,
                        rule="force-push-on-pr",
                        severity=MEDIUM,
                        family=BYPASS,
                        summary=(
                            f"PR #{num} head was force-pushed by {', '.join(sorted(set(timeline)))} "
                            "-- confirm the force-push came before the approving review, not after"
                        ),
                    )
                )

    return findings


# ---------------------------------------------------------------------------
# Timing aggregate
# ---------------------------------------------------------------------------
def detect_timing_bursts(
    repo: str, commits: list[Commit], scope: Scope, min_burst: int
) -> list[Finding]:
    """Report authors with an unusual concentration of off-hours commits.

    Timing is not a finding on its own -- it is noise at the single-commit
    level, which is why it rides along as context on other findings. Only a
    cluster is worth a line of its own.
    """
    per_author: dict[str, list[Commit]] = defaultdict(list)
    for c in commits:
        if is_bot(c.author_name, c.author_email, scope.known_bots):
            continue
        off_hours, weekend = timing_flags(c, scope)
        if off_hours or weekend:
            per_author[c.author_email].append(c)

    findings: list[Finding] = []
    for email, group in per_author.items():
        total = sum(1 for c in commits if c.author_email == email)
        if len(group) < min_burst or total == 0:
            continue
        ratio = len(group) / total
        if ratio < 0.5:
            continue
        newest = max(group, key=lambda c: c.author_date)
        findings.append(
            make_finding(
                repo,
                newest,
                scope,
                rule="off-hours-burst",
                severity=LOW,
                family=TIMING,
                summary=(
                    f"{len(group)} of {total} commits by {newest.author_name} in this window "
                    f"landed outside {scope.workday_start:02d}:00-{scope.workday_end:02d}:00 "
                    "local or on a weekend"
                ),
            )
        )
    return findings


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------
def scan_repo(
    repo: str, scope: Scope, args: argparse.Namespace, budget: ApiBudget
) -> dict:
    """Scan one repo and return {findings, stats, errors}."""
    result: dict = {"repo": repo, "findings": [], "errors": [], "stats": {}}

    dupes = all_local_checkouts(repo, scope.search_roots)
    if len(dupes) > 1:
        # Identical clones are not a caveat -- only a copy with genuinely
        # different history is worth a line, and listing all 42 submodule
        # copies of a vendored shared repo made the report unreadable.
        chosen_depth = _checkout_depth(dupes[0])
        differing = [d for d in dupes[1:] if _checkout_depth(d) != chosen_depth]
        if differing:
            shown = ", ".join(str(d) for d in differing[:3])
            if len(differing) > 3:
                shown += f", and {len(differing) - 3} more"
            result["errors"].append(
                f"{len(dupes)} local checkouts found; scanned {dupes[0]}, the most "
                f"complete. {len(differing)} hold different history: {shown}"
            )

    repo_path = ensure_repo(repo, scope, fetch=not args.no_fetch, verbose=args.verbose)
    if repo_path is None:
        result["errors"].append("no local checkout and clone failed -- not scanned")
        return result

    since = normalize_since(args.since)
    refs = resolve_refs(repo_path, scope.protected_branches)
    commits = collect_commits(repo_path, since, args.max_commits_per_repo, refs)
    result["stats"] = {
        "path": str(repo_path),
        "refs": [branch_of_ref(r) for r in refs],
        "commits_scanned": len(commits),
        "window": since,
    }
    if len(commits) >= args.max_commits_per_repo:
        result["errors"].append(
            f"hit the {args.max_commits_per_repo}-commit cap; older commits in the "
            "window were not scanned (raise --max-commits-per-repo)"
        )
    if not commits:
        return result

    findings: list[Finding] = []
    fams = args.families

    if IDENTITY in fams:
        first_seen = first_commit_per_author(repo_path, refs)
        findings += detect_identity(repo, commits, scope, first_seen)
    if CONTENT in fams:
        findings += detect_content(
            repo,
            repo_path,
            commits,
            scope,
            args.max_diff_lines,
            compile_extra_patterns(scope),
        )
    if TIMING in fams:
        findings += detect_timing_bursts(repo, commits, scope, args.min_burst)
    if BYPASS in fams and not args.no_api:
        for ref in refs:
            branch = branch_of_ref(ref)
            on_branch = collect_commits(
                repo_path, since, args.max_commits_per_repo, [ref]
            )
            findings += detect_bypass(repo, on_branch, branch, scope, budget)

    deduped: dict[tuple, Finding] = {}
    for f in findings:
        if scope.is_suppressed(f):
            continue
        prev = deduped.get(f.key())
        if prev is None or SEVERITY_RANK[f.severity] > SEVERITY_RANK[prev.severity]:
            deduped[f.key()] = f

    result["findings"] = sorted(
        deduped.values(),
        key=lambda f: (-SEVERITY_RANK[f.severity], f.date),
        reverse=False,
    )
    return result


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------
def render_markdown(results: list[dict], scope: Scope, budget: ApiBudget, args) -> str:
    """Render the scan as a severity-ranked Markdown report."""
    all_findings = [f for r in results for f in r["findings"]]
    lines: list[str] = ["# Suspicious-commit audit", ""]
    scanned = sum(r["stats"].get("commits_scanned", 0) for r in results)
    lines.append(
        f"Scanned **{scanned} commits** across **{len(results)} repos** "
        f"over `{normalize_since(args.since)}`. "
        f"Families: {', '.join(sorted(args.families))}. "
        f"API calls used: {budget.used}/{budget.limit}"
        f"{' (no-api)' if args.no_api else ''}."
    )
    lines.append("")

    if not all_findings:
        # Claim only what was actually checked -- a narrowed --families run
        # must not read as a clean bill of health for the families it skipped.
        checked = {
            IDENTITY: "authorship is expected for this repo",
            BYPASS: "every commit reached its branch through a pull request",
            CONTENT: "nothing credential-shaped, CI-risky or obfuscated was added",
            TIMING: "no unusual off-hours clustering",
        }
        ran = [checked[f] for f in ALL_FAMILIES if f in args.families]
        skipped = sorted(set(ALL_FAMILIES) - set(args.families))
        msg = "No findings — " + "; ".join(ran) + "."
        if skipped:
            msg += f" Not checked this run: {', '.join(skipped)}."
        lines += [msg, ""]
    else:
        counts = Counter(f.severity for f in all_findings)
        lines.append(
            "| Severity | Count |\n|---|---|\n"
            + "\n".join(f"| {s} | {counts[s]} |" for s in SEVERITY_ORDER if counts[s])
        )
        lines.append("")
        for sev in SEVERITY_ORDER:
            tier = [f for f in all_findings if f.severity == sev]
            if not tier:
                continue
            lines.append(f"## {sev.upper()} ({len(tier)})")
            lines.append("")
            for f in tier:
                where = f" `{f.path}`" if f.path else ""
                ctx = []
                if f.off_hours:
                    ctx.append("off-hours")
                if f.weekend:
                    ctx.append("weekend")
                suffix = f" _[{', '.join(ctx)}]_" if ctx else ""
                sha = f.sha[:9] if f.sha else "--"
                who = f" by {f.author}" if f.author else ""
                lines.append(
                    f"- **`{f.rule}`** — {short_name(f.repo)}@`{sha}`{where}{who}{suffix}  \n"
                    f"  {f.summary}"
                )
                if f.subject:
                    lines.append(f"  _subject:_ {f.subject}")
            lines.append("")

    errors = [(r["repo"], e) for r in results for e in r["errors"]]
    if errors:
        lines.append("## Scan coverage caveats")
        lines.append("")
        lines += [f"- **{short_name(r)}** — {e}" for r, e in errors]
        lines.append("")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
EXAMPLES = """\
Examples:
  audit_commits.py --since 30d                      # full scope, JSON
  audit_commits.py --since 30d --markdown           # full scope, report
  audit_commits.py --repo example-repo --no-api
  audit_commits.py --since 7d --min-severity high --fail-on high
  audit_commits.py --families content,identity --no-api --no-fetch

Exit codes: 0 clean/below threshold, 1 usage or scope error, 3 --fail-on tripped.
"""


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = _cli.make_parser(__doc__, examples=EXAMPLES)
    p.add_argument(
        "--scope",
        type=Path,
        default=DEFAULT_SCOPE,
        help=f"scope YAML (default: {DEFAULT_SCOPE})",
    )
    p.add_argument(
        "--repo",
        action="append",
        default=[],
        metavar="NAME",
        help="scan only this repo (repeatable); overrides the scope list",
    )
    p.add_argument(
        "--since",
        default="30d",
        help="window: 30d/6m/1y, a date, or a git phrase (default: 30d)",
    )
    p.add_argument(
        "--min-severity",
        choices=list(SEVERITY_ORDER),
        default=LOW,
        help="hide findings below this severity (default: low)",
    )
    p.add_argument(
        "--fail-on",
        choices=[*SEVERITY_ORDER, "none"],
        default="none",
        help="exit 3 when a finding meets or exceeds this severity (default: none)",
    )
    p.add_argument(
        "--families",
        default=",".join(ALL_FAMILIES),
        help=f"comma-separated subset of {','.join(ALL_FAMILIES)}",
    )
    p.add_argument(
        "--no-api",
        action="store_true",
        help="skip the GitHub API phase (drops the process-bypass family)",
    )
    p.add_argument(
        "--no-fetch",
        action="store_true",
        help="do not fetch; scan whatever history is already local",
    )
    p.add_argument("--max-commits-per-repo", type=int, default=500)
    p.add_argument("--max-api-calls", type=int, default=300)
    p.add_argument(
        "--max-diff-lines",
        type=int,
        default=200_000,
        help="cap on streamed diff lines per repo (default: 200000)",
    )
    p.add_argument(
        "--min-burst",
        type=int,
        default=5,
        help="off-hours commits by one author before reporting a burst",
    )
    out = p.add_mutually_exclusive_group()
    out.add_argument(
        "--markdown", action="store_true", help="render Markdown instead of JSON"
    )
    # JSON is already the default, but accepting the flag explicitly keeps the
    # CLI from rejecting the obvious invocation.
    out.add_argument("--json", action="store_true", help="emit JSON (the default)")
    p.add_argument(
        "--verbose", action="store_true", help="progress and warnings on stderr"
    )
    args = p.parse_args(argv)

    fams = {f.strip().lower() for f in args.families.split(",") if f.strip()}
    unknown = fams - set(ALL_FAMILIES)
    if unknown:
        p.error(f"unknown families: {', '.join(sorted(unknown))}")
    args.families = fams
    for name in (
        "max_commits_per_repo",
        "max_api_calls",
        "max_diff_lines",
        "min_burst",
    ):
        if getattr(args, name) < 0:
            p.error(f"--{name.replace('_', '-')} cannot be negative")
    return args


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)

    if args.repo:
        scope = load_scope(args.scope) if args.scope.exists() else Scope()
        repos = args.repo
    else:
        if not args.scope.exists():
            return _cli.die(
                f"{args.scope} not found. Create it (see skills/audit/commits.md) "
                "or pass --repo NAME for a one-off scan."
            )
        scope = load_scope(args.scope)
        repos = scope.repos
        if not repos:
            return _cli.die(f"{args.scope} lists no repos under `repos:`")

    budget = ApiBudget(0 if args.no_api else args.max_api_calls)
    results = []
    for repo in repos:
        if args.verbose:
            print(f"scanning {repo} ...", file=sys.stderr)
        results.append(scan_repo(repo, scope, args, budget))

    threshold = SEVERITY_RANK[args.min_severity]
    gate_findings = [f for r in results for f in r["findings"]]
    for r in results:
        r["findings"] = [
            f for f in r["findings"] if SEVERITY_RANK[f.severity] >= threshold
        ]

    if args.markdown:
        print(render_markdown(results, scope, budget, args))
    else:
        print(
            json.dumps(
                {
                    "window": normalize_since(args.since),
                    "families": sorted(args.families),
                    "api_calls_used": budget.used,
                    "repos": [
                        {**r, "findings": [asdict(f) for f in r["findings"]]}
                        for r in results
                    ],
                },
                indent=2,
            )
        )

    if args.fail_on != "none":
        bar = SEVERITY_RANK[args.fail_on]
        if any(SEVERITY_RANK[f.severity] >= bar for f in gate_findings):
            return 3
    return 0


if __name__ == "__main__":
    sys.exit(main())
