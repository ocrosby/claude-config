# Development Workflow

Run `/workflow` to see the complete development workflow reference (architect → implement → review → ship).

---

# Token Efficiency & Speed (mandatory)

Every token loaded costs latency **and** compounds across every turn until compaction. Optimize aggressively — my time is worth more than context breadth.

**Defaults that must always apply:**

- **Offload to scripts/CLIs first.** Any deterministic parsing, scanning, classifying, aggregating, or format-checking work goes into a `scripts/*.py` (or `.sh`) that returns structured output. Do not reason through it in chat. Signals to extract: multi-step sed/awk/jq pipelines, repeated parsing across invocations, format-stable output, >20 lines of logic, work that would be re-derived on the next invocation. Exemplar: `scripts/tally_invocations.py`. New Python scripts under `scripts/` use `#!/usr/bin/env -S uv run --script` + a PEP 723 block pinning `requires-python = ">=3.11"`; callers invoke `scripts/foo.py` directly and `uv` resolves the interpreter (and any inline `# /// script` deps).
- **Prefer one-shot CLIs over multi-step tool loops.** `rg -l pattern` beats N Grep calls. `git diff --stat main...HEAD` beats iterating files. `gh pr list --json ...` with `jq` beats a subagent. `find -printf` with `sort -rn` beats a bespoke walker. If a single shell pipeline can answer the question, run it — do not delegate.
- **Batch parallel tool calls.** Independent Reads/Bashes/Greps in one message, never serialized. Serialize only on genuine data dependency.
- **Skip discovery when not needed.** Do not read README/CONTRIBUTING/ARCHITECTURE/docs unless the current task requires that context. Read them only for substantive project questions, architecture-spanning work, or when explicitly asked to orient; skip for single-file edits, focused bug fixes, tests, lint/style, and anything already precisely scoped. When you do read, batch the Reads in parallel.
- **Use subagents surgically, not reflexively.** Spawn `Explore` / `general-purpose` only when the answer takes >3 tool calls **and** the output pollutes the main context. A one-line `grep` or `rg` is faster and cheaper than any agent.
- **Never restate a referenced rule.** If a section links to `rules/foo.md`, the linking file gets a one-line pointer and (optionally) the trigger signals — never a paragraph paraphrase. Duplicated rule content in `CLAUDE.md`, skills, or agents is a Must Fix at review time.
- **Keep Level 2 tight.** Any `SKILL.md` over ~200 lines needs justification; move reference material to Level 3 files the workflow reads only when needed. Same for `agents/*.md` — descriptions load every session.
- **Prefer terse, action-first responses.** No preamble, no recap. State results and next step; skip narration of tool calls the user can already see.

**Self-improvement loop:** when a task felt slow or context-heavy, name the culprit before ending the turn (which file, which extra load, which redundant tool call) and either fix it now or add a follow-up. Do not let heavy patterns re-appear.

# Prior study awareness (`.claude/study/INDEX.md`)

The `/study` skill writes summaries to `.claude/study/INDEX.md` in the working repo. Before answering a **substantive** question — design decision, "how should we X", architectural approach, best-practice comparison, or any research query — check whether `.claude/study/INDEX.md` exists in the working repo. If it does, read it. If any entry's question or `Topics:` line overlaps with the current question, read the linked `.claude/study/<session>/report.md` before answering. Prior research often already answers the question or narrows its scope.

**Do NOT trigger this check for:**
- Single-file edits, typos, formatting
- Running a command or script
- Answering a factual question that grep/git resolve
- Tasks the user has already scoped precisely

**Scale note:** `INDEX.md` grows O(N) with study count; the full reports are Level-3 knowledge loaded only when the index hits a topical match. This keeps always-loaded cost at O(1) — the pointer above — while making N years of study accumulate into a searchable knowledge base rather than a write-only archive.

# Context-First Development

High-quality code communicates **why**, not just **what**. Before changing code, understand why it's written that way. When writing new code, make the reasoning evident. When something is unclear, ask about purpose, not mechanics. Preserve business rules, architectural constraints, and prior decisions rather than optimizing them away.

