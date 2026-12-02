#!/usr/bin/env python3
"""Strava connector data: the shapes it returns, sessions read from its laps, the progress audit.

Run from the repository root:  python3 -m unittest discover -s tests -v
Fictional data only, in the shapes the Strava connector (mcp.strava.com) returns.
"""
import json
import pathlib
import subprocess
import sys
import tempfile
import unittest
from datetime import date, timedelta

SCRIPTS = pathlib.Path(__file__).resolve().parent.parent / "skills" / "running-coach" / "scripts"
sys.path.insert(0, str(SCRIPTS))

import strava_data  # noqa: E402
import progress_audit  # noqa: E402


def run(script, *args):
    proc = subprocess.run([sys.executable, str(SCRIPTS / script), *map(str, args)], capture_output=True, text=True)
    if proc.returncode not in (0, 1):
        raise AssertionError(f"{script} crashed:\n{proc.stderr}")
    return proc


def connector_activity(day, km, minutes, sport="Run", elev=20.0, units="km", temp=None, aid=None, hh=18):
    """One activity as list_activities returns it; units 'km' (use_preferred_units), 'm' (raw SI) or 'mi'."""
    dist = {"km": km, "m": km * 1000, "mi": km / 1.609344}[units]
    elev_v = elev / 0.3048 if units == "mi" else elev
    a = {"id": aid or f"{day}{sport}{km}", "name": f"{sport} {km}", "sport_type": sport,
         "start_local": f"{day}T{hh:02d}:00:00", "is_trainer": False,
         "summary": {"distance": dist, "moving_time": round(minutes * 60), "elapsed_time": round(minutes * 60) + 30,
                     "elevation_gain": elev_v, "relative_effort": 20}}
    if units != "m":
        unit = "km" if units == "km" else "mi"
        a["summary"]["distance_display"] = f"{dist:.2f} {unit}"
    if temp is not None:
        a["weather"] = {"temperature": temp, "condition": "Cloudy"}
    return a


def page(acts, units="km"):
    vu = {"distance": {"km": "km", "m": "meters", "mi": "miles"}[units],
          "elevation_gain": "feet" if units == "mi" else "meters", "moving_time": "seconds",
          "weather.temperature": "celsius"}
    return {"activities": acts, "has_next_page": False, "value_units": vu}


def training(weeks, km_per_week, start=date(2026, 7, 6), long_km=None, temps=None):
    """Three runs a week (Tue, Thu, Sun); the Sunday run is the long one. km_per_week: number or list."""
    acts = []
    for w in range(weeks):
        total = km_per_week[w] if isinstance(km_per_week, list) else km_per_week
        lk = (long_km[w] if isinstance(long_km, list) else long_km) or total * 0.4
        rest = (total - lk) / 2
        mon = start + timedelta(weeks=w)
        t = temps[w] if temps else None
        for off, km in ((1, rest), (3, rest), (6, lk)):
            if km > 0:
                acts.append(connector_activity((mon + timedelta(days=off)).isoformat(), round(km, 2), km * 6.8, temp=t))
        acts.append(connector_activity((mon + timedelta(days=5)).isoformat(), 0, 60, sport="WeightTraining", elev=0))
    return acts


