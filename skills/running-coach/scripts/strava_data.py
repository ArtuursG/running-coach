#!/usr/bin/env python3
"""Strava connector output -> the shapes the other scripts read, and sessions read from laps.

Usage:
  strava_data.py weeks page1.json [page2.json ...] [--since 2026-07-01] [--until 2026-11-29] [--json]
  strava_data.py runs  page1.json [page2.json ...] [--since ...] [--until ...] [--json]
  strava_data.py session perf.json --date 2026-11-25 [--lthr 160] [--threshold-pace 5:30]
                         [--easy-cap 140] [--title "3 x 10 min"] [--json]

Pages are list_activities / search_activities responses saved as they came ({"activities": [...],
"value_units": {...}}), several pages or a plain list of activities. Both shapes Strava has used
are read:
  connector (mcp.strava.com):  start_local, sport_type, summary.{distance, moving_time,
                               elevation_gain}, units from the page's value_units (km with
                               use_preferred_units, metres without; miles and feet for imperial)
  Strava API v3:               start_date_local, distance (m), moving_time (s), total_elevation_gain

weeks    Weekly running totals from Monday, weeks without a run kept as zeros, plus the minutes of
         every other sport. `--json` writes the list that history_summary.py --weeks and
         check_week.py "history_weeks" read.
runs     One simple row per run (date, km, minutes, elev_m, pace, name): terrain.py and
         check_week.py "history" read these, and progress_audit.py builds on them.
session  get_activity_performance output for one run. Strava laps carry no Warmup/Active/Rest
         labels, so the set is found from the laps themselves: laps of the same length (a timed
         or measured watch step) that run clearly faster than the rest are the reps; the slower
         laps of the same pattern are recoveries; laps under a minute that are faster still are
         strides. Even 1 km auto-laps, or a few long laps, are a steady run. Reps get pace,
         evenness (CV of speed), first-to-last change, average and max HR, HR as % of LTHR and %
         of threshold speed; steady runs get efficiency (m/min per beat), the lap-based
         pace:HR drift (first vs second half after 10 minutes, 4+ laps) and time above the easy cap. `--json` prints one row
         in the shape of analyze_session.py --json, for progress_audit.py, block_report.py,
         season_plan.py actuals and zones.py suggest.

Only the standard library. Nothing goes online, and positions (polylines) are never read.
"""
import argparse
import json
import statistics
import sys
from collections import defaultdict
from datetime import date, timedelta

MILE_KM = 1.609344
FOOT_M = 0.3048
AUTO_LAP_SHARE = 0.7    # this share of laps at 1 km (or 1 mile) = auto-laps = an unstructured run
SAME_LAP = 0.05         # laps within 5 % of each other's time (or distance) are one kind of step
REP_FASTER = 1.05       # the rep group runs at least 5 % faster than the median of the other laps
STRIDE_MAX_S = 60       # laps shorter than this are strides when they're fast
WARMUP_S = 600          # pace:HR drift skips the first 10 minutes


# ---- activities -------------------------------------------------------------------------------

def _units(page_units, summary):
    """(km per distance unit, m per elevation unit) for one activity."""
    du = str((page_units or {}).get("distance") or "").lower()
    eu = str((page_units or {}).get("elevation_gain") or (page_units or {}).get("total_elevation_gain") or "").lower()
    if not du:  # no map: read the display string the connector adds with use_preferred_units
        disp = str(summary.get("distance_display") or "")
        du = "km" if disp.endswith(" km") else "mi" if disp.endswith(" mi") else "meters"
        edisp = str(summary.get("elevation_gain_display") or "")
        eu = eu or ("feet" if edisp.endswith(" ft") else "meters")
    per_km = 1.0 if du in ("km", "kilometers", "kilometres") else MILE_KM if du in ("mi", "mile", "miles") else 0.001
    per_m = FOOT_M if eu in ("ft", "feet", "foot") else 1.0
    return per_km, per_m


