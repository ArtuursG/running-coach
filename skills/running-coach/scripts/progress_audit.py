#!/usr/bin/env python3
"""Progress audit: is the training still moving the runner forward, and if not, what stalled?

Usage:
  progress_audit.py --activities page1.json [page2.json ...] [--sessions sessions.json]
                    [--since 2026-07-01] [--until 2026-11-29] [--block-weeks 4] [--json]

--activities  list_activities / search_activities pages as saved (any shape strava_data.py reads),
              or check_week-style simple rows {"date", "km", "minutes", "sport"}.
--sessions    rows from `strava_data.py session --json` or `analyze_session.py --json` (a JSON list,
              or one JSON object per line): steady runs with "ef", interval sessions with
              "rep_pace" and "rep_avg_hr". Their temperature is taken from the activity of the
              same day when the pages carry weather. Steady runs well above the usual easy HR (a
              tempo or a time trial without laps) are left out of the aerobic trend.
--until       the last day counted (default: the Sunday before the latest activity's week, so a
              week in progress doesn't read as a drop).

What it reports (references/analysis.md "Progress audit"):
- blocks of N weeks counted back from --until: runs, km and hours per week, the longest run, weeks
  without a run, other sports, and the change from the block before;
- volume: rising, falling, or a plateau (the latest blocks within +-10 % of each other), and the
  trend of the last 12 weeks, which doesn't depend on where the blocks start (under 5 % per 4
  weeks is flat);
- the long run: stalled or growing, and its share of the week (over ~40 % means the other runs
  are short);
- consistency: weeks off and weekly jumps above 30 % over the previous three weeks' mean;
- aerobic efficiency on steady runs (EF, m/min per beat) and the reps' speed per beat in interval
  sessions, as a trend per 4 weeks, with a warning when the temperature moved a lot (heat raises
  HR, cold lowers it, so EF across seasons overstates or hides progress).
Every signal carries its numbers. The script judges the data, not the runner: what to change is
the coach's call with the runner (methodology.md §4 for the load limits that still apply).
"""
import argparse
import json
import os
import statistics
import sys
from datetime import date, timedelta

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import strava_data  # noqa: E402

PLATEAU_BAND = 0.10     # blocks within +-10 % of the latest are "the same volume"
TREND_FLAT = 2.0        # under 2 % per 4 weeks is no measurable change
SPIKE = 0.30            # a week > 30 % above the previous three weeks' mean
LONG_SHARE = 0.40       # longest run over 40 % of the weekly km
TEMP_SPAN = 8.0         # mean temperature of the first vs last third of runs, deg C


def load_rows(path):
    with open(path) as f:
        text = f.read().strip()
    if not text:
        return []
    try:
        data = json.loads(text)
        return data if isinstance(data, list) else [data]
    except json.JSONDecodeError:
        return [json.loads(line) for line in text.splitlines() if line.strip()]


def load_activities(paths):
    acts = []
    for p in paths:
        with open(p) as f:
            data = json.load(f)
        acts += strava_data.flatten(data)
    seen, out = set(), []
    for a in sorted(acts, key=lambda r: r["start"]):
        key = a["id"] or (a["start"], a["km"])
        if key not in seen:
            seen.add(key)
            out.append(a)
    return out


def default_until(acts):
    last = date.fromisoformat(max(a["date"] for a in acts))
    sunday = last - timedelta(days=last.weekday() + 1)
    return (last if last.weekday() == 6 else sunday).isoformat()


def blocks(weeks, size):
    """Blocks of `size` weeks counted back from the last week; a short first block is dropped."""
    out = []
    for end in range(len(weeks), 0, -size):
        chunk = weeks[max(0, end - size):end]
        if len(chunk) < size:
            break
        n = len(chunk)
        km = sum(w["km"] for w in chunk) / n
        out.append({
            "start": chunk[0]["week_start"], "end": chunk[-1]["week_start"], "weeks": n,
            "runs_per_week": round(sum(w["runs"] for w in chunk) / n, 1), "km_per_week": round(km, 1),
            "hours_per_week": round(sum(w["minutes"] for w in chunk) / n / 60, 2),
            "longest_km": max(w["long_km"] for w in chunk), "longest_min": max(w["long_min"] for w in chunk),
            "weeks_off": sum(1 for w in chunk if w["runs"] == 0),
            "cross_hours_per_week": round(sum(sum(w["cross_min"].values()) for w in chunk) / n / 60, 1),
        })
    out.reverse()
    for prev, cur in zip(out, out[1:]):
        cur["km_change_pct"] = round((cur["km_per_week"] - prev["km_per_week"]) / prev["km_per_week"] * 100) \
            if prev["km_per_week"] else None
    return out


