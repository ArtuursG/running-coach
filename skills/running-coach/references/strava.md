# Working with Strava

The official Strava connector (claude.ai → Settings → Connectors → Strava, URL
`https://mcp.strava.com/mcp`) works on web, desktop, mobile and in Claude Code. Each runner
connects their own account, and it needs an active Strava subscription (`eligibility` says so).
It is **read-only**: it can't create planned workouts, so the plan is delivered as text plus an
`.ics` file (`scripts/export_ics.py`), and it lives where the runner keeps their files
(`onboarding.md` "Where things are kept").

Tool names can carry a client prefix. Match on the suffix.

| Tool | Use |
|---|---|
| `eligibility` | is the full toolset available (subscription); call first when tools are missing |
| `get_athlete_profile` | name, units, weight, current training focus |
| `get_athlete_zones` | HR and pace zones the runner set in Strava, with their source ("Manual" or estimated); treat LTHR from them as an estimate |
| `list_activities` | activities newest first, 100 a page, date filters (`range_start`/`range_end`), cursor paging |
| `search_activities` | the same rows filtered server-side: sport, distance, time, date, tags (`RACE`, `LONG_RUN`, `WORKOUT`), text in name or description |
| `get_athlete_best_efforts` | best 1k / 5k / 10k / half per year, with the activity they came from |
| `get_activity_performance` | one run: average and max HR, laps (time, distance, speed, HR per lap), best efforts, segments |
| `get_activity_streams` | second-by-second HR / speed / altitude; large, so only when laps can't answer |
| `get_gear` | shoe mileage, if relevant |

## The shapes it returns, and the scripts that read them

The connector's activities are **not** the Strava API's: the date is `start_local`, distance,
time and elevation sit under `summary`, and the units follow the page's `value_units`
(kilometres with `use_preferred_units`, metres without; miles and feet for imperial runners).
Save each page as it came (one file per page) and let the scripts read them:

```bash
python scripts/strava_data.py weeks page*.json --json > weeks.json     # weekly totals + other sports
python scripts/history_summary.py --weeks weeks.json                    # the long view (onboarding §3)
python scripts/strava_data.py runs page*.json --since 2026-09-01        # one row per run
python scripts/terrain.py page*.json                                    # flat or hilly (reads pages)
python scripts/strava_data.py session perf.json --date 2026-11-25 --lthr 160 --threshold-pace 5:30
python scripts/progress_audit.py --activities page*.json --sessions sessions.jsonl
```

`check_week.py` takes the pages as `"history"` directly. A long history is one
`list_activities` call per 100 activities; for a year or two of runs, `search_activities` with
`sport_types: ["Run", "TrailRun"]` and a date range returns runs only, so fewer pages. A page too
big for the conversation is saved by the client to a file: copy that file, don't retype it.

**Sessions from laps.** `get_activity_performance` has no Warmup / Active / Rest labels, so
`strava_data.py session` finds the set from the laps: laps of the same length that run clearly
faster than the rest are the reps, the jogs after them the recoveries, fast laps under a minute
the strides. 1 km auto-laps, or a few long laps, are a steady run (efficiency and pace:HR drift
from the laps). The output has no date, so pass `--date`. Its `--json` row has the shape of
`analyze_session.py --json`; collect the rows of the key sessions and long runs (one per line)
for `progress_audit.py`, `block_report.py --sessions`, `season_plan.py actuals --sessions` and
`zones.py suggest`. Check the set it found against the planned workout: a run with manual laps
can look like reps.

## What Strava doesn't give you, and how to fill it

- **Threshold pace**: estimate it from a recent race or a hard 20–30 min effort found in the
  activities (`paces.py race`; `get_athlete_best_efforts` and the `RACE` tag find them), or ask
  the runner. Prefer flat road efforts; trail and hilly races understate fitness. A "best 10 km"
  inside an interval session is not a race: it's a floor, not a threshold.
- **LTHR**: use the runner's value if they know it. Otherwise take the average HR of the last
  20 min of a hard ~30 min effort, or ~89–90 % of max HR. Say that it's an estimate.
- **CTL/ATL/TSB**: not available. Use the weekly time and distance trend instead
  (`check_week.py` and `progress_audit.py` compute it); Strava's `relative_effort` per activity is
  a rough load number, comparable only within one runner.
- **HRV, resting HR, sleep**: not in Strava. Ask, or read them from the runner's watch app if they
  paste them (`readiness.py`). The runner's notes on an activity ("slept 4 h", "foot sore") are
  the only wellness data Strava has: read the descriptions of the last weeks' runs.
- **Planned workouts and past coaching decisions**: Strava has no plan. Keep the week's plan
  where the runner's files are (the profile's "Plan shape" and decision log, `season-plan.md` or
  `plan.json`) so the next review can compare planned with done. If it isn't there, ask what was
  planned before judging the week.

## Units

The profile's `Units:` line decides whether the `.ics` titles say "10 km" or "60 min", and every
number shown to the runner is in their units (`get_athlete_profile` `measurement_preference`).
Non-running activities (rides, swims, walks, gym) are excluded from running volume, but
`strava_data.py weeks` lists their minutes: mention significant cross-training when judging
fatigue, and count a long hike or ride the day before a long run.