def normalize(a, page_units=None):
    """One activity in either Strava shape -> a flat dict, or None without a date."""
    s = a.get("summary") if isinstance(a.get("summary"), dict) else a
    day = str(a.get("start_local") or a.get("start_date_local") or a.get("start_date") or a.get("date") or "")
    if len(day) < 10:
        return None
    per_km, per_m = _units(page_units, s)
    dist = s.get("distance") or 0
    elev = s.get("elevation_gain", s.get("total_elevation_gain")) or 0
    moving = s.get("moving_time") or s.get("elapsed_time") or 0
    km = float(dist) * per_km
    if not dist and s.get("km") is not None:  # already simple rows (date, km, minutes, elev_m)
        km, moving, elev, per_m = float(s["km"]), float(s.get("minutes") or 0) * 60, s.get("elev_m") or 0, 1.0
    return {
        "id": str(a.get("id", "")), "date": day[:10], "start": day[:19], "name": a.get("name") or a.get("title") or "",
        "description": a.get("description") or "", "sport": a.get("sport_type") or a.get("sport") or a.get("type") or "Run",
        "km": round(km, 3), "minutes": round(float(moving) / 60, 2), "elev_m": round(float(elev) * per_m, 1),
        "avg_hr": a.get("average_heartrate") or s.get("average_heartrate"),
        "relative_effort": s.get("relative_effort") or a.get("suffer_score"),
        "trainer": bool(a.get("is_trainer") or a.get("trainer")),
        "temp_c": (a.get("weather") or {}).get("temperature", a.get("temp_c")) if _celsius(page_units) else None,
    }


def _celsius(page_units):
    unit = str((page_units or {}).get("weather.temperature") or "celsius").lower()
    return unit.startswith("c")


def is_run(sport):
    return "run" in str(sport).lower()


def pages(data):
    """Whatever was saved -> [(activity, value_units)]."""
    if isinstance(data, dict):
        if "activities" in data:
            return [(a, data.get("value_units")) for a in data["activities"]]
        return [(data, None)]
    out = []
    for item in data or []:
        out += pages(item) if isinstance(item, dict) and "activities" in item else [(item, None)]
    return out


def flatten(data):
    """Normalized activities from any saved shape, unknown items dropped, duplicates (same id) once."""
    seen, out = set(), []
    for a, units in pages(data):
        if not isinstance(a, dict):
            continue
        n = normalize(a, units)
        if not n or (n["id"] and n["id"] in seen):
            continue
        seen.add(n["id"])
        out.append(n)
    return sorted(out, key=lambda r: r["start"])


def looks_like_strava_connector(items):
    """True for connector-shaped activities (nested summary / start_local), which other scripts can't read."""
    return any(isinstance(a, dict) and ("start_local" in a or isinstance(a.get("summary"), dict))
               for a, _ in pages(items))


def as_workouts(history):
    """check_week.py / terrain.py helper: connector pages -> simple rows; anything else unchanged."""
    if not looks_like_strava_connector(history):
        return history
    return [{"date": r["date"], "km": r["km"], "minutes": r["minutes"], "sport": r["sport"],
             "elev_m": r["elev_m"], "title": r["name"]} for r in flatten(history)]


def load(paths):
    acts = []
    for p in paths:
        with open(p) as f:
            acts += flatten(json.load(f))
    seen, out = set(), []
    for a in sorted(acts, key=lambda r: r["start"]):
        key = a["id"] or (a["start"], a["km"])
        if key not in seen:
            seen.add(key)
            out.append(a)
    return out


def within(acts, since=None, until=None):
    return [a for a in acts if (not since or a["date"] >= since) and (not until or a["date"] <= until)]


def monday(d):
    return d - timedelta(days=d.weekday())