# Always-on rule references (pointer only — do not paraphrase)

- **Algorithmic complexity** → `rules/algorithmic-complexity.md`. Triggers: nested loops over the same collection, `in list` inside a loop, recomputed subproblems, wrong-container choice, unbounded loop on external input (every such loop must name a cap).
- **Defensive assertions** → `rules/defensive-assertions.md`. Every non-trivial function carries at least one pre/post-condition or invariant; assertions are side-effect-free; every non-void return is used or explicitly discarded with a one-line reason. Never silently discard an error return.
- **Lint suppression** → `rules/lint-suppression.md`. Every `# noqa` / `//nolint` / `# type: ignore` / `eslint-disable` needs the rule code **and** an inline reason. Disable globally if annoying; do not sprinkle.
- **Unit testing (in order)** → `rules/black-box-testing.md` (shape, non-negotiable) → coverage as detector → `rules/mutation-testing.md` (assertion strength). Never invert the order.
- **Feature skeptic** → `docs/on-demand/feature-skeptic.md` (Read before coding). Triggers: a request that adds new surface — route/endpoint, page, CLI command, config flag/env var, public export, third-party integration ("add support for…", "let users also…"). Not for bug fixes, refactors, tests, docs.
- **Tool language selection** → `docs/on-demand/tool-language-selection.md` (Read before recommending). Rust for tree-sitter / AST-heavy scans / stylua-shelf ecosystem; Go for CI plumbing / cloud-native / existing-Go-tool code-sharing. Name the signal that drove the pick.
- **Electron security & IPC** → `rules/electron-security.md`, `rules/electron-ipc.md`, `rules/electron-process-model.md`. Auto-loaded via the `paths:` frontmatter for main/preload/BrowserWindow files. Non-negotiable defaults: `sandbox: true`, `contextIsolation: true`, `nodeIntegration: false`; `contextBridge` never exposes `ipcRenderer`; every `ipcMain.handle`/`.on` validates arguments and sender-frame origin.

# Secrets in Files (never display a credential)

Never `Read`, `cat`, `head`, `tail`, `rg` or `grep -n` a file that may hold a credential: `settings.local.json`, `~/.claude.json`, `.env*`, `~/.zshrc.private`, `*.tfvars`, `credentials`, `*.pem`, keychain or token caches, anything named `secret*`/`token*`. A tool result is shown to the user and kept in the transcript, so one read leaks the value.

- **To inspect one:** `scripts/show_redacted.py <file>` (JSON or `KEY=VALUE`; masks values whose key or shape looks secret). To change one, `Read` is still required by `Edit`, so first view it redacted, then edit with a targeted `python3 -I` or `jq` write that touches only the key you need and prints nothing.
- **If a value is shown anyway:** say so in the very next message, name the credential, and recommend rotation. Do not confirm, compare or re-read it.

**Why:** 2026-10-20, reading `~/.claude/settings.local.json` to add one `permissions.allow` entry printed its `ANTHROPIC_AUTH_TOKEN` in full. The file was only being edited, never needed to be read in the clear.

# Env Files Are Never Committed (enforced by hook)

`.env` and every `.env.<suffix>` variant stays out of git, in every repo. Templates (`.env.example`, `.env.sample`, `.env.template`, `.env.dist`) are the exception and stay tracked. `hooks/env-file-guard.sh` enforces this on the git add and git commit invocations, so it is not skippable:

- **Blocks** when an env file is staged or already tracked, or when a bulk stage-everything would sweep in one that `.gitignore` does not cover.
- **Warns** when an unignored env file merely exists and the command would not stage it.
- **Remediation order is fixed:** add the ignore rule, then `git rm --cached`, then **rotate every credential in the file**. Untracking does not unpublish it; history and the remote still have it.

Always write three lines, never a bare `.env` — that one line does not cover `.env.local`:

```
.env
.env.*
!.env.example
```