def trend(points):
    """Least-squares slope of (day number, value) as % of the mean per 28 days; None under 3 points."""
    if len(points) < 3:
        return None
    xs = [p[0] for p in points]
    ys = [p[1] for p in points]
    mx, my = statistics.mean(xs), statistics.mean(ys)
    sxx = sum((x - mx) ** 2 for x in xs)
    if not sxx or not my:
        return None
    slope = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / sxx
    return slope * 28 / my * 100


def thirds(rows, key):
    n = len(rows)
    if n < 3:
        return None
    k = max(1, n // 3)
    first, last = [r[key] for r in rows[:k] if r.get(key) is not None], [r[key] for r in rows[-k:] if r.get(key) is not None]
    if not first or not last:
        return None
    return statistics.mean(first), statistics.mean(last)


def with_temperature(sessions, acts):
    by_day = {}
    for a in acts:
        if strava_data.is_run(a["sport"]):
            by_day.setdefault(a["date"], []).append(a)
    for s in sessions:
        if s.get("temp_c") is None:
            same = [a for a in by_day.get(s.get("date"), []) if a.get("temp_c") is not None]
            if same:
                best = min(same, key=lambda a: abs(a["km"] - (s.get("km") or a["km"])))
                s["temp_c"] = best["temp_c"]
    return sessions


def deg(t):
    return f"{int(round(t))} °C"


def confound(temps, what, signal):
    """Heat raises HR at a given pace and cold lowers it: per-beat numbers across seasons mislead."""
    if not temps or abs(temps[1] - temps[0]) < TEMP_SPAN:
        return
    colder = temps[1] < temps[0]
    signal("TEMPERATURE_CONFOUND", f"the latest {what} were {abs(temps[1] - temps[0]):.0f} °C "
                                   f"{'colder' if colder else 'warmer'} than the first ({deg(temps[0])} -> {deg(temps[1])}): "
                                   + ("cold lowers HR, so the real per-beat gain is smaller than it looks" if colder else
                                      "heat raises HR, so the real per-beat gain is bigger than it looks"))


def audit(acts, sessions, since, until, size, easy_max_hr=None):
    weeks = strava_data.weeks(acts, since, until)
    bl = blocks(weeks, size)
    signals = []

    def signal(code, text, **numbers):
        signals.append({"code": code, "text": text, **numbers})

    if len(bl) >= 2:
        last = bl[-1]
        same = 1
        for b in reversed(bl[:-1]):
            if last["km_per_week"] and abs(b["km_per_week"] - last["km_per_week"]) <= PLATEAU_BAND * last["km_per_week"]:
                same += 1
            else:
                break
        first_km = bl[0]["km_per_week"]
        if same >= 3:
            signal("VOLUME_PLATEAU", f"weekly volume flat for {same * size} weeks at ~{last['km_per_week']:.0f} km "
                                     f"({last['runs_per_week']:.1f} runs, {last['hours_per_week']:.1f} h a week)",
                   weeks=same * size, km_per_week=last["km_per_week"])
        elif last.get("km_change_pct") is not None and last["km_change_pct"] >= 10:
            signal("VOLUME_RISING", f"volume up {last['km_change_pct']} % on the block before "
                                    f"({bl[-2]['km_per_week']:.0f} -> {last['km_per_week']:.0f} km a week)")
        elif last.get("km_change_pct") is not None and last["km_change_pct"] <= -10:
            signal("VOLUME_FALLING", f"volume down {-last['km_change_pct']} % on the block before "
                                     f"({bl[-2]['km_per_week']:.0f} -> {last['km_per_week']:.0f} km a week)")
        if first_km:
            signal("VOLUME_SINCE_START", f"{first_km:.0f} -> {last['km_per_week']:.0f} km a week since {bl[0]['start']} "
                                         f"({(last['km_per_week'] - first_km) / first_km * 100:+.0f} %)")
        longs = [b["longest_km"] for b in bl[-3:]]
        if len(longs) == 3 and max(longs[1:]) < longs[0] * 1.10:
            signal("LONG_RUN_STALLED", f"the longest run hasn't grown for {3 * size} weeks "
                                       f"({' / '.join(f'{x:.1f}' for x in longs)} km by block)", longest_km=longs)
        if last["km_per_week"] and last["longest_km"] / last["km_per_week"] > LONG_SHARE:
            signal("LONG_SHARE_HIGH", f"longest run ({last['longest_km']:.0f} km) is "
                                      f"{last['longest_km'] / last['km_per_week'] * 100:.0f} % of the weekly km: "
                                      "the other runs are short")
    last12 = weeks[-12:]
    if len(last12) >= 8:
        t = trend([(7 * i, w["km"]) for i, w in enumerate(last12)])
        mean = statistics.mean(w["km"] for w in last12)
        if t is not None:
            word = "flat" if abs(t) < 5 else "rising" if t > 0 else "falling"
            signal("VOLUME_TREND", f"last {len(last12)} weeks: {mean:.0f} km a week on average "
                                   f"({min(w['km'] for w in last12):.0f}-{max(w['km'] for w in last12):.0f}), "
                                   f"trend {t:+.1f} % per 4 weeks ({word})", pct_per_4wk=round(t, 1), km_mean=round(mean, 1))
    off = [w["week_start"] for w in weeks if w["runs"] == 0]
    if off:
        signal("WEEKS_OFF", f"{len(off)} week(s) without a run: {', '.join(off[-6:])}", weeks=off)
    spikes = []
    for i in range(3, len(weeks)):
        ref = statistics.mean(w["km"] for w in weeks[i - 3:i])
        if ref >= 5 and weeks[i]["km"] > ref * (1 + SPIKE):
            spikes.append(f"{weeks[i]['week_start']} {weeks[i]['km']:.0f} km (+{(weeks[i]['km'] / ref - 1) * 100:.0f} %)")
    if spikes:
        shown = "; ".join(spikes[-4:]) + (f" (latest 4 of {len(spikes)})" if len(spikes) > 4 else "")
        signal("WEEKLY_SPIKES", f"{len(spikes)} week(s) > 30 % above the previous three: {shown}")
    recent = [w["km"] for w in weeks[-8:] if w["runs"]]
    if len(recent) >= 4 and statistics.mean(recent):
        cv = statistics.pstdev(recent) / statistics.mean(recent) * 100
        if cv > 25:
            signal("UNEVEN_WEEKS", f"weekly km in the last 8 weeks vary a lot (CV {cv:.0f} %): steadier weeks "
                                   "carry the same load with less risk")

    sessions = [s for s in sessions if (not since or s.get("date", "") >= since) and (not until or s.get("date", "") <= until)]
    sessions = sorted(with_temperature(sessions, acts), key=lambda s: s.get("date", ""))
    day0 = date.fromisoformat(sessions[0]["date"]) if sessions else None

    def series(rows, value):
        return [((date.fromisoformat(r["date"]) - day0).days, value(r)) for r in rows if value(r)]

    steady = [s for s in sessions if s.get("kind") == "steady" and s.get("ef")]
    if easy_max_hr:
        hard = [s for s in steady if (s.get("avg_hr") or 0) > easy_max_hr]
    else:  # a tempo or a time trial read as "steady" isn't an easy run: > 8 % above the usual HR
        usual = statistics.median([s["avg_hr"] for s in steady if s.get("avg_hr")] or [0])
        hard = [s for s in steady if usual and (s.get("avg_hr") or 0) > usual * 1.08]
    steady = [s for s in steady if s not in hard]
    aerobic = {"runs": len(steady), "left_out": [s["date"] for s in hard]}
    if steady:
        t = trend(series(steady, lambda r: r["ef"]))
        th = thirds(steady, "ef")
        temps = thirds(steady, "temp_c")
        aerobic.update(trend_pct_per_4wk=round(t, 1) if t is not None else None,
                       ef_first=round(th[0], 3) if th else None, ef_last=round(th[1], 3) if th else None,
                       temp_first=round(temps[0], 1) if temps else None, temp_last=round(temps[1], 1) if temps else None)
        if t is not None:
            span = (steady[-1]["date"], steady[0]["date"])
            weeks_span = (date.fromisoformat(span[0]) - date.fromisoformat(span[1])).days / 7
            if abs(t) < TREND_FLAT and weeks_span >= 8:
                signal("EASY_EF_FLAT", f"aerobic efficiency on steady runs flat over {weeks_span:.0f} weeks "
                                       f"({t:+.1f} % per 4 weeks, EF {th[0]:.2f} -> {th[1]:.2f})" if th else
                                       f"aerobic efficiency flat ({t:+.1f} % per 4 weeks)")
            elif t >= TREND_FLAT:
                signal("EASY_EF_RISING", f"aerobic efficiency rising {t:+.1f} % per 4 weeks")
            elif t <= -TREND_FLAT:
                signal("EASY_EF_FALLING", f"aerobic efficiency falling {t:+.1f} % per 4 weeks: fatigue, heat, "
                                          "illness or easy runs drifting harder")
        confound(temps, "steady runs", signal)
    reps = [s for s in sessions if s.get("kind") == "intervals" and s.get("rep_pace") and s.get("rep_avg_hr")]
    quality = {"sessions": len(reps)}
    if reps:
        per_beat = lambda r: (1000 / r["rep_pace"] * 60) / r["rep_avg_hr"]  # noqa: E731
        t = trend(series(reps, per_beat))
        quality.update(trend_pct_per_4wk=round(t, 1) if t is not None else None,
                       list=[{"date": r["date"], "reps": r.get("reps"), "rep_minutes": r.get("rep_minutes"),
                              "rep_pace": r["rep_pace"], "rep_avg_hr": r["rep_avg_hr"],
                              "temp_c": r.get("temp_c")} for r in reps])
        if t is not None and t >= TREND_FLAT:
            signal("QUALITY_IMPROVING", f"rep speed per heartbeat rising {t:+.1f} % per 4 weeks "
                                        f"over {len(reps)} sessions")
        elif t is not None and t <= -TREND_FLAT:
            signal("QUALITY_FALLING", f"rep speed per heartbeat falling {t:+.1f} % per 4 weeks")
        elif t is not None:
            signal("QUALITY_FLAT", f"rep speed per heartbeat flat ({t:+.1f} % per 4 weeks)")
        confound(thirds(reps, "temp_c"), "interval sessions", signal)
        span = (date.fromisoformat(reps[-1]["date"]) - date.fromisoformat(reps[0]["date"])).days / 7 + 1
        signal("QUALITY_FREQUENCY", f"{len(reps)} interval sessions in {span:.0f} weeks "
                                    f"({len(reps) / span:.1f} a week)")
    return {"since": weeks[0]["week_start"] if weeks else since, "until": until, "block_weeks": size,
            "blocks": bl, "aerobic": aerobic, "quality": quality, "signals": signals}


def fmt_pace(s):
    return strava_data.fmt_pace(s)


def render(r):
    lines = [f"Progress audit {r['since']} .. {r['until']} (blocks of {r['block_weeks']} weeks)", "",
             f"{'block from':<11}{'runs/wk':>8}{'km/wk':>7}{'h/wk':>6}{'longest':>9}{'off':>5}{'other h/wk':>11}{'km vs prev':>11}"]
    for b in r["blocks"]:
        chg = f"{b['km_change_pct']:+d} %" if b.get("km_change_pct") is not None else ""
        lines.append(f"{b['start']:<11}{b['runs_per_week']:>8.1f}{b['km_per_week']:>7.1f}{b['hours_per_week']:>6.1f}"
                     f"{b['longest_km']:>6.1f} km{b['weeks_off']:>5}{b['cross_hours_per_week']:>11.1f}{chg:>11}")
    a = r["aerobic"]
    if a.get("runs"):
        lines += ["", f"Aerobic (steady runs with HR): {a['runs']} runs"
                  + (f", EF {a['ef_first']:.2f} -> {a['ef_last']:.2f}" if a.get("ef_first") else "")
                  + (f", trend {a['trend_pct_per_4wk']:+.1f} % per 4 weeks" if a.get("trend_pct_per_4wk") is not None else "")
                  + (f" (temperature {deg(a['temp_first'])} -> {deg(a['temp_last'])})" if a.get("temp_first") is not None else "")
                  + (f"; not easy, left out: {', '.join(a['left_out'])}" if a.get("left_out") else "")]
    q = r["quality"]
    if q.get("sessions"):
        lines += ["", f"Interval sessions: {q['sessions']}"
                  + (f", rep speed per beat {q['trend_pct_per_4wk']:+.1f} % per 4 weeks" if q.get("trend_pct_per_4wk") is not None else "")]
        for s in q["list"]:
            lines.append(f"  {s['date']}  {s.get('reps') or '?'} x {s.get('rep_minutes') or '?'} min  "
                         f"{fmt_pace(s['rep_pace'])}/km at HR {s['rep_avg_hr']}"
                         + (f"  ({deg(s['temp_c'])})" if s.get("temp_c") is not None else ""))
    lines += ["", "Signals:"] + [f"  {s['code']:<20} {s['text']}" for s in r["signals"]]
    lines += ["", "These are measurements, not decisions: weigh them with what the runner says (sleep, work, "
                  "niggles, goals) before changing the plan, and keep the load limits (check_week.py)."]
    return "\n".join(lines)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--activities", nargs="+", required=True)
    ap.add_argument("--sessions")
    ap.add_argument("--since")
    ap.add_argument("--until")
    ap.add_argument("--block-weeks", type=int, default=4)
    ap.add_argument("--easy-max-hr", type=int, help="steady runs above this average HR aren't easy runs "
                                                     "(default: > 8 %% above their median HR)")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()
    acts = load_activities(args.activities)
    if not acts:
        sys.exit("no activities found")
    until = args.until or default_until(acts)
    sessions = load_rows(args.sessions) if args.sessions else []
    result = audit(acts, sessions, args.since, until, args.block_weeks, args.easy_max_hr)
    print(json.dumps(result, ensure_ascii=False, indent=1) if args.json else render(result))


if __name__ == "__main__":
    main()