def weeks(acts, since=None, until=None):
    """Weekly totals from Monday: running km/min/longest, number of runs, other sports in minutes."""
    acts = within(acts, since, until)
    if not acts:
        return []
    w = defaultdict(lambda: {"minutes": 0.0, "km": 0.0, "long_min": 0.0, "long_km": 0.0, "runs": 0,
                             "cross_min": defaultdict(float)})
    for a in acts:
        k = monday(date.fromisoformat(a["date"]))
        if is_run(a["sport"]):
            w[k]["minutes"] += a["minutes"]
            w[k]["km"] += a["km"]
            w[k]["runs"] += 1
            w[k]["long_min"] = max(w[k]["long_min"], a["minutes"])
            w[k]["long_km"] = max(w[k]["long_km"], a["km"])
        else:
            w[k]["cross_min"][a["sport"] or "Other"] += a["minutes"]
    first = monday(date.fromisoformat(since)) if since else min(w)
    last = monday(date.fromisoformat(until)) if until else max(w)
    out, k = [], first
    while k <= last:
        x = w[k] if k in w else None
        out.append({"week_start": k.isoformat(), "runs": x["runs"] if x else 0,
                    "km": round(x["km"], 1) if x else 0.0, "minutes": round(x["minutes"]) if x else 0,
                    "long_min": round(x["long_min"]) if x else 0, "long_km": round(x["long_km"], 1) if x else 0.0,
                    "cross_min": {s: round(m) for s, m in sorted(x["cross_min"].items())} if x else {}})
        k += timedelta(days=7)
    return out


def fmt_pace(sec_per_km):
    if not sec_per_km:
        return "--"
    s = int(round(sec_per_km))
    return f"{s // 60}:{s % 60:02d}"


def fmt_min(m):
    m = int(round(m))
    return f"{m // 60}:{m % 60:02d}"


def run_rows(acts, since=None, until=None):
    rows = []
    for a in within(acts, since, until):
        if not is_run(a["sport"]) or a["km"] < 0.5:
            continue
        rows.append({"date": a["date"], "id": a["id"], "name": a["name"], "sport": a["sport"],
                     "km": round(a["km"], 2), "minutes": round(a["minutes"], 1), "elev_m": a["elev_m"],
                     "pace": round(a["minutes"] * 60 / a["km"]), "avg_hr": a["avg_hr"],
                     "relative_effort": a["relative_effort"], "temp_c": a["temp_c"],
                     "description": a["description"]})
    return rows


# ---- one session from its laps ----------------------------------------------------------------

def parse_pace(text):
    m, s = str(text).split(":")
    return int(m) * 60 + float(s)


def laps_of(perf):
    out = []
    for i, lap in enumerate(perf.get("laps") or []):
        t = lap.get("moving_time") or lap.get("elapsed_time") or 0
        d = lap.get("distance") or 0
        if t < 5 or d < 10:
            continue
        v = lap.get("avg_speed") or d / t
        out.append({"i": i, "t": float(t), "d": float(d), "v": float(v), "hr": lap.get("avg_hr") or None,
                    "hr_max": lap.get("max_hr") or None, "grade": lap.get("avg_grade") or 0.0,
                    "gain": lap.get("elevation_gain") or 0.0})
    return out


def _close(a, b, tol=SAME_LAP):
    return abs(a - b) <= max(tol * max(a, b), 3)


def auto_laps(laps):
    body = laps[:-1] if len(laps) > 2 else laps
    if not body:
        return True
    at = sum(1 for x in body if abs(x["d"] - 1000) <= 30 or abs(x["d"] - 1609.3) <= 40)
    return at / len(body) >= AUTO_LAP_SHARE


def groups(laps):
    """Laps of one kind: same time (timed steps) or same distance (measured steps), 2+ of them."""
    found = []
    for key in ("t", "d"):
        pool = sorted(laps, key=lambda x: x[key])
        cur = []
        for lap in pool:
            if cur and not _close(cur[0][key], lap[key]):
                if len(cur) >= 2:
                    found.append(cur)
                cur = []
            cur.append(lap)
        if len(cur) >= 2:
            found.append(cur)
    return found