**Why:** 2026-12-17, a nested env file (a `<subdir>/.env`) was found tracked in a private work repo, carrying a live API token committed months earlier. The root `.gitignore` *did* say `.env`, and that pattern *does* match a nested `.env` — but **gitignore never applies to an already-tracked file**, so the rule was present and the secret shipped anyway. Nothing warned, at staging or commit time, for months.

# Shell Gotchas (zsh)

The shell is zsh, not bash. The traps below return **wrong output with exit 0** rather than an error, so they are invisible unless you check the resolved argument.

- **Always brace a variable before `:` in a git rev-spec.** zsh applies history modifiers (`:s`, `:h`, `:t`, `:r`, `:e`, `:g`) to a bare `$var`, and **double quotes do not protect it**: `"$tag:src/file.py"` collapses to `v5.16.0` because `:s` reads `u` as its delimiter, while `"${tag}:src/file.py"` is intact (verified, zsh 5.9). Write `git show "${tag}:src/file.py"`. Same for `git cat-file`, `git diff "${a}:f" "${b}:f"`, and every other `rev:path` argument.
- **Unquoted parameter expansions do not word-split.** `set -- $spec` leaves `$2` empty where bash would split on whitespace. Use explicit `${spec%%:*}` / `${spec#*:}`, or an array.
- **When a loop returns impossible results, check the resolved argument before blaming the tool.** Echo the command or run one iteration by hand with a literal value. A pattern that "doesn't match" is far more often a mangled argument than a broken `rg` or `grep`.

**Why:** 2026-12-16, determining which `sun-qa-python-tools` release first carried the request timeout. A loop of `git show "$t:sun_qa_python_tools/shared/request.py" | rg -cF ...` reported 0 matches for **every** tag — including one where a hand-typed `git show v5.16.0:<path>` plainly printed the line. Four turns went to suspecting `grep`, then `rg`, then `grep -F`, before the cause (`$t:s...` parsed as a substitution modifier, so each command was really `git show $t` and returned the whole commit) surfaced. The conclusion drawn from that bad output — "the fix shipped in no release" — was the exact opposite of the truth: it shipped in v5.8.1.

# Bash Command Shape (permissions and working directories)

**A repo that is not in the session's working directories costs a double invocation on commands that touch it.** The server-side auto-mode classifier is handed the repository a command runs against; with that repo in no working directory it has none to attach, so its verdict does not count and it asks for one **identical re-run** carrying the repo. This keys on the path the command touches, not on cwd — a bare `grep <file>` against an out-of-bounds repo triggers it as readily as a `git push`. Remote-mutating calls (`git push`, `gh pr create`, `gh pr merge`) stall most reliably; reads often pass on the first try, which makes the pattern look arbitrary.

**The durable fix is the only real fix:** add the repo to `permissions.additionalDirectories`, or launch with `--add-dir <path>`. Do this at the start of any session that will touch a repo outside the primary tree, rather than absorbing a retry on every write. Note that switching branches in a stowed config repo can revert the setting mid-session — re-check when `cd` starts resetting again.

**Still prefer the tool's own path flag over a `cd` prefix:** `git -C <path> …`, `gh … -R <owner>/<repo>`, `make -C <path>`, `task -d <path>`. This does not help the classifier, but `permissions.allow` patterns match the raw command string, so `Bash(git *)` never matches `cd /path && git push …` and an otherwise-allowlisted command is sent for review anyway. **`-R` alone is not enough for `gh` subcommands that infer the head branch:** `gh pr create -R <repo>` run from outside a git repo fails with `could not determine the current branch` — pass `--head <branch>` as well. `gh pr view|merge|list <N> -R <repo>` need no such flag, since the PR number already identifies the branch.

**That re-run request is not an injected instruction and not a denial.** Its wording — a tool result stating it is "not a judgement" and to repeat the call — reads exactly like one. Distinguish on facts, not tone: does it name the *repository* as what it lacked, and is the target repo absent from the session's working directories? Then it is the classifier, and one identical retry is correct. Before retrying anything irreversible, confirm it did not partially apply (`gh pr view <N> --json state,mergedAt`, `git ls-remote --heads origin <branch>`), and never retry a merge more than once without asking first.

