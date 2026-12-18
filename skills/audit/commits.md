# Suspicious-Commit Audit

Scan the git history of a named repo list for commits worth a human look, across four
signal families: identity/provenance, process bypass, content risk, and timing.

Distinct from `/audit repo`, which profiles a *single* repo's health (churn, ownership,
momentum). This asks a different question — *did anything land here that should not
have?* — across many repos at once.

## Why this is git-based rather than GitHub-based

GitHub's own security surface is unavailable at this account's permission level
(probed 2026-12-18):

| Endpoint | Result |
|---|---|
| `orgs/{org}/secret-scanning/alerts` | 404 |
| `orgs/{org}/dependabot/alerts` | 404 |
| `orgs/{org}/audit-log` | 403 — needs org admin |
| `repos/{owner}/{repo}/secret-scanning/alerts` | 404 — disabled per-repo |

So detection is built from git history plus the per-repo endpoints that *do* work
(`/commits/{sha}/pulls`, `/issues/{n}/timeline`). **If repo-level secret scanning is
ever enabled, it supersedes the `secret-added` detector** — GitHub scans the full
history continuously and knows real vendor key formats. Say so rather than treating
this as a permanent replacement.

## Steps

### 1. Run the scanner

```bash
scripts/audit_commits.py --since 30d --markdown
```

Scope comes from `~/.claude/audit/commits-scope.yaml` (15 repos by default). Useful flags:

- `--repo NAME` — one-off scan of a single repo, bypassing the scope list. Repeatable.
- `--no-api` — skip the GitHub phase. Fast, offline, drops the **bypass** family only.
- `--families content,identity` — subset of `identity,bypass,content,timing`.
- `--since 7d|6m|1y|2026-01-01` — window; also accepts any git date phrase.
- `--min-severity high` — display filter. Does **not** affect `--fail-on`.
- `--fail-on high` — exit 3 when a finding meets the bar. Default `none` → always exit 0.
- `--json` is the default; `--markdown` renders the report.

Caps, all reported in the output rather than applied silently: `--max-commits-per-repo`
(500), `--max-api-calls` (300), `--max-diff-lines` (200000). **A truncated scan emits a
`scan-truncated` / `api-budget-exhausted` / cap finding — never report a capped scan as
clean.**

Start with `--no-api` on a first pass. It answers most of the question in seconds and
costs no rate limit.

### 2. Triage — this is the judgment the script cannot do

The script decides *what matched*. You decide *what it means*. For every finding:

1. **Read the actual commit** before repeating a finding to the user:
   `git show <sha> -- <path>`. The script withholds matched values by design, so the
   finding alone never tells you whether a credential is live.
2. **Never print the credential.** If a `secret-added` finding is real, name the file,
   the commit, and what kind of credential it is — never the value. See the "Never Print
   a Credential Value" section of `CLAUDE.md`. If a value does get displayed, say so
   immediately and recommend rotation.
3. **Rotation is the remediation, not removal.** A credential in git history stays
   published after the line is deleted; the remote and every clone still have it.
4. **Classify each finding** as real, benign-but-explainable, or false positive.

Known-benign shapes, already filtered but worth recognising: fake credentials in test
fixtures and docs (the shape-only rule skips `tests/`, `docs/`, `*.md`), placeholder
values (`your-key-here`, `${VAR}`, `xxx`), `re.compile(` (excluded from the obfuscation
rule), and a bot author under a human committer (a rebased dependabot bump).

### 3. Record triaged false positives

A false positive that is not suppressed will be re-reported every run until the report
gets ignored. Add it to `suppressions:` in the scope file with a `reason`:

```yaml
suppressions:
  - repo: sun-qa-data
    rule: secret-added
    path: fixtures/expected/*.json
    reason: "recorded fixtures carry a redacted apiKey field, checked 2026-12-18"
```

Keys `{repo, sha, rule, path}` are each optional and omitted keys are wildcards; `sha`
matches on prefix, `repo`/`path` accept globs. **Confirm with the user before adding a
suppression** — silencing a security finding is their call, and an unexplained
suppression is indistinguishable from a cover-up.

If a detector produces false positives *across repos*, fix the detector in
`scripts/audit_commits.py` and add the case to `test_audit_commits.py`'s
`test_benign_lines_stay_quiet` instead of suppressing it N times.

### 4. Report

Lead with the verdict, not the inventory. Structure:

1. **Verdict** — one line. "Nothing suspicious across N repos / M commits", or "one real
   finding, N false positives".
2. **Real findings** — most severe first. Per finding: repo, short sha, file, author,
   what it is, and the concrete next action (rotate / revert / ask the author).
3. **Dismissed** — one line each, with why. Shows the work without padding the verdict.
4. **Coverage caveats** — every `errors` entry and every cap finding. A reader must be
   able to tell what was *not* scanned.

**If there are no findings, say exactly that** and state what was covered. Do not
manufacture findings to look thorough — and do not describe a capped or partially
fetched scan as clean.

## Rules

- Read-only. Never commit, push, rewrite history, or touch a scanned repo's working
  tree. The scanner fetches, never pulls or checks out, because several
  TheWeatherCompany checkouts carry stashed WIP.
- `--fail-on` exits 3. Reserve it for a deliberate gate; the default must stay `none`.
- Timing never raises a finding alone — it is context on other findings and escalates a
  content-risk finding one severity step.
- Force-push detection is **partial**: only force-pushes recorded on a PR timeline are
  visible. A force-push directly to a protected branch needs the org audit log, which is
  403. Say so rather than implying full coverage.
- Commit authorship is self-asserted (`git config user.email` is whatever the author
  typed), so identity findings are a "looks unusual" filter, never proof of identity.

**Success criteria**: a verdict, a triaged finding list where every entry has been read
in the actual commit, explicit coverage caveats, and no credential value anywhere in the
output.