def find_set(laps):
    """(reps, recoveries, strides) or None for a steady run."""
    if len(laps) <= 3 or auto_laps(laps):
        return None
    long_groups = [g for g in groups(laps) if statistics.mean(x["t"] for x in g) >= STRIDE_MAX_S]
    best = None
    for g in long_groups:
        top = statistics.median(x["v"] for x in g)
        g = [x for x in g if x["v"] >= top * 0.92]   # a warm-up as long as the reps isn't one
        if len(g) < 2:
            continue
        ids = {x["i"] for x in g}
        rest = [x["v"] for x in laps if x["i"] not in ids and x["t"] >= STRIDE_MAX_S]
        if not rest:
            continue
        lead = statistics.mean(x["v"] for x in g) / statistics.median(rest)
        if lead >= REP_FASTER and (not best or lead > best[0] or
                                   (abs(lead - best[0]) < 0.02 and len(g) > len(best[1]))):
            best = (lead, g)
    if not best:
        return None
    reps = sorted(best[1], key=lambda x: x["i"])
    rep_ids = {x["i"] for x in reps}
    rep_v = statistics.mean(x["v"] for x in reps)
    # the lap right after each rep (except after the last one) is its recovery
    by_i = {x["i"]: x for x in laps}
    order = [x["i"] for x in laps]
    recs = []
    for r in reps[:-1]:
        pos = order.index(r["i"])
        nxt = by_i[order[pos + 1]] if pos + 1 < len(order) else None
        if nxt and nxt["i"] not in rep_ids and nxt["v"] < rep_v:
            recs.append(nxt)
    rec_ids = {x["i"] for x in recs}
    steady = [x["v"] for x in laps if x["i"] not in rep_ids | rec_ids and x["t"] >= STRIDE_MAX_S] \
        or [x["v"] for x in laps if x["i"] not in rep_ids]
    easy_v = statistics.median(steady)
    strides = [x for x in laps if x["t"] < STRIDE_MAX_S and x["i"] not in rep_ids and x["v"] >= easy_v * 1.12]
    return reps, recs, strides


def analyze(perf, lthr=None, threshold_pace=None, easy_cap=None):
    laps = laps_of(perf)
    if not laps:
        raise ValueError("no laps with time and distance in this file (is it get_activity_performance output?)")
    total_d = sum(x["d"] for x in laps)
    total_t = sum(x["t"] for x in laps)
    thr_v = 1000 / parse_pace(threshold_pace) if threshold_pace else None
    res = {"km": round(total_d / 1000, 2), "minutes": round(total_t / 60, 1),
           "pace": round(total_t / total_d * 1000), "avg_hr": perf.get("average_heartrate"),
           "max_hr": perf.get("max_heartrate"), "gain_per_km": round(sum(x["gain"] for x in laps) / max(total_d / 1000, 1))}
    found = find_set(laps)
    if found:
        reps, recs, strides = found
        speeds = [x["v"] for x in reps]
        hrs = [x["hr"] for x in reps if x["hr"]]
        res.update(kind="intervals", reps=[{
            "n": k + 1, "minutes": round(x["t"] / 60, 2), "km": round(x["d"] / 1000, 2), "pace": round(1000 / x["v"]),
            "hr": round(x["hr"]) if x["hr"] else None, "hr_max": x["hr_max"],
            "pct_thr": round(x["v"] / thr_v * 100, 1) if thr_v else None} for k, x in enumerate(reps)])
        res.update(rep_pace=round(1000 / statistics.mean(speeds)),
                   rep_cv=round(statistics.pstdev(speeds) / statistics.mean(speeds) * 100, 1),
                   rep_change=round((speeds[-1] - speeds[0]) / speeds[0] * 100, 1),
                   rep_avg_hr=round(statistics.mean(hrs)) if hrs else None,
                   rep_max_hr=max((x["hr_max"] for x in reps if x["hr_max"]), default=None),
                   rep_hr_rise=round(hrs[-1] - hrs[0]) if len(hrs) >= 2 else None,
                   rep_minutes=round(statistics.mean(x["t"] for x in reps) / 60, 1),
                   rep_km=round(statistics.mean(x["d"] for x in reps) / 1000, 2),
                   pct_thr=round(statistics.mean(speeds) / thr_v * 100, 1) if thr_v else None,
                   pct_lthr=round(statistics.mean(hrs) / lthr * 100, 1) if hrs and lthr else None,
                   recovery_hr=round(statistics.mean(x["hr"] for x in recs if x["hr"]))
                   if any(x["hr"] for x in recs) else None,
                   strides=len(strides), strides_pace=round(1000 / statistics.mean(x["v"] for x in strides)) if strides else None)
        first, last = laps[0], laps[-1]
        res["warmup"] = {"minutes": round(first["t"] / 60, 1), "pace": round(1000 / first["v"]), "hr": first["hr"]} \
            if first["i"] < reps[0]["i"] else None
        res["cooldown"] = {"minutes": round(last["t"] / 60, 1), "pace": round(1000 / last["v"]), "hr": last["hr"]} \
            if last["i"] > reps[-1]["i"] else None
    else:
        res["kind"] = "steady"
        hr = perf.get("average_heartrate")
        res["ef"] = round(total_d / total_t * 60 / hr, 3) if hr else None
        with_hr = [x for x in laps if x["hr"]]
        acc, settled = 0.0, []
        for x in with_hr:          # drift is read after a 10-minute warm-up, as analyze_session.py does
            if acc >= WARMUP_S:
                settled.append(x)
            acc += x["t"]
        if len(settled) >= 4 and sum(x["t"] for x in settled) >= 1200:
            with_hr_all, with_hr = with_hr, settled
            half, acc, a, b = sum(x["t"] for x in with_hr) / 2, 0.0, [], []
            for x in with_hr:
                (a if acc < half else b).append(x)
                acc += x["t"]
            ef_a = sum(x["d"] for x in a) / sum(x["t"] for x in a) / (sum(x["hr"] * x["t"] for x in a) / sum(x["t"] for x in a))
            ef_b = sum(x["d"] for x in b) / sum(x["t"] for x in b) / (sum(x["hr"] * x["t"] for x in b) / sum(x["t"] for x in b))
            res["decoupling"] = round((ef_a - ef_b) / ef_a * 100, 1)
            with_hr = with_hr_all
        if easy_cap:
            above = sum(x["t"] for x in with_hr if x["hr"] > easy_cap)
            res["above_cap_pct"] = round(above / max(sum(x["t"] for x in with_hr), 1) * 100)
        res["laps"] = len(laps)
    return res