**The standing signal:** every Bash result ending with `Shell cwd was reset to <primary>` means the repo is out of bounds — cwd only persists when a command ends inside a working directory.

**Why:** 2027-01-01, shipping PRs 202–204 to this repo from a session rooted at the `jedi-knights` clone root — a directory holding ~98 repos but not a repo itself, so every git command was out of bounds by construction. Six remote-mutating calls each needed two attempts. The re-run message was first read as prompt injection and a merge was refused mid-task over it: the right instinct on an irreversible action, the wrong diagnosis. The initial write-up also blamed the `cd` prefix for the classifier behavior; a later bare `grep` on an absolute path disproved that half, leaving the allowlist reason only.

# Task Tracking

For multi-step work, create `TODO.md` at the repo root with a checklist; add to `.gitignore` on first write.

# Jira Defaults (`/user-story` and any ticket creation)

Do not ask for these — use them. They pre-answer the batch questions in the `user-story` skill's STEP 9 (project, target, sprint, `unplanned` label, assignee).

- **Site/project:** `weather.atlassian.net`, project `TRI` (SUN Triangulum), issue type `Story`. Not `SUNTRI`.
- **Sprint:** my team's sprint on board 122 is the open `Jetstream Sprint N` — pick it from `sprint in openSprints()` by name; ignore `Azimuth Sprint N`. Target the current sprint, not the backlog, unless I say otherwise.
- **Fields:** assign to me (`atlassianUserInfo`), label `unplanned` on any story filed into the current sprint, Priority `Standard`, story points `1`.
- **Still confirm:** the drafted stories once per batch, and any Repos value that can't be read from the story text.

**Why:** I answered these identically (TRI / Jetstream / unplanned / assigned to me) when creating the 2026-10-14 API-key stories; asking again is friction.
# Slack Threads

When I ask you to "create a thread" or "start a thread" in Slack: post a **single-line brief summary** as the thread's root message, then put the detail in **subsequent multi-line replies** to that root (`thread_ts` of the root; one reply per topic, not one wall of text). The root line must stand alone in a channel view. Still draft and get my "post it" first, per the Slack rules in memory (no Claude attribution).

**Why:** my stated preference (2026-10-28): the channel shows only the one-line summary; the detail lives under it.

**Use as few words as possible** — in thread replies and in Jira comments. Lead with the point. When there is more than one brief point, use a bulleted list, not paragraphs. Do not restate context the reader already has from earlier in the thread, and drop verification narration, hedges and closing summaries. Keep the identifiers and links (job, build, PR, ticket, `file:line`) — those are the payload. Draft, then cut.

**Why:** stated 2026-11-19 after a 6-reply QA failure thread in `#jetstream-qa` that was accurate but too long to skim — "everyone is busy so we need to get to the point". The detail was right; the volume made people read more than they needed to. This tightens the shape above, it does not replace it: the root line still stands alone and detail still goes in replies, just shorter ones.

# Commit Messages

Conventional Commits: `<type>(<scope>): <description>` — lowercase, imperative, no period. Types: `feat|fix|docs|style|refactor|perf|test|build|ci|chore`. Breaking = `!` + `BREAKING CHANGE:` footer.

# PR Discipline

One PR = one `type(scope)` pair. If the description contains "and", split the concerns. Name the branch after the intended commit before touching files.

**Never commit while `main`/`master` is checked out.** Even when the user just says "commit this" with no mention of branches or PRs, create/switch to a feature branch first (`git checkout -b <name>`, or `/branch-from-main`) before running `git commit` — do not commit to main and discover only at push time that the repo requires a PR. Moving a commit off main after the fact (branch, push, `reset --hard origin/main`) is avoidable rework; branching first avoids it entirely. This applies regardless of whether main turns out to be protected — branch first, verify protection at push time per the check below.

