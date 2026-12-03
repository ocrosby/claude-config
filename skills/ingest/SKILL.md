---
description: Trigger a cutline ingest run against the production Fly apps. Default is the hourly scoreboard refresh (~3-6 min, no school sites). Invoke as /ingest [daily|stats|ecnl|games [sport] [division]|status]. Expects to be run from the cutline repo.
argument-hint: "[daily|stats|ecnl|games [sport] [division]|status]"
---

# Ingest: kick off a cutline ingest pass

Fires an ingest run against the production Fly apps. Five modes keyed off the subcommand; default is the hourly scoreboard tier because it's the cheapest and fastest and covers the common "I want fresh scores" case.

## Usage

```
/ingest                                    # hourly scoreboard refresh (games + espn + net)
/ingest games                              # games-only across all seeds (no espn, no net, no school sites)
/ingest games <division>                   # games-only for one division (~30-60s)
/ingest games <sport> <division>           # games-only for one sport+division (~15-30s)
/ingest daily                              # full daily pass (every phase + PruneGamesNotIn)
/ingest stats                              # registry + roster + stats only
/ingest ecnl                               # ECNL phase only (~12 min; dev-loop iteration on ECNL ingest code)
/ingest status                             # list recent runs across GHA + Fly
```

## Workflow

Read the subcommand (default = hourly) and run the matching command. All commands require `fly` auth (`fly auth whoami` should succeed) and, for `hourly`, also `gh` with repo scope on `jedi-knights/cutline`.

### `/ingest` — hourly scoreboard refresh

Fastest option. Fires the GHA workflow `Ingest — scoreboard refresh` which starts the `jk-sports-ingest-hourly` Fly machine. Hits NCAA + ESPN scoreboards only; no school sites. Takes ~3-6 min to complete.

```bash
gh workflow run "Ingest — scoreboard refresh"
```

After firing, wait for the Fly machine to go idle, then surface a short summary:

```bash
until [ "$(fly machine list --app jk-sports-ingest-hourly --json | jq -r '[.[] | select((.config.auto_destroy // false) == false)][0].state')" = "stopped" ]; do sleep 20; done
```

### `/ingest games [sport] [division]` — scoreboard-only, narrowed

Fires an ephemeral Fly machine (`fly machine run --rm` on the daily app's latest image) that runs only the games phase. Everything else is skipped: espn, net, roster, stats, schedule, registry, aliases, PruneGamesNotIn. Takes 15 seconds to 2 minutes depending on scope.

Argument shapes:

- No args → every seed, games only (~1-2 min).
- One arg (a division) → `DIVISION_SEEDS=<arg>`, every sport in that division (~30-60s).
- Two args (sport + division) → both filters AND-composed, one tuple (~15-30s). Requires the worker to have `SPORT_FILTER` support (shipped in #292 / v0.71+); older images silently ignore the SPORT_FILTER env and run all sports for the division.

Known sports: `soccer-women`, `soccer-men`, `football`, `basketball-women`, `basketball-men`. Known divisions: `d1`, `d2`, `d3`.

```bash
set -e
img=$(fly releases --app jk-sports-ingest --json | jq -r '.[0].ImageRef // empty')
if [ -z "$img" ]; then
  echo "no ingest release found — run 'task deploy:ingest' first" >&2; exit 1
fi

# Parse args. $1 may be a sport or a division; $2 only exists when $1 is a sport.
sport="" ; division=""
case "$#" in
  0) ;;
  1)
    case "$1" in
      d1|d2|d3) division="$1" ;;
      *) sport="$1" ;;
    esac
    ;;
  2) sport="$1"; division="$2" ;;
  *) echo "usage: /ingest games [sport] [division]" >&2; exit 2 ;;
esac

echo "--- games-only pass on $img (sport=${sport:-*} division=${division:-*}) ---"
fly machine run --rm "$img" --app jk-sports-ingest \
  -e SCOREBOARD_URL=http://jk-sports-scoreboard.internal:8080 \
  ${division:+-e DIVISION_SEEDS=$division} \
  ${sport:+-e SPORT_FILTER=$sport} \
  -e REGISTRY_INGEST_SKIP=1 \
  -e ALIASES_INGEST_SKIP=1 \
  -e ROSTER_INGEST_SKIP=1 \
  -e STATS_INGEST_SKIP=1 \
  -e SCHEDULE_INGEST_SKIP=1 \
  -e ESPN_INGEST_SKIP=1 \
  -e NET_INGEST_SKIP=1 \
  -e GAMES_INGEST_PRUNE_SKIP=1
echo "--- follow with: fly logs --app jk-sports-ingest ---"
```

### `/ingest daily` — full daily pass

Full phase set including the authoritative `PruneGamesNotIn`. Takes ~25 min. Hits every school site. Use when YAML seed changes need to reconcile against upstream data, or when roster/stats need refresh.

```bash
task deploy:ingest:run
```

### `/ingest stats` — registry + roster + stats only

Quick pass when a seed change (conference `tournament_bids`, `regular_season_end`, new team, etc.) needs to sync into `standings.conference_directory` without firing the games or schedule phases. Takes ~2 min and runs on an ephemeral `fly machine run --rm`.

```bash
STATS_ONLY=1 task deploy:ingest:run
```

### `/ingest ecnl` — ECNL phase only

Tight dev loop for iterating on ECNL ingest code. Fires an ephemeral `fly machine run --rm` with every non-ECNL phase skipped, including registry (whose prune would delete the youth catalog.teams rows ECNL just wrote) and warm (whose standings seeds don't include ECNL). ~12 min vs ~40 for the full daily.

```bash
ECNL_ONLY=1 task deploy:ingest:run
```

### `/ingest status` — recent runs

Read-only. Shows the last few GHA scoreboard-refresh runs, the daily app's machine state, and the hourly app's machine state. Useful before firing another run to avoid pile-ups.

```bash
gh run list --workflow="Ingest — scoreboard refresh" --limit 5 --json createdAt,status,conclusion,event \
  | jq -r '.[] | "  \(.createdAt)  [\(.event)]  \(.conclusion // .status)"'
echo
for app in jk-sports-ingest jk-sports-ingest-hourly; do
  echo "$app:"
  fly machine list --app "$app" --json \
    | jq -r '.[] | select((.config.auto_destroy // false) == false) | "  \(.id)  state=\(.state)  image=\(.config.image | split(":")[-1][:30])"'
done
```

## Hard stops

- Not in the cutline repo. The `task` commands and the GHA workflow reference depend on this repo's Taskfile / workflow definitions. Bail with a short note if `go.mod` doesn't declare `github.com/jedi-knights/cutline`.
- `fly auth` or `gh auth` not set. Bail with the exact `fly auth login` / `gh auth login` command rather than firing a half-authorized command.

## When another ingest won't help

Scoreboard state transitions (scheduled → live → final) depend on NCAA.com's upstream publishing them. If NCAA still shows a game as scheduled past kickoff, running `/ingest` again won't change anything — we only mirror what NCAA publishes. The 15-min GHA cron will pick up the transition the moment NCAA flips it. Mention this when a user complains about stale state before running yet another pass.