def row(res, day, title=None):
    """analyze_session.py --json shape (+ a few Strava extras)."""
    out = {"date": day, "km": round(res["km"], 1), "minutes": round(res["minutes"]), "kind": res["kind"],
           "pace": res["pace"], "avg_hr": res["avg_hr"]}
    if res["kind"] == "intervals":
        out.update({k: res[k] for k in ("rep_km", "rep_minutes", "rep_pace", "rep_cv", "rep_max_hr", "rep_avg_hr",
                                        "rep_change", "pct_thr", "pct_lthr", "recovery_hr", "strides")})
        out["reps"] = len(res["reps"])
    else:
        out.update(ef=res["ef"], decoupling=res.get("decoupling"), gain_per_km=res["gain_per_km"])
    if title:
        out["title"] = title
    return out


def print_session(res, day, lthr):
    print(f"{day}: {res['km']:.2f} km in {fmt_min(res['minutes'])}, {fmt_pace(res['pace'])}/km, "
          f"avg HR {res['avg_hr'] or '--'}")
    if res["kind"] == "intervals":
        n = len(res["reps"])
        print(f"Set: {n} x {res['rep_minutes']:g} min (~{res['rep_km']:.2f} km), mean {fmt_pace(res['rep_pace'])}/km"
              + (f" = {res['pct_thr']} % of threshold speed" if res["pct_thr"] else ""))
        if res.get("warmup"):
            w = res["warmup"]
            print(f"  warm-up {w['minutes']:g} min at {fmt_pace(w['pace'])}/km, HR {w['hr'] and round(w['hr'])}")
        print(f"  {'rep':>3} {'min':>5} {'km':>5} {'pace':>6} {'HR':>4} {'max':>4} {'%thr':>5}")
        for r in res["reps"]:
            print(f"  {r['n']:>3} {r['minutes']:>5.1f} {r['km']:>5.2f} {fmt_pace(r['pace']):>6} {r['hr'] or '--':>4} "
                  f"{r['hr_max'] or '--':>4} {r['pct_thr'] or '--':>5}")
        even = "even" if res["rep_cv"] <= 2 else "uneven" if res["rep_cv"] > 4 else "fairly even"
        print(f"  evenness CV {res['rep_cv']} % ({even}); first to last {res['rep_change']:+.1f} % speed"
              + (" (faded)" if res["rep_change"] <= -3 else " (finished faster)" if res["rep_change"] >= 3 else ""))
        if res["rep_avg_hr"]:
            line = f"  reps avg HR {res['rep_avg_hr']}, max {res['rep_max_hr']}"
            if lthr:
                line += f" = {res['pct_lthr']} % of LTHR {lthr}"
                if res["rep_max_hr"] and res["rep_max_hr"] > lthr + 3 and (res["pct_thr"] or 100) < 97:
                    line += "; max HR above LTHR at sub-threshold pace: check fatigue, heat, or the zones"
            if res["rep_hr_rise"] is not None:
                line += f"; HR rose {res['rep_hr_rise']:+d} from first to last rep"
            print(line)
        if res["recovery_hr"]:
            print(f"  recoveries avg HR {res['recovery_hr']}")
        if res["strides"]:
            print(f"  strides: {res['strides']} at ~{fmt_pace(res['strides_pace'])}/km")
        if res.get("cooldown"):
            c = res["cooldown"]
            print(f"  cool-down {c['minutes']:g} min at {fmt_pace(c['pace'])}/km")
        print("Laps carry no step labels: check the set against the planned workout.")
    else:
        ef = f"EF {res['ef']:.2f} m/min per beat" if res["ef"] else "no HR: no efficiency"
        print(f"Steady run ({res['laps']} laps): {ef}"
              + (f"; pace:HR drift first vs second half {res['decoupling']:+.1f} %" if res.get("decoupling") is not None else ""))
        if res.get("decoupling") is not None:
            print("  under 5 % = aerobic and steady; over 5 % = above the aerobic threshold, too long, heat or "
                  "fatigue (lap averages, so a rough read)")
        if res.get("above_cap_pct") is not None:
            print(f"  {res['above_cap_pct']} % of the run above the easy cap")
        if res["gain_per_km"] >= 10:
            print(f"  hilly ({res['gain_per_km']} m/km): judge by HR, not pace")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("weeks", "runs"):
        p = sub.add_parser(name, help=f"{name} from saved list_activities / search_activities pages")
        p.add_argument("files", nargs="+")
        p.add_argument("--since")
        p.add_argument("--until")
        p.add_argument("--json", action="store_true")
    p = sub.add_parser("session", help="one run from get_activity_performance output")
    p.add_argument("file")
    p.add_argument("--date", required=True, help="the run's date (YYYY-MM-DD; the performance output has none)")
    p.add_argument("--lthr", type=int)
    p.add_argument("--threshold-pace")
    p.add_argument("--easy-cap", type=int)
    p.add_argument("--title")
    p.add_argument("--json", action="store_true")
    args = ap.parse_args()

    if args.cmd == "session":
        with open(args.file) as f:
            perf = json.load(f)
        try:
            res = analyze(perf, args.lthr, args.threshold_pace, args.easy_cap)
        except ValueError as e:
            sys.exit(str(e))
        if args.json:
            print(json.dumps(row(res, args.date, args.title), ensure_ascii=False))
        else:
            print_session(res, args.date, args.lthr)
        return

    acts = load(args.files)
    if not acts:
        sys.exit("no activities found in these files")
    if args.cmd == "weeks":
        ws = weeks(acts, args.since, args.until)
        if args.json:
            print(json.dumps(ws, ensure_ascii=False, indent=1))
            return
        print(f"{'week':<11}{'runs':>5}{'km':>7}{'h:mm':>7}{'longest':>9}  other sports (min)")
        for w in ws:
            other = ", ".join(f"{s} {m}" for s, m in w["cross_min"].items())
            print(f"{w['week_start']:<11}{w['runs']:>5}{w['km']:>7.1f}{fmt_min(w['minutes']):>7}"
                  f"{w['long_km']:>6.1f} km  {other}")
        return
    rows = run_rows(acts, args.since, args.until)
    if args.json:
        print(json.dumps(rows, ensure_ascii=False, indent=1))
        return
    print(f"{'date':<11}{'km':>7}{'time':>7}{'pace':>7}{'gain':>6}  name")
    for r in rows:
        print(f"{r['date']:<11}{r['km']:>7.2f}{fmt_min(r['minutes']):>7}{fmt_pace(r['pace']):>7}{r['elev_m']:>6.0f}  "
              f"{r['name'][:40]}")


if __name__ == "__main__":
    main()