**Target the repo's integration branch, not blindly `main`.** Some repos land feature work on a staging branch (`stage`, `develop`) and only promote to `main` via release/promote PRs — `sun-oapi-acceptance-tests` is one (feature PRs → `stage`; `main` receives only `promote/*`). Before the first `gh pr create`, check where recent PRs actually went: `gh pr list --state merged --limit 12 --json baseRefName --jq '.[].baseRefName' | sort | uniq -c`. Branch from that branch, pass `--base <branch>` explicitly, and rebase onto it. A PR cut from `main` but opened against `stage` drags `main`'s extra commits into its diff.

**Always self-assign.** Every `gh pr create` call must include `--assignee "@me"` explicitly. Do not rely on repo-side auto-assign automation — it has been observed to fire inconsistently (assigned on some PRs, silently skipped on others, same repo, same call shape). If a PR already exists without an assignee, `gh pr edit <N> --add-assignee "@me"`.

**Delete the remote branch once its PR is merged.** Merge with `gh pr merge <N> --merge --delete-branch` (or the repo's merge method) so the head branch goes with it; if a PR was merged without it, run `git push origin --delete <branch>`. Not every repo auto-deletes (`delete_branch_on_merge` is `false` on `sun-oapi-acceptance-tests`), so do not assume it. Exceptions: never delete `main`/`master`/`stage`/`develop` or any long-lived branch, and keep a branch another open PR is still based on until that PR is retargeted. Before deleting, confirm the PR shows `MERGED` and the branch still exists (`git ls-remote --heads origin <branch>`) — it may already be gone. After merging, also prune the local ref (`git fetch --prune`; `git branch -d <branch>`).

**Mixed concerns mid-stream:** `git stash push -u -m "split: <desc>"` → one branch from the integration branch per concern → apply relevant files → PR each targeting that branch.

**Before pushing:** `git fetch origin <integration-branch>` and rebase if branch's changed files also changed there.

**Run the repo's own lint/format check locally before every `git commit`, and gate the commit on its exit code as a separate command.** Never make the check a non-final element of an `&&`/`;` list under `set -e` — `set -e` does *not* abort on a failing non-final command in an `&&` list, so `set -e; ruff format --check . && git commit -m ...` commits anyway when the check fails. Correct shape: run the check, test `$?`, stop on failure, then commit. In a repo whose CI runs a format check, also install a `core.hooksPath` pre-commit hook running that same check against staged files, so the rule is enforced rather than remembered.

**Verify a check's status by branch or PR head SHA — never by matching a SHA prefix.** Use `gh pr view <N> --json headRefOid,statusCheckRollup` or `gh run list --branch <branch>`. A `gh run list | grep <prefix>` can match a run from a *different* branch that shares the prefix, or an older run on a commit the branch no longer points at. When a checkout may be shared with another session, also confirm `git branch --show-current` immediately before `git commit` — HEAD can move between your commands.

**Why:** 2026-12-04, `sun-placeid-python-tools`. A commit went out unformatted because the `ruff format --check` gate was the non-final half of an `&&` chain and never aborted it. PR #4 was then merged on a "green" report that actually came from a parallel branch's run, matched by SHA prefix rather than by PR head, and `main` went red on `ruff format --check`.

**Before pushing to any protected branch (main/master/etc.):** check **both** legacy branch protection **and** rulesets — separate GitHub features; a 404 from one is not proof of "unprotected."

```bash
owner=... repo=... branch=main
# Legacy protection: "unprotected" if 404, else the response is protection config.
gh api "repos/$owner/$repo/branches/$branch/protection" 2>&1 \
  | grep -q '"Branch not protected"' && echo "legacy: clear" || echo "legacy: PROTECTED (see full response)"
# Rulesets: print every rule type applied. Empty output = no rules.
gh api "repos/$owner/$repo/rules/branches/$branch" --jq '.[].type' | sort -u
```

Direct push is fine **only if BOTH** `legacy: clear` **and** the ruleset command prints nothing. Any rule type listed (`pull_request`, `non_fast_forward`, `required_linear_history`, `deletion`, `required_status_checks`, `commit_message_pattern`, etc.) means push through a PR — do not filter to a fixed allowlist, because rule types not on the allowlist still block direct pushes. A successful bypass is not permission to bypass. **If the remote reports `Bypassed rule violations`, surface it immediately — do not treat exit 0 as success.**

# Self-Improvement

After every correction or mistake, update the relevant rule/skill/`CLAUDE.md` with a guard. Prompt ending a correction: "Now update the relevant rule/skill/CLAUDE.md so you don't make that mistake again."

Each learning has exactly one home:
- **Rule / skill / `CLAUDE.md` guard** — enforceable behavior change (default).
- **`LEARNINGS.md`** — repo-committed insights about how rules/skills/hooks/agents behave (drift, gotchas). See `rules/learnings-standard.md`.
- **Memory system** — cross-project, user-specific behavioral preferences.

# Neovim Integration

When `$NVIM` is set, Claude Code runs inside a Neovim terminal and can talk to the parent via msgpack-RPC. Treat `skills/nvim/rpc.md` as **auto-applicable reference** — do not wait for `/nvim rpc`.

- Apply RPC when the question is about the live editor (buffer, cursor, LSP, runtime files).
- Opening a user-requested file: `nvim --server "$NVIM" --remote <path>` (or `--remote-tab`).
- After external edits, refresh LSP via the reload/`:LspRestart` sequence in `skills/nvim/rpc.md`.
- Safety: prefer `--remote-expr` (read-only) over `--remote-send`; never send `:q`/`:qa`/`:bdelete` or modify buffer contents without explicit confirmation.

# Reference

- **Install/reinstall (stow):** see `README.md`. Never add a `.claude/` wrapper inside this repo — the repo root *is* the stow package.
- **Plan mode / session mgmt / parallel work (worktrees, subagents) / multi-repo (`--add-dir`, `additionalDirectories`):** see `docs/OPERATING.md`.
- **External references for prior-art lookup:** `worldflowai/everything-claude-code`, `obra/superpowers`.

## MCP server configuration

Three scopes, three storage locations — pick the scope by who else needs the server, not by habit:

| Scope | Flag | Stored where | Use for |
|---|---|---|---|
| **User** | `--scope user` | `~/.claude.json` → top-level `mcpServers` | Personal servers usable from any directory (API backends, personal Jenkins/Grafana/Slack). This machine's `insights`, `oapi`, `location`, `grafana`, `jenkins-useast1` all live here. |
| **Project** | `--scope project` | `<repo>/.mcp.json` (committed, shared with the team) | Servers the whole team needs for this repo (e.g. `sun-fastly-terraform/.mcp.json`'s `fastly`, `wx-next/.mcp.json`'s `contentful-*`/`payload-cms-*`). Never bake real secrets in here — use `${ENV_VAR}` interpolation as `wx-next` does for `CONTENTFUL_MANAGEMENT_ACCESS_TOKEN`. |
| **Local** | `--scope local` (default) | `~/.claude.json` → `projects["<dir>"].mcpServers` | One-off, machine-local, per-directory overrides. Not shared, not committed. |

**Add a new one** (never hand-edit `~/.claude.json` — use the CLI so scope/shape stay correct):

```bash
# HTTP transport with auth header (e.g. another Jenkins region/env)
# NOTE: --header is variadic — pass it as --header="..." (equals sign), never
# --header "..." (space), or it silently swallows the name/url positional args
# that follow ("error: missing required argument 'name'").
claude mcp add --transport http \
  --header="Authorization: Basic <base64-ocrosby:token>" \
  --scope user \
  jenkins-uswest2 \
  https://qajenkins-prod-uswest2.sun.weather.com/mcp-server/stateless

# stdio transport with env vars
claude mcp add --scope project fastly bunx -- -p @fastly/mcp fastly-mcp
```

Verify with `claude mcp get <name>` — should report `Status: ✔ Connected`.

**Naming convention for regional/multi-instance servers:** `<service>-<region>`, e.g. `jenkins-useast1`, `jenkins-uswest2` — the `jenkins-analyze`/`jenkins-failures` skills discover all configured regions via `ToolSearch(query="+mcp__jenkins")` and treat each distinct server name as one region.

**Known drift on this machine (cleanup candidate):** `~/.claude.json` also has stray **local**-scope `jenkins` entries under `projects["/Users/omar.crosby/.claude"]` and `projects["/Users/omar.crosby"]` pointing at `/mcp-server/mcp` — one is missing the `Authorization` header entirely (broken). These predate the `jenkins-useast1` user-scope entry and duplicate it; prefer the single user-scope `jenkins-useast1` and remove the local overrides with `claude mcp remove jenkins --scope local`.

**Jenkins — current state:** (user scope, all in `mcpServers`)
- `jenkins-useast1` → `https://qajenkins-prod-useast1.sun.weather.com/mcp-server/stateless` (prod, us-east-1)
- `jenkins-uswest2` → `https://qajenkins-prod-uswest2.sun.weather.com/mcp-server/stateless` (prod, us-west-2)
- `jenkins-euwest1` → `https://qajenkins-prod-euwest1.sun.weather.com/mcp-server/stateless` (prod, eu-west-1)
- `jenkins-qa-useast1` → `https://qajenkins-qa-useast1.qa.sun.weather.com/mcp-server/mcp` (qa env, us-east-1)

Endpoint path convention observed so far: prod hosts use `/mcp-server/stateless`; the qa host uses `/mcp-server/mcp`. Confirm which path a new host actually serves (`claude mcp get <name>` reports `Status: ✔ Connected` only if right) rather than assuming by env.

Naming disambiguates env when it's not prod: `jenkins-<region>` for prod, `jenkins-<env>-<region>` otherwise (mirrors the host's own `qajenkins-<env>-<region>.<env>.sun.weather.com` shape). See `skills/jenkins-analyze/SKILL.md` and `skills/jenkins-failures/SKILL.md` for the discovery pattern and per-region `--region` argument convention.