class TempDir(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = pathlib.Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def write(self, name, data):
        path = self.dir / name
        path.write_text(json.dumps(data) if not isinstance(data, str) else data)
        return path


class Normalize(unittest.TestCase):
    def test_units_follow_value_units(self):
        for units in ("km", "m", "mi"):
            acts = strava_data.flatten(page([connector_activity("2026-11-03", 10.0, 65, units=units)], units))
            self.assertAlmostEqual(acts[0]["km"], 10.0, places=2, msg=units)
            self.assertAlmostEqual(acts[0]["elev_m"], 20.0, places=0, msg=units)
            self.assertEqual(acts[0]["date"], "2026-11-03")

    def test_display_string_decides_without_a_units_map(self):
        a = connector_activity("2026-11-03", 8.0, 50)
        self.assertAlmostEqual(strava_data.flatten([a])[0]["km"], 8.0, places=2)

    def test_strava_api_shape_still_reads(self):
        a = {"id": 1, "start_date_local": "2026-11-03T07:00:00Z", "type": "Run", "distance": 12000,
             "moving_time": 3900, "total_elevation_gain": 80, "average_heartrate": 140}
        n = strava_data.flatten([a])[0]
        self.assertEqual((n["km"], n["elev_m"], n["avg_hr"]), (12.0, 80, 140))

    def test_several_pages_and_duplicates(self):
        a = connector_activity("2026-11-03", 10.0, 65, aid="7")
        acts = strava_data.flatten([page([a]), page([a, connector_activity("2026-11-05", 6.0, 40, aid="8")])])
        self.assertEqual([x["id"] for x in acts], ["7", "8"])


class ConnectorInOtherScripts(TempDir):
    def test_check_week_reads_connector_pages(self):
        hist = page(training(4, 30, start=date(2026, 10, 5)))
        data = {"week_role": "build", "today": "2026-11-01", "days": ["tue", "thu", "sun"], "history": hist,
                "plan": [{"date": "2026-11-03", "type": "easy", "minutes": 50, "km": 7.5},
                         {"date": "2026-11-05", "type": "easy", "minutes": 50, "km": 7.5},
                         {"date": "2026-11-08", "type": "long", "minutes": 90, "km": 13}]}
        out = run("check_week.py", self.write("w.json", data)).stdout
        self.assertIn("30 km", out)                   # previous weeks were read, in km
        self.assertIn("Longest allowed run", out)

    def test_terrain_reads_connector_pages(self):
        out = run("terrain.py", self.write("p.json", page(training(2, 30)))).stdout
        self.assertIn("All runs: 6 runs", out)


class Weeks(TempDir):
    def test_gaps_are_zero_weeks_and_cross_training_counts(self):
        acts = training(2, 30) + training(1, 20, start=date(2026, 7, 27))
        ws = strava_data.weeks(strava_data.flatten(page(acts)))
        self.assertEqual([w["runs"] for w in ws], [3, 3, 0, 3])
        self.assertEqual(ws[2]["km"], 0.0)
        self.assertEqual(ws[0]["cross_min"], {"WeightTraining": 60})
        self.assertAlmostEqual(ws[0]["long_km"], 12.0, places=1)

    def test_history_summary_reads_the_weeks_json(self):
        p = self.write("p.json", page(training(6, 30)))
        weeks = run("strava_data.py", "weeks", p, "--json").stdout
        out = run("history_summary.py", "--weeks", self.write("w.json", weeks)).stdout
        self.assertIn("km/week", out)
        self.assertIn("Biggest week", out)


def perf(laps, avg_hr=140, max_hr=170):
    """get_activity_performance laps: (seconds, metres, avg HR, max HR)."""
    return {"average_heartrate": avg_hr, "max_heartrate": max_hr,
            "laps": [{"moving_time": t, "elapsed_time": t, "distance": d, "avg_speed": d / t, "avg_hr": h,
                      "max_hr": m} for t, d, h, m in laps]}


class Session(TempDir):
    def test_timed_reps_with_a_warm_up_as_long_as_them(self):
        # 12 min warm-up, 3 x 12 min, 2 min jogs, strides, cool-down: the warm-up is not a rep
        laps = [(720, 1750, 128, 135), (720, 2040, 150, 156), (120, 280, 138, 150), (720, 2060, 153, 159),
                (120, 280, 140, 152), (720, 2080, 156, 162), (120, 280, 141, 152),
                (20, 75, 145, 150), (60, 140, 140, 150), (20, 76, 146, 151), (600, 1450, 138, 150)]
        res = strava_data.analyze(perf(laps), lthr=165, threshold_pace="5:30")
        self.assertEqual(res["kind"], "intervals")
        self.assertEqual(len(res["reps"]), 3)
        self.assertEqual(res["rep_minutes"], 12.0)
        self.assertEqual(res["strides"], 2)
        self.assertEqual(res["recovery_hr"], 139)       # the jogs between reps, not after the last
        self.assertIsNotNone(res["warmup"])
        self.assertGreater(res["rep_change"], 0)        # the last rep was the fastest

    def test_measured_reps_differ_in_time(self):
        laps = [(900, 2200, 125, 135)] + [(240 + k, 1000, 160 + k, 168) if i % 2 == 0 else (90, 200, 140, 150)
                                          for k in range(3) for i in range(2)] + [(600, 1400, 135, 140)]
        res = strava_data.analyze(perf(laps))
        self.assertEqual(res["kind"], "intervals")
        self.assertEqual([r["km"] for r in res["reps"]], [1.0, 1.0, 1.0])

    def test_auto_laps_are_a_steady_run_with_drift(self):
        laps = [(400, 1000, 130 + k, 140) for k in range(12)] + [(40, 100, 141, 142)]
        res = strava_data.analyze(perf(laps, avg_hr=136), easy_cap=138)
        self.assertEqual(res["kind"], "steady")
        self.assertGreater(res["decoupling"], 3)        # same pace, HR creeping up
        self.assertGreater(res["above_cap_pct"], 0)
        self.assertAlmostEqual(res["ef"], 150 / 136, places=2)

    def test_a_few_long_laps_are_steady_without_drift(self):
        res = strava_data.analyze(perf([(600, 1500, 125, 135), (4200, 10300, 137, 150), (900, 2500, 147, 155)], 138))
        self.assertEqual(res["kind"], "steady")
        self.assertIsNone(res.get("decoupling"))

    def test_json_row_has_the_analyze_session_keys(self):
        laps = [(800, 2000, 125, 135), (600, 1850, 156, 163), (120, 230, 132, 150), (600, 1830, 157, 164),
                (120, 230, 131, 150), (600, 1820, 158, 165), (700, 1750, 145, 160)]
        out = run("strava_data.py", "session", self.write("s.json", perf(laps)), "--date", "2026-11-25",
                  "--lthr", "160", "--json").stdout
        row = json.loads(out)
        for key in ("date", "km", "minutes", "kind", "reps", "rep_km", "rep_pace", "rep_cv", "rep_max_hr"):
            self.assertIn(key, row)
        self.assertEqual((row["kind"], row["reps"], row["date"]), ("intervals", 3, "2026-11-25"))


class ProgressAudit(TempDir):
    def audit(self, acts, sessions=(), since="2026-07-06", until=None):
        return progress_audit.audit(strava_data.flatten(page(acts)), list(sessions), since,
                                    until or "2026-11-29", 4)

    def codes(self, r):
        return {s["code"] for s in r["signals"]}

    def test_flat_volume_is_a_plateau(self):
        r = self.audit(training(21, 30))
        self.assertIn("VOLUME_PLATEAU", self.codes(r))
        trend = next(s for s in r["signals"] if s["code"] == "VOLUME_TREND")
        self.assertIn("flat", trend["text"])

    def test_steady_build_is_rising_not_a_plateau(self):
        r = self.audit(training(21, [20 + i for i in range(21)]))
        self.assertNotIn("VOLUME_PLATEAU", self.codes(r))
        self.assertIn("rising", next(s for s in r["signals"] if s["code"] == "VOLUME_TREND")["text"])

    def test_long_run_stalled_and_its_share(self):
        r = self.audit(training(21, 30, long_km=14))
        self.assertIn("LONG_RUN_STALLED", self.codes(r))
        self.assertIn("LONG_SHARE_HIGH", self.codes(r))

    def test_spike_and_week_off(self):
        kms = [30] * 21
        kms[10], kms[15] = 0, 45
        r = self.audit(training(21, kms))
        self.assertIn("WEEKS_OFF", self.codes(r))
        self.assertIn("WEEKLY_SPIKES", self.codes(r))

    def test_many_spikes_say_which_are_listed(self):
        kms = [30] * 21
        for w in (3, 7, 11, 15, 19):
            kms[w] = 45
        text = next(s for s in self.audit(training(21, kms))["signals"] if s["code"] == "WEEKLY_SPIKES")["text"]
        self.assertTrue(text.startswith("5 week(s)"), text)
        self.assertIn("latest 4 of 5", text)

    def test_flat_efficiency_in_the_cold_and_quality_trend(self):
        temps = [22 - i for i in range(21)]
        acts = training(21, 30, temps=temps)
        steady = [{"date": (date(2026, 7, 12) + timedelta(weeks=w)).isoformat(), "kind": "steady", "km": 12,
                   "ef": 1.09, "avg_hr": 136} for w in range(0, 21, 2)]
        steady.append({"date": "2026-09-02", "kind": "steady", "km": 7, "ef": 1.11, "avg_hr": 160})  # a tempo
        reps = [{"date": (date(2026, 9, 22) + timedelta(weeks=w)).isoformat(), "kind": "intervals", "km": 10,
                 "rep_pace": 360 - 4 * w, "rep_avg_hr": 152, "reps": 3, "rep_minutes": 10} for w in range(9)]
        r = self.audit(acts, steady + reps)
        codes = self.codes(r)
        self.assertIn("EASY_EF_FLAT", codes)
        self.assertIn("TEMPERATURE_CONFOUND", codes)
        self.assertIn("QUALITY_IMPROVING", codes)
        self.assertEqual(r["aerobic"]["left_out"], ["2026-09-02"])

    def test_cli_reads_json_lines_and_skips_the_week_in_progress(self):
        acts = training(10, 30) + [connector_activity("2026-09-15", 8, 50)]   # a Tuesday after the last full week
        rows = "\n".join(json.dumps({"date": (date(2026, 7, 12) + timedelta(weeks=w)).isoformat(), "kind": "steady",
                                     "ef": 1.08 + w * 0.01, "avg_hr": 135, "km": 12}) for w in range(10))
        out = run("progress_audit.py", "--activities", self.write("p.json", page(acts)),
                  "--sessions", self.write("s.jsonl", rows)).stdout
        self.assertIn(".. 2026-09-13", out)
        self.assertIn("EASY_EF_RISING", out)


if __name__ == "__main__":
    unittest.main()