**Jenkins auth convention:** the Basic auth header is `base64(username:token)` where **username is always `ocrosby`** across every Jenkins MCP server/region — only the token half differs per server (each region issues its own API token). When adding a new Jenkins region, reuse `ocrosby` as the username and generate/fetch that region's own token; never reuse a token across regions.

# Documentation Preferences

- **Table of contents:** always a horizontal, centered row of links (`<p align="center">` with links separated by ` · `), never a vertical bulleted list. Omit sections readers rarely need to jump to: Overview, Introduction, License (and similar boilerplate). Applies to every README and doc, in every project.

<!-- postman-cli:installation:start -->
Postman CLI is installed on this device, and can be used for API Engineering work.
<!-- postman-cli:installation:end -->

- **Mermaid diagrams: render them, never eyeball them.** `mmdc` is installed globally and `~/.claude/puppeteer.json` (tracked in this repo) carries the required `--no-sandbox` arg, so before committing any Mermaid code block, render every block in the change with `mmdc -p ~/.claude/puppeteer.json -i x.mmd -o x.svg`. There is no setup step and no `npx` download — if `mmdc` is somehow missing, `npm install -g @mermaid-js/mermaid-cli` restores it. Checking `alt`/`loop`/`end` balance is **not** validation — it cannot catch a tokenizer error. Never ship a diagram described as "structurally validated but not rendered". Do not paste internal architecture into mermaid.live or any hosted renderer to check it.
  - **No `;` in message or label text** — a semicolon is a *statement separator* in Mermaid. `A->>B: upsert; retain geometry` terminates the statement at the `;`, then the parser reads the remainder plus the next line as one statement and fails with `Expecting 'SOLID_ARROW', … got 'NEWLINE'` pointing at the *following* line. Use a comma. (`|`, `∩`, `→`, `…`, `{}` and `()` in message text are fine.)

**Why:** 2026-12-02, `sun-architecture` PR 88 shipped a sequence diagram that failed to render on GitHub. It had been checked only for `alt`/`loop`/`end` balance, and the gap was reported honestly as "not rendered" rather than closed — which is reporting a known defect instead of fixing it. The fix (PR 89) was three semicolons; finding it took one `mmdc` install.
