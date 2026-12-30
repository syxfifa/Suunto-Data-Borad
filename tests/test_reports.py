from datetime import date, datetime, timedelta
from csv import DictReader
import json
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch
from urllib.parse import urlencode

from fastapi.testclient import TestClient

from suunto.reports import (acwr_series, aerobic_efficiency_series, aurora_week, compare_metrics,
                            daily_report, dates, hr_zone_distribution, intensity_charts, midnight,
                            period_block_comparison, period_summary, pmc_series, recovery_baselines,
                            sparkline_points, sport_breakdown, training_milestones, week_bar_chart,
                            weekly_goal_progress, weekly_progress, wellness, workout_peer_baseline)
from suunto.wellness_fields import inspect_entry_fields
from suunto.maintenance import backup_reminder
from suunto.store import Store
from suunto.sync import Synchronizer, TZ
from suunto.web import create_app
from suunto.views import csv_cells, table_rows, workout_metrics


class ReportsTest(unittest.TestCase):
    def test_wellness_daily_review_links_sleep_and_training_to_selected_date(self):
        with TemporaryDirectory() as directory:
            store = Store(directory)
            store.initialize()
            day = midnight(date(2025, 6, 12))
            previous = day - timedelta(hours=4)
            morning = day + timedelta(hours=8)
            run = store.start("test", morning.isoformat())
            store.commit(run, "sleep", [("sleep", morning.isoformat(), {"entryData": {"Duration": 25200}})])
            store.commit(run, "workouts", [
                ("previous", previous.isoformat(), {"workoutName": "昨日慢跑", "totalDistance": 4000}),
                ("current", morning.isoformat(), {"workoutName": "今日骑行", "totalDistance": 10000}),
            ])
            params = {"start": "2025-06-12", "end": "2025-06-13", "chart_view": "table", "review_day": "2025-06-12"}
            with TestClient(create_app(directory)) as browser:
                view = browser.get("/sleep-recovery", params=params)
                self.assertEqual(view.status_code, 200)
                self.assertIn("<strong>7.0</strong> 小时", view.text)
                self.assertIn("昨日慢跑", view.text)
                self.assertIn("今日骑行", view.text)
                self.assertIn('review_day=2025-06-13#wellness-review">2025-06-13</a>', view.text)
                back = "/sleep-recovery?" + urlencode(params) + "#wellness-review"
                detail = browser.get("/workout", params={"id": "current", "return_to": back}).text
                self.assertIn(back.replace("&", "&amp;"), detail)
                self.assertIn("返回单日复盘", detail)
                bad = browser.get("/sleep-recovery", params={**params, "review_day": "2025-06-11"})
                self.assertEqual(bad.status_code, 422)
                self.assertIn("已显示范围内最后一天", bad.text)

    def test_weekly_progress_uses_the_same_checked_cutoff_for_both_weeks(self):
        begin = midnight(date(2026, 1, 12))
        now = begin + timedelta(days=2, hours=12)
        cutoff = now - timedelta(hours=2)
        offset = timedelta(days=7)
        rows = [((cutoff - timedelta(hours=1)).isoformat(), {"totalDistance": 8000}),
                ((cutoff + timedelta(hours=1)).isoformat(), {"totalDistance": 3000})]
        earlier = [((cutoff - offset - timedelta(hours=1)).isoformat(), {"totalDistance": 5000})]
        interval = lambda start, end: {"start_at": start.isoformat(), "end_at": end.isoformat()}
        current = interval(begin, cutoff)
        previous = interval(begin - offset, cutoff - offset)
        result = weekly_progress(rows, earlier, begin, now, [current, previous])
        self.assertEqual(result["km"], 11)
        self.assertEqual(result["delta"], {"km": 3, "n": 0, "at": cutoff})
        self.assertIsNone(weekly_progress(rows, earlier, begin, now, [current])["delta"])

    def test_home_freshness_links_to_source_and_calendar_retains_options(self):
        with TemporaryDirectory() as directory, TestClient(create_app(directory)) as browser:
            store = Store(directory)
            recorded = "2026-01-14T08:00:00+08:00"
            checked = "2026-01-16T09:15:00+08:00"
            run = store.start("fixture", checked)
            store.commit(run, "workouts", [("fixture", recorded, {"workoutId": "fixture"})], checked_at=checked)
            store.failure("sleep", None, None, "fixture missing")
            text = browser.get("/?day=2026-01-14&overview=28&chart_view=table").text
            self.assertIn("运动已检查 · 睡眠检查异常", text)
            self.assertIn("2026-01-16 09:15", text)
            self.assertIn('href="/settings?source=sleep#source-status-sleep"', text)
            self.assertIn('id="sync-details" class="settings-details" open', browser.get("/settings?source=sleep").text)
            self.assertIn('name="overview" value="28"', text)
            self.assertIn('name="chart_view" value="table"', text)
            self.assertEqual(browser.get("/?day=not-a-date").status_code, 422)

    def test_activity_listing_detail_comparison_and_export_share_units(self):
        with TemporaryDirectory() as directory:
            store = Store(directory)
            store.initialize()
            at = "2026-01-01T08:00:00+08:00"
            row = {"activityName": "Running", "totalDistance": 1234.56, "totalTimeSeconds": 611,
                   "hrAvgValue": 132, "tss": 16, "summary": {"pte": 2.7, "ascent": 22}}
            run = store.start("workout", at)
            store.commit(run, "workouts", [("example", at, row)])
            store.commit(run, "recovery", [("hrv", at, {"entryData": {"CapturedHRV": 43.5}})])
            listed = table_rows([(at, row)], "workouts")[0]
            detail = workout_metrics(row)
            compared = compare_metrics(row)
            exported = list(DictReader(csv_cells(store, format="columns", hrv_field="CapturedHRV")))
            activity = next(item for item in exported if item["record_key"] == "example")
            hrv = next(item for item in exported if item["record_key"] == "hrv")
            self.assertEqual((listed[2], detail["距离（km）"], compared[0], float(activity["distance_km"])), (1.23,) * 4)
            self.assertEqual((listed[3], detail["时长（分钟）"], compared[1], float(activity["duration_min"])), (10.18,) * 4)
            self.assertEqual((activity["pte"], hrv["hrv_ms"]), ("2.7", "43.5"))
    def test_period_distinguishes_verified_zero_missing_fields_and_unsynced_time(self):
        first = midnight(date(2026, 1, 1))
        second = first + timedelta(days=1)
        third = second + timedelta(days=1)
        coverage = [{"start_at": first.isoformat(), "end_at": second.isoformat()}]
        self.assertEqual(period_summary([], first, second, coverage)["n"], 0)
        pending = period_summary([], first, third, coverage)
        self.assertEqual((pending["n"], pending["km"], pending["confirmed_until"]), (None, None, second.isoformat()))
        rows = [((first + timedelta(hours=7)).isoformat(), {"totalDistance": 5000, "tss": 20}),
                ((first + timedelta(hours=8)).isoformat(), {"totalTimeSeconds": 1800}),
                (second.isoformat(), {"totalDistance": 10000, "tss": 50})]
        partial = period_summary(rows, first, second, coverage)
        self.assertEqual((partial["n"], partial["km"], partial["tss"], partial["tss_count"]), (2, None, None, 1))

    def test_aurora_week_uses_observed_resources_and_preserves_missing_days(self):
        first, chosen, today = date(2026, 11, 16), date(2026, 11, 18), date(2026, 11, 19)
        coverage = [{"start_at": midnight(first).isoformat(), "end_at": midnight(chosen).isoformat()}]
        workouts = [("2026-11-18T19:00:00+08:00", {"totalDistance": 5200, "totalTimeSeconds": 1800, "tss": 38})]
        sleep = [("2026-11-18T08:00:00+08:00", {"entryData":{"Duration": 25200, "SleepId": 1}})]
        recovery = [("2026-11-18T07:00:00+08:00", {"entryData":{"Balance":0.76}}),
                    ("2026-11-18T16:00:00+08:00", {"entryData":{"Balance":0.60}})]
        days, charts = aurora_week(first, chosen, today, workouts, sleep, recovery, coverage, {})
        self.assertEqual((days[2]["resource"], days[2]["sleep"], days[2]["km"]), (76, 7, 5.2))
        self.assertEqual(days[2]["resource_label"], "晨间身体资源")
        self.assertEqual(days[1]["tss"], 0)
        self.assertIsNone(days[3]["tss"])
        self.assertIsNone(days[4]["resource"])
        self.assertTrue(days[4]["future"])
        self.assertEqual(charts[1][0]["columns"]["TSS"][:4], [0, 0, 38, None])

    def test_acwr_requires_all_activity_tss_and_28_day_coverage(self):
        last = date(2026, 1, 28)
        first = last - timedelta(days=27)
        covered = [{"start_at": midnight(first).isoformat(),
                    "end_at": midnight(last + timedelta(days=1)).isoformat()}]
        rows = [(midnight(day).isoformat(), {"tss": 10}) for day in dates(first, last)]
        self.assertEqual(acwr_series(rows, last, last, covered)["columns"]["ACWR"], [1])
        self.assertEqual(acwr_series(rows, last, last, [])["columns"]["ACWR"], [None])
        rows[0][1].pop("tss")
        self.assertEqual(acwr_series(rows, last, last, covered)["columns"]["ACWR"], [None])

    def test_sleep_revisions_and_real_optional_fields(self):
        day = date(2026, 1, 2)
        sleep = [(f"2026-01-02T{hour}:00:00+08:00", {"entryData": {
            "Duration": duration, "SleepId": 7, "StartObserved": "2026-01-01T23:00:00+08:00",
            "EndObserved": "2026-01-02T06:00:00+08:00", "DeepObserved": 3600}})
            for hour, duration in (("07", 21600), ("08", 25200))]
        recovery = [("2026-01-02T07:05:00+08:00", {"entryData": {"Balance": 0.8, "StressState": 1,
                                                               "HrvObserved": 42}})]
        charts, rows, count, latest = wellness(sleep, recovery, [], [day], {
            "bedtime": "StartObserved", "wake": "EndObserved", "deep": "DeepObserved", "hrv": "HrvObserved"
        }, "seconds")
        self.assertEqual(count, 1)
        self.assertEqual(rows[0][-1], 7)
        self.assertEqual(charts[0]["columns"]["时长"], [7])
        self.assertEqual(charts[1]["columns"]["深睡"], [60])
        self.assertEqual(latest[0][1], 42)

    def test_auto_wellness_units_ambiguity_gaps_and_legacy_override(self):
        days = dates(date(2026, 1, 2), date(2026, 1, 3))
        at = "2026-01-02T08:00:00+08:00"
        sleep = [(at, {"entryData": {"deepSleepSeconds": 3600, "light_sleep_ms": 1800000,
                   "remDuration": 12, "remDurationUnit": "min", "SleepQuality": 88,
                   "Bedtime": "2026-01-01T15:00:00Z", "WakeTime": at, "SleepType": "night"}})]
        recovery = [(at, {"entryData": {"HRV": 51, "HRVUnit": "ms", "RestingHRBpm": 54}})]
        charts, rows, _, latest = wellness(sleep, recovery, [], days, {}, "seconds")
        stages = next(item["columns"] for item in charts if item["title"] == "睡眠阶段（分钟）")
        self.assertEqual(stages, {"深睡": [60, None], "浅睡": [30, None], "REM": [12, None]})
        self.assertEqual(rows[0][1:4], ["2026-01-01T23:00:00+08:00", at, "晚睡"])
        self.assertEqual([item[1] for item in latest], [51, 54])
        del recovery[0][1]["entryData"]["HRVUnit"]
        sleep[0][1]["entryData"]["DeepSleepMinutes"] = 25
        charts, _, _, latest = wellness(sleep, recovery, [], days, {"light": "DeepSleepMinutes"}, "minutes")
        stages = next(item["columns"] for item in charts if item["title"] == "睡眠阶段（分钟）")
        self.assertNotIn("深睡", stages)
        self.assertEqual(stages["浅睡"], [25, None])
        self.assertEqual([item[1] for item in latest], [54])

    def test_cross_midnight_sleep_archiving_and_native_nap_breakdown(self):
        with TemporaryDirectory() as directory:
            store = Store(directory)
            store.initialize()
            run = store.start("sleep_fixture", "2026-12-04T20:00:00+08:00")
            store.commit(run, "sleep", [
                # Day 1 -> Day 2: Suunto BedtimeStart/BedtimeEnd + IsNap false/true on Dec 2
                ("night-dec2", "2026-12-01T23:20:00+08:00", {"entryData": {
                    "SleepId": 101, "BedtimeStart": "2026-12-01T23:20:00+08:00",
                    "BedtimeEnd": "2026-12-02T06:20:00+08:00", "Duration": 25200, "IsNap": False,
                }}),
                ("nap-dec2", "2026-12-02T13:10:00+08:00", {"entryData": {
                    "SleepId": 101, "BedtimeStart": "2026-12-02T13:10:00+08:00",
                    "BedtimeEnd": "2026-12-02T13:40:00+08:00", "Duration": 1800, "IsNap": True,
                }}),
                # Day 2 -> Day 3: Only outer timestamp + Duration (no BedtimeEnd), plus unflagged short daytime sleep
                ("night-dec3", "2026-12-02T22:30:00+08:00", {"entryData": {
                    "SleepId": 202, "Duration": 28800, "IsNap": False,
                }}),
                ("unflagged-short-dec3", "2026-12-03T13:00:00+08:00", {"entryData": {
                    "SleepId": 202, "Duration": 1800,
                }}),
                # Day 3 -> Day 4: BedtimeStart + Duration only, conflicting IsNap vs SleepType skipped as ambiguous
                ("conflict-dec4", "2026-12-03T23:30:00+08:00", {"entryData": {
                    "SleepId": 303, "BedtimeStart": "2026-12-03T15:30:00Z",
                    "Duration": 21600, "IsNap": True, "SleepType": "night",
                }}),
            ], interval=("2026-12-01T12:00:00+08:00", "2026-12-04T20:00:00+08:00"))
            span = dates(date(2026, 12, 1), date(2026, 12, 4))
            charts, rows, count, _ = wellness(
                [(r["occurred_at"], json.loads(r["payload"]))
                 for r in store.query("SELECT occurred_at, payload FROM records WHERE source='sleep' ORDER BY occurred_at")],
                [], [], span, {}, "seconds",
            )
            self.assertEqual(count, 3)
            self.assertEqual(charts[0]["columns"]["时长"], [None, 7.5, 8.5, 6.0])
            # Afternoon nap at 13:10 must not skew Dec 2 bedtime (23:20 -> 23.33) or wake time (06:20 -> 6.33).
            bed_chart = next(c for c in charts if c["title"].startswith("入睡时刻"))
            wake_chart = next(c for c in charts if c["title"].startswith("醒来时刻"))
            self.assertEqual(bed_chart["columns"]["入睡"], [None, 23.33, None, 23.5])
            self.assertEqual(wake_chart["columns"]["醒来"], [None, 6.33, None, None])
            # Table rows distinguish 晚睡 / 午睡 strictly from native fields; unflagged short sleep is None, not guessed.
            by_day_and_hours = {(row[0], row[4]): row[3] for row in rows}
            self.assertEqual(by_day_and_hours[("2026-12-02", 7.0)], "晚睡")
            self.assertEqual(by_day_and_hours[("2026-12-02", 0.5)], "午睡")
            self.assertEqual(by_day_and_hours[("2026-12-03", 8.0)], "晚睡")
            self.assertIsNone(by_day_and_hours[("2026-12-03", 0.5)])
            self.assertIsNone(by_day_and_hours[("2026-12-04", 6.0)])
            with TestClient(create_app(directory)) as browser:
                dec2 = browser.get("/sleep-recovery", params={
                    "start": "2026-12-02", "end": "2026-12-03", "review_day": "2026-12-02",
                }).text
                self.assertIn("<strong>7.5</strong> 小时", dec2)
                self.assertIn("晚睡 7.0 小时 · 午睡 0.5 小时", dec2)
                self.assertIn("原始睡眠样本 4 条", dec2)
                self.assertIn("<td>晚睡</td>", dec2)
                self.assertIn("<td>午睡</td>", dec2)
                dec3 = browser.get("/sleep-recovery", params={
                    "start": "2026-12-02", "end": "2026-12-03", "review_day": "2026-12-03",
                }).text
                self.assertIn("<strong>8.5</strong> 小时", dec3)
                self.assertIn("晚睡 8.0 小时 · 未标类别 0.5 小时", dec3)

    def test_daily_goals_keep_independent_sources_and_missing_days(self):
        at = "2026-01-02T06:00:00+08:00"
        entries = [(at, {"Name": "stepcount", "Aggregation": "sum", "Source": source, "Sample": {"Value": steps}})
                   for source, steps in (("watch-a", 3000), ("watch-b", 9000))]
        charts, _, _, stats = daily_report(entries, dates(date(2026, 1, 2), date(2026, 1, 3)),
                                           "watch-a", 5000, "day")
        self.assertEqual(charts[0]["columns"]["watch-a"], [3000, None])
        self.assertEqual(stats, {"days": 1, "missing": 1, "latest": "2026-01-02", "average": 3000, "goal_days": 0})

    def test_workout_routes_and_preferences_web_paths(self):
        with TemporaryDirectory() as directory:
            store = Store(directory)
            store.initialize()
            at = datetime.now(TZ).isoformat()
            run = store.start("test", at)
            records = [{"workoutId": key, "activityName": sport, "workoutName": name, "totalDistance": distance,
                        "totalTimeSeconds": 1800, "tss": 45, "summary": {"ascent": distance/100,
                        "zones": {"heartRate": {"zone1": {"totalTime": 120}}}}}
                       for key, sport, name, distance in [
                           ("a", "Running", "Test-run", 5000), ("b", "Running", "Demo-run", 8000),
                           ("c", "Cycling", "Demo-bike", 10000)]]
            store.commit(run, "workouts", [(w["workoutId"], at, w) for w in records])
            store.commit(run, "routes", [("route-a", at, {
                "routeId": "route-a", "description": "Demo route", "visibility": "PRIVATE", "watchEnabled": True,
                "activityNames": ["Running"], "totalDistance": 5000,
                "startPoint": {"latitude": 30.5, "longitude": 120.5, "altitude": 14}
            })])
            self.assertEqual(intensity_charts(records[0])[0]["columns"]["心率"], [2, None, None, None, None])
            with TestClient(create_app(directory)) as browser:
                page = browser.get("/activities?start=&end=&sport=Running&q=run&km=6&minutes=&tss=&sort=distance")
                self.assertIn("共 1 条活动", page.text)
                self.assertIn("/workout?id=b", page.text)
                self.assertIn("平均配速（min/km）", browser.get("/workout?id=a").text)
                self.assertIn("心率区间（分钟）", browser.get("/workout?id=a").text)
                self.assertIn("运动对比", browser.get("/compare?sport=Running&first=a&second=b").text)
                self.assertIn("请选择两条不同的同类型活动", browser.get("/compare?sport=Running&first=a&second=c").text)
                primary = browser.get("/training?sport=Running&period=week").text
                self.assertIn("查看进阶分析", primary)
                self.assertNotIn("急慢性负荷比", primary)
                self.assertIn("急慢性负荷比", browser.get("/training?sport=Running&period=week&analysis=advanced").text)
                back = "/training?period=week&sport=Running#training-charts"
                activity = browser.get("/activities", params={"sport": "Running", "return_to": back}).text
                self.assertIn('href="/training?period=week&amp;sport=Running#training-charts"', activity)
                detail_back = "/activities?sport=Running&page=2#activity-0"
                detail = browser.get("/workout?" + urlencode({"id": "a", "return_to": detail_back})).text
                self.assertIn('href="/activities?sport=Running&amp;page=2#activity-0"', detail)
                self.assertNotIn("返回复盘图表", browser.get("/activities?return_to=//external.example/").text)
                self.assertIn('id="route-map-link"', browser.get("/routes?watch=on").text)
                settings = browser.get("/settings").text
                self.assertNotIn('name="route_basemap"', settings)
                self.assertNotIn('href="/export.csv"', settings)
                self.assertNotIn('action="/maintenance/retention"', browser.get("/maintenance").text)
                self.assertNotIn("Demo route", browser.get("/routes?watch=off").text)
                self.assertEqual(browser.post("/preferences", data={"hrv": "unobserved"}, follow_redirects=False).status_code, 422)
                result = browser.post("/preferences", data={"weekly_km": "",
                                      "step_goal": ""}, follow_redirects=False)
                self.assertEqual(result.status_code, 303)
                self.assertIn('id="route-map-link"', browser.get("/routes?watch=on&km=").text)
                browser.post("/settings", data={"minutes": 15})
                self.assertIn('id="route-map-link"', browser.get("/routes").text)

    def test_report_dates_and_advanced_data_follow_the_selected_range(self):
        with TemporaryDirectory() as directory, TestClient(create_app(directory)) as browser:
            store = Store(directory)
            run = store.start("fixture", "2024-02-29T00:00:00+08:00")
            sport = {"activityName": "Running", "totalDistance": 5000, "totalTimeSeconds": 1800}
            store.commit(run, "workouts", [("in", "2024-02-29T08:00:00+08:00", sport),
                                          ("out", "2024-03-01T00:00:00+08:00", sport)])
            page = browser.get("/training", params={"start": "2024-02-29", "end": "2024-02-29",
                                                   "sport": "Running", "chart_view": "table"})
            self.assertIn("2024-02-29", page.text)
            self.assertIn("start=2024-02-22&amp;end=2024-02-22", page.text)
            self.assertIn("sport=Running", page.text)
            self.assertIn("<dd>1</dd>", page.text)
            self.assertNotIn("急慢性负荷比", page.text)
            advanced = browser.get("/training?start=2024-02-29&end=2024-02-29&analysis=advanced&chart_view=table")
            self.assertIn("急慢性负荷比", advanced.text)
            invalid = browser.get("/training?start=2024-03-01&end=2024-02-29&sport=Running&chart_view=table")
            self.assertEqual(invalid.status_code, 422)
            self.assertIn('结束日期不能早于开始日期', invalid.text)
            self.assertIn('value="2024-03-01"', invalid.text)
            self.assertIn('name="chart_view" value="table"', invalid.text)
            self.assertIn('Running</option>', invalid.text)
            self.assertIn('value="wrong-date"', browser.get("/daily-activity?start=wrong-date&end=2024-02-29").text)
            self.assertEqual(browser.get("/sleep-recovery?start=2024-01-01&end=2024-07-01").status_code, 422)
            self.assertIn("当前按周", browser.get("/training?days=365").text)
            self.assertIn('value="day" selected', browser.get("/training?days=365&period=day").text)

    def test_health_preferences_load_only_when_requested_and_save_separately(self):
        with TemporaryDirectory() as directory, TestClient(create_app(directory)) as browser:
            from suunto.config import Config
            config = Config(Store(directory).path.parent)
            config.update({"weekly_km": 15, "wellness_fields": {"hrv": "observed"}, "sleep_stage_unit": "ms"})
            with patch.object(Store, "observed_entry_fields", return_value=[]) as observed:
                self.assertNotIn('name="hrv"', browser.get("/settings").text)
                browser.post("/preferences", data={"section": "goal", "weekly_km": "20"}, follow_redirects=False)
                observed.assert_not_called()
                self.assertNotIn('name="hrv"', browser.get("/settings?edit_preferences=true").text)
                observed.assert_not_called()
                self.assertEqual(config.read()["wellness_fields"], {"hrv": "observed"})
                self.assertEqual(config.read()["sleep_stage_unit"], "ms")
                browser.post("/preferences", data={"section": "fields", "sleep_stage_unit": "seconds"},
                             follow_redirects=False)
                self.assertEqual(config.read()["weekly_km"], 20)
                self.assertEqual(config.read()["wellness_fields"], {})

    def test_compare_retains_selected_activity_across_candidate_pages(self):
        with TemporaryDirectory() as directory:
            store = Store(directory)
            store.initialize()
            at = datetime(2026, 1, 1, tzinfo=TZ)
            run = store.start("test", at.isoformat())
            store.commit(run, "workouts", [
                (f"workout-{i}", (at + timedelta(hours=i)).isoformat(),
                 {"workoutId": f"workout-{i}", "activityName": "Running", "workoutName": f"Run {i}",
                  "totalDistance": 12000 if i == 0 else 3000})
                for i in range(55)])
            with TestClient(create_app(directory)) as browser:
                first = browser.get("/compare", params={"sport": "Running", "first": "workout-54"}).text
                self.assertIn("第 1 / 2 页", first)
                self.assertNotIn('value="workout-0"', first)
                second = browser.get("/compare", params={"sport": "Running", "first": "workout-54",
                                                        "second": "workout-0", "page": 2}).text
                self.assertIn('value="workout-54" selected', second)
                self.assertIn('value="workout-0" selected', second)
                self.assertIn("最远距离 12.0 km", second)
                self.assertIn("运动对比结果", second)
                search = browser.get("/compare", params={"sport": "Running", "first": "workout-54",
                                                         "q": "Run 0", "day": "2026-01-01"}).text
                self.assertIn('value="workout-54" selected', search)
                self.assertIn('value="workout-0"', search)
                self.assertNotIn('value="workout-1"', search)

    def test_missing_days_link_to_the_overlapping_failure(self):
        with TemporaryDirectory() as directory:
            store = Store(directory)
            store.initialize()
            start = midnight(date(2025, 6, 12))
            end = start + timedelta(days=1)
            run = store.start("test", start.isoformat())
            store.commit(run, "workouts", [], interval=((start - timedelta(days=1)).isoformat(), start.isoformat()))
            store.window_failure("workouts", start.isoformat(), end.isoformat(), "fixture remote error", end)
            with TestClient(create_app(directory)) as browser:
                empty = browser.get("/activities?start=2025-06-11&end=2025-06-11").text
                self.assertIn("已查询，所选日期暂无记录", empty)
                affected = browser.get("/activities?start=2025-06-12&end=2025-06-12").text
                self.assertIn("所选日期有同步失败的时段", affected)
                self.assertIn("#sync-window-target", affected)
                query = urlencode({"source": "workouts", "window_start": start.isoformat(), "window_end": end.isoformat()})
                self.assertIn('id="sync-window-target" tabindex="-1"', browser.get("/settings?" + query).text)
                future = browser.get("/activities?start=2099-01-01&end=2099-01-01").text
                self.assertIn("所选日期尚未到来", future)

    def test_activity_comparison_prefers_a_recent_run_at_similar_distance(self):
        with TemporaryDirectory() as directory:
            store = Store(directory)
            store.initialize()
            at = midnight(date(2025, 6, 12))
            run = store.start("test", at.isoformat())
            store.commit(run, "workouts", [
                (name, (at + timedelta(hours=hour)).isoformat(),
                 {"workoutName": name, "activityName": sport, "totalDistance": distance, "totalTimeSeconds": duration})
                for name, hour, sport, distance, duration in [
                    ("prior", 1, "Running", 5000, 1800), ("short", 2, "Running", 2500, 900),
                    ("cycle", 3, "Cycling", 5000, 900), ("current", 4, "Running", 5000, 1740)]
            ])
            with TestClient(create_app(directory)) as browser:
                detail = browser.get("/workout?id=current").text
                self.assertIn("与近期同类活动对比", detail)
                self.assertIn("first=prior&amp;second=current", detail)
                comparison = browser.get("/compare?sport=Running&first=prior&second=current").text
                self.assertIn("活动 B 每公里快 12 秒", comparison)
                compared = browser.get("/compare", params={"sport": "Running", "first": "prior", "second": "current",
                    "q": "current", "day": "2025-06-12", "return_to": "/workout?id=current"}).text
                self.assertIn("first=current&amp;second=prior&amp;return_to=%2Fworkout%3Fid%3Dcurrent"
                              "&amp;q=current&amp;day=2025-06-12&amp;page=1#comparison-result", compared)
                swapped = browser.get("/compare?sport=Running&first=current&second=prior").text
                self.assertIn("活动 B 每公里慢 12 秒", swapped)
                self.assertIn("缺少可对比数据", swapped)

    def test_routes_page_filters_before_paginating(self):
        with TemporaryDirectory() as directory:
            store = Store(directory)
            store.initialize()
            at = "2026-01-02T00:00:00+08:00"
            run = store.start("test", at)
            store.commit(run, "routes", [
                (f"route-{i:02}", at, {"routeId": f"route-{i:02}", "description": f"骑行 {i:02}",
                                      "modified": at, "startPoint": {"latitude": 30, "longitude": 120}})
                for i in range(26)])
            with TestClient(create_app(directory)) as browser:
                page = browser.get("/routes", params={"q": "骑行", "updated_to": "2026-01-02", "page": 2}).text
                self.assertIn("共 26 条路线", page)
                self.assertIn("第 2 / 2 页", page)
                self.assertIn("骑行 00", page)
                self.assertNotIn("骑行 25", page)
                self.assertIn("最近更新", page)
                self.assertIn("updated_to=2026-01-02", page)
                self.assertIn("30, 120", page)
                self.assertNotIn("骑行 00", browser.get("/routes?updated_to=2026-01-01").text)

    def test_route_detail_uses_live_tool_and_retains_points_on_list_refresh(self):
        with TemporaryDirectory() as directory:
            store = Store(directory)
            store.initialize()
            stamp = datetime(2026, 1, 1, tzinfo=TZ)
            run = store.start("test", stamp.isoformat())
            stored = {"routeId": "route-a", "description": "A"}
            store.commit(run, "routes", [("route-a", None, stored)])
            mcp = Mock()
            mcp.tools.return_value = [{"name": "get_route_summary"}, {"name": "list_user_routes"}]
            point = {"latitude": 30.5, "longitude": 120.5}
            mcp.sample.side_effect = lambda name, *_: {"structuredContent":
                {**stored, "startPoint": point} if name == "get_route_summary" else [stored]}
            sync = Synchronizer(mcp, store)
            self.assertEqual(sync.run("route_details", detail_key="route-a")["status"], "ok")
            sync.routes(run, "list_user_routes", stamp + timedelta(days=1), {"list_user_routes"})
            self.assertEqual(store.record("routes", "route-a")["startPoint"], point)

    def test_pmc_hr_zones_and_aerobic_efficiency_analytics(self):
        first, last = date(2026, 2, 1), date(2026, 2, 3)
        rows = [
            ("2026-02-01T07:00:00+08:00", {
                "activityName": "Running", "totalDistance": 10000, "totalTimeSeconds": 3600,
                "hrAvgValue": 150, "tss": 60,
                "summary": {"zones": {"heartRate": {
                    "zone1": {"totalTime": 600}, "zone2": {"totalTime": 2280},
                    "zone3": {"totalTime": 360}, "zone4": {"totalTime": 360}, "zone5": {"totalTime": 0},
                }}},
            }),
            ("2026-02-02T07:00:00+08:00", {
                "activityName": "Cycling", "totalDistance": 30000, "totalTimeSeconds": 3600,
                "hrAvgValue": 140, "tss": 80,
            }),
            ("2026-02-03T07:00:00+08:00", {
                "activityName": "Running", "totalDistance": 10800, "totalTimeSeconds": 3600,
                "hrAvgValue": 150, "tss": 70,
                "summary": {"zones": {"heartRate": {
                    "zone1": {"totalTime": 600}, "zone2": {"totalTime": 2280},
                    "zone3": {"totalTime": 360}, "zone4": {"totalTime": 360}, "zone5": {"totalTime": 0},
                }}},
            }),
        ]
        pmc_chart, pmc_sum = pmc_series(rows, first, last)
        self.assertIsNotNone(pmc_sum)
        self.assertEqual(len(pmc_chart["columns"]["CTL 体能"]), 3)
        self.assertGreater(pmc_sum["atl"], pmc_sum["ctl"])
        self.assertLess(pmc_sum["tsb"], 0)

        zone_chart, zone_sum = hr_zone_distribution(rows, False, first, last)
        self.assertEqual(zone_sum["workouts"], 2)
        self.assertEqual((zone_sum["low_pct"], zone_sum["mid_pct"], zone_sum["high_pct"]), (80.0, 10.0, 10.0))
        self.assertEqual(zone_chart["columns"]["Z1–Z2 低强度"], [48.0, None, 48.0])

        # Without explicit sport filter, EF auto-selects the dominant sport (Running) and never mixes Cycling.
        ef_chart, ef_sum = aerobic_efficiency_series(rows, False, first, last, sport="")
        self.assertEqual(ef_sum["sport"], "Running")
        self.assertEqual(ef_sum["count"], 2)
        self.assertEqual(ef_chart["columns"]["EF"], [1.11, None, 1.2])
        self.assertEqual(ef_sum["delta"], 0.09)

        with TemporaryDirectory() as directory:
            store = Store(directory)
            store.initialize()
            run = store.start("fixture", "2026-02-04T08:00:00+08:00")
            store.commit(run, "workouts", [(f"w{i}", at, data) for i, (at, data) in enumerate(rows)])
            with TestClient(create_app(directory)) as browser:
                html = browser.get("/training", params={
                    "start": "2026-02-01", "end": "2026-02-03", "analysis": "advanced", "chart_view": "table",
                }).text
                self.assertIn("体能 / 疲劳 / 状态（PMC）", html)
                self.assertIn("心率区间分布（分钟）", html)
                self.assertIn("有氧效率趋势 · Running（EF）", html)
                self.assertIn("低 80.0% · 中 10.0% · 高 10.0%", html)

    def test_p1_baselines_sport_breakdown_block_comparison_and_milestones(self):
        # 1. 14-day HRV / RHR rolling baseline
        target = date(2026, 2, 15)
        recovery_rows = [
            (f"2026-02-{d:02d}T07:00:00+08:00", {"entryData": {"HRVMs": 60, "RestingHRBpm": 50, "Balance": 0.72}})
            for d in range(5, 15)
        ] + [
            ("2026-02-15T07:00:00+08:00", {"entryData": {"HRVMs": 68, "RestingHRBpm": 47, "Balance": 0.85}}),
        ]
        baselines = recovery_baselines(recovery_rows, target, {})
        self.assertEqual(baselines["hrv"]["baseline"], 60.0)
        self.assertEqual(baselines["hrv"]["delta"], 8.0)
        self.assertEqual(baselines["hrv"]["tone"], "good")
        self.assertEqual(baselines["resting_hr"]["baseline"], 50)
        self.assertEqual(baselines["resting_hr"]["delta"], -3)
        self.assertEqual(baselines["resting_hr"]["tone"], "good")

        # 2. Multi-sport breakdown, 4-week block comparison, and all-time milestones
        prev_block = ("2026-01-10T07:00:00+08:00", {
            "activityName": "Running", "workoutName": "冬训长跑", "totalDistance": 15000,
            "totalTimeSeconds": 5400, "summary": {"ascent": 240}, "tss": 95,
        })
        curr_run = ("2026-02-10T07:00:00+08:00", {
            "activityName": "Running", "workoutName": "半马测试", "totalDistance": 21100,
            "totalTimeSeconds": 6300, "summary": {"ascent": 320}, "tss": 135,
        })
        curr_ride = ("2026-02-12T07:00:00+08:00", {
            "activityName": "Cycling", "workoutName": "爬坡骑行", "totalDistance": 60000,
            "totalTimeSeconds": 7200, "summary": {"ascent": 980}, "tss": 140,
        })
        breakdown = sport_breakdown([curr_run, curr_ride], True)
        self.assertEqual([item["name"] for item in breakdown], ["Cycling", "Running"])
        self.assertEqual(breakdown[0]["km"], 60.0)
        self.assertEqual(breakdown[1]["km"], 21.1)

        coverage = [{"start_at": "2025-12-01T00:00:00+08:00", "end_at": "2026-02-16T00:00:00+08:00"}]
        blocks = period_block_comparison([prev_block, curr_run, curr_ride], target, coverage, block_days=28)
        self.assertIsNotNone(blocks)
        by_key = {item["key"]: item for item in blocks["metrics"]}
        self.assertEqual(by_key["n"]["current"], 2)
        self.assertEqual(by_key["n"]["previous"], 1)
        self.assertEqual(by_key["n"]["pct"], 100)
        self.assertEqual(by_key["km"]["current"], 81.1)
        self.assertEqual(by_key["km"]["previous"], 15.0)

        milestones = training_milestones([
            (prev_block[0], prev_block[1], "k1"),
            (curr_run[0], curr_run[1], "k2"),
            (curr_ride[0], curr_ride[1], "k3"),
        ])
        by_label = {item["label"]: item for item in milestones}
        self.assertEqual(by_label["单次最长距离"]["value"], 60.0)
        self.assertIn("/workout?id=k3", by_label["单次最长距离"]["link"])
        self.assertEqual(by_label["单次最大爬升"]["value"], 980)
        self.assertEqual(by_label["单周最高时长"]["value"], 225.0)

        # 3. End-to-end rendering on / and /training
        with TemporaryDirectory() as directory:
            store = Store(directory)
            store.initialize()
            run = store.start("fixture", "2026-02-15T10:00:00+08:00")
            store.commit(run, "recovery", [(f"r{i}", at, data) for i, (at, data) in enumerate(recovery_rows)])
            store.commit(run, "workouts", [
                ("k1", prev_block[0], prev_block[1]),
                ("k2", curr_run[0], curr_run[1]),
                ("k3", curr_ride[0], curr_ride[1]),
            ])
            with TestClient(create_app(directory)) as browser:
                home = browser.get("/", params={"day": "2026-02-15"}).text
                self.assertIn("14 天基线", home)
                self.assertIn("HRV 60 ms（高于基线）", home)
                self.assertIn("静息心率 50 bpm（低于基线）", home)

                training_html = browser.get("/training", params={
                    "start": "2026-02-01", "end": "2026-02-15", "chart_view": "table",
                }).text
                self.assertIn("周期对比（近 4 周 vs 前 4 周）", training_html)
                self.assertIn("历史个人里程碑", training_html)
                self.assertIn("爬坡骑行", training_html)

    def test_home_inline_sparklines_and_week_bar_chart(self):
        empty = sparkline_points([None, 0, None, 0])
        self.assertFalse(empty["has_data"])
        filled = sparkline_points([7.2, 6.8, None, 7.8, 7.5, 8.1, 7.3], selected_idx=6)
        self.assertTrue(filled["has_data"])
        self.assertTrue(filled["line"].startswith("M "))
        self.assertEqual(sum(1 for d in filled["dots"] if d["selected"]), 1)

        monday = date(2026, 2, 9)
        today = date(2026, 2, 12)
        rows = [
            ("2026-02-09T07:00:00+08:00", {"activityName": "Running", "totalDistance": 8400, "totalTimeSeconds": 2700}),
            ("2026-02-11T07:00:00+08:00", {"activityName": "Running", "totalDistance": 12400, "totalTimeSeconds": 3900}),
        ]
        chart = week_bar_chart(rows, monday, today, selected_day=today)
        self.assertEqual(chart["unit"], "km")
        self.assertTrue(chart["has_data"])
        self.assertEqual(len(chart["bars"]), 7)
        self.assertEqual(chart["bars"][0]["value"], 8.4)
        self.assertEqual(chart["bars"][2]["value"], 12.4)
        self.assertTrue(chart["bars"][3]["is_today"])
        self.assertTrue(chart["trend_path"].startswith("M "))

        # Indoor strength week without distance falls back to minutes
        indoor = [("2026-02-10T18:00:00+08:00", {"activityName": "Strength", "totalTimeSeconds": 3600})]
        indoor_chart = week_bar_chart(indoor, monday, today)
        self.assertEqual(indoor_chart["unit"], "分钟")
        self.assertEqual(indoor_chart["bars"][1]["value"], 60)

    def test_local_workout_notes_tags_gear_filter_and_mileage(self):
        with TemporaryDirectory() as directory:
            store = Store(directory)
            store.initialize()
            run = store.start("fixture", "2026-02-15T10:00:00+08:00")
            store.commit(run, "workouts", [
                ("w1", "2026-02-10T07:00:00+08:00", {
                    "activityName": "Running", "workoutName": "晨跑长距离",
                    "totalDistance": 18500, "totalTimeSeconds": 6000,
                }),
                ("w2", "2026-02-12T07:00:00+08:00", {
                    "activityName": "Running", "workoutName": "节奏训练",
                    "totalDistance": 10000, "totalTimeSeconds": 3000,
                }),
            ])
            with TestClient(create_app(directory)) as browser:
                resp = browser.post(
                    "/workout/notes",
                    data={
                        "key": "w1",
                        "tags": "LSD， 比赛准备, lsd",
                        "gear": "Vaporfly 3",
                        "rpe": "7",
                        "note": "前半程压心率，后半程稳住配速",
                    },
                    headers={"origin": "http://testserver"},
                    follow_redirects=False,
                )
                self.assertEqual(resp.status_code, 303)
                detail = browser.get("/workout", params={"id": "w1", "saved": "1"}).text
                self.assertIn("已保存到本地训练日志", detail)
                self.assertIn("LSD, 比赛准备", detail)
                self.assertIn("Vaporfly 3", detail)
                self.assertIn("前半程压心率", detail)

                # Tag filter, gear filter, search by note, and gear mileage on /activities
                by_tag = browser.get("/activities", params={"range": "all", "tag": "LSD"}).text
                self.assertIn("共 1 条活动", by_tag)
                self.assertIn("Vaporfly 3", by_tag)
                self.assertIn("18.5 km", by_tag)
                self.assertIn("RPE 7", by_tag)

                by_note = browser.get("/activities", params={"range": "all", "q": "压心率"}).text
                self.assertIn("共 1 条活动", by_note)

                # Clearing all fields deletes the note cleanly
                clear = browser.post(
                    "/workout/notes",
                    data={"key": "w1", "tags": "", "gear": "", "rpe": "", "note": ""},
                    headers={"origin": "http://testserver"},
                    follow_redirects=False,
                )
                self.assertEqual(clear.status_code, 303)
                self.assertIsNone(store.workout_note("w1"))

            # Simulate upgrading an existing v2 database that lacks workout_notes
            with store.connect() as db:
                db.execute("DROP TABLE workout_notes")
            store.initialize()
            with TestClient(create_app(directory)) as browser:
                self.assertEqual(browser.get("/activities").status_code, 200)
                self.assertEqual(browser.get("/workout", params={"id": "w1"}).status_code, 200)

    def test_home_smart_default_day_and_today_sync_grace(self):
        with TemporaryDirectory() as directory:
            store = Store(directory)
            store.initialize()
            now = datetime.now(TZ).replace(microsecond=0)
            today = now.date()
            yesterday = today - timedelta(days=1)
            run = store.start("fixture", now.isoformat())
            store.commit(run, "sleep", [(
                "s-yest",
                (midnight(yesterday) + timedelta(hours=7)).isoformat(),
                {"entryData": {"Duration": 26400}},
            )])
            recent_end = (now - timedelta(minutes=2)).isoformat()
            store.commit(run, "workouts", [], interval=(midnight(today).isoformat(), recent_end))
            with TestClient(create_app(directory)) as browser:
                # 1. Today has no data, yesterday has sleep -> auto-fallback to yesterday
                home = browser.get("/").text
                self.assertIn(f"复盘日期 <time datetime=\"{yesterday}\">{yesterday}</time>", home)
                self.assertIn("今日暂无同步记录，已自动展示昨日", home)

                # 2. Explicitly viewing today within the sync grace window does not warn unsynced
                explicit_today = browser.get("/", params={"day": today.isoformat()}).text
                self.assertIn(f"复盘日期 <time datetime=\"{today}\">{today}</time>", explicit_today)
                self.assertIn("截至目前暂无活动", explicit_today)
                self.assertNotIn("当天同步待确认", explicit_today)

            # 3. Once today receives sleep/recovery/workout data, / defaults back to today
            run2 = store.start("fixture", now.isoformat())
            store.commit(run2, "recovery", [(
                "r-today",
                (midnight(today) + timedelta(hours=7)).isoformat(),
                {"entryData": {"Balance": 0.8}},
            )])
            with TestClient(create_app(directory)) as browser:
                home_today = browser.get("/").text
                self.assertIn(f"复盘日期 <time datetime=\"{today}\">{today}</time>", home_today)
                self.assertNotIn("已自动展示昨日", home_today)

    def test_review_improvements_field_diagnostics_goal_modes_export_notes_peer_and_backup(self):
        # 1. Field diagnostics exposes keys/status without private values
        diag = inspect_entry_fields("recovery", {"entryData": {"Balance": 0.8, "HRV": 65, "RestingHRBpm": 48, "CustomX": 999}}, {})
        by_key = {row["key"]: row["status"] for row in diag}
        self.assertIn("内置核心字段", by_key["Balance"])
        self.assertIn("缺少明确单位字段", by_key["HRV"])
        self.assertIn("静息心率", by_key["RestingHRBpm"])
        self.assertIn("未映射", by_key["CustomX"])

        # 2. Multi-metric & sport-scoped weekly goal progress
        w_rows = [
            ("2026-02-10T07:00:00+08:00", {"activityName": "Running", "totalDistance": 10000, "totalTimeSeconds": 3600, "summary": {"ascent": 200}}),
            ("2026-02-11T07:00:00+08:00", {"activityName": "Cycling", "totalDistance": 50000, "totalTimeSeconds": 5400, "summary": {"ascent": 600}}),
        ]
        week_sum = {"covered": True, "km": 60.0, "minutes": 150.0, "climb": 800}
        run_goal = weekly_goal_progress(w_rows, week_sum, {"weekly_goal_metric": "km", "weekly_goal_value": 20, "weekly_goal_sport": "Running"})
        self.assertEqual((run_goal["current"], run_goal["pct"]), (10.0, 50))
        climb_goal = weekly_goal_progress(w_rows, week_sum, {"weekly_goal_metric": "climb", "weekly_goal_value": 1000})
        self.assertEqual((climb_goal["current"], climb_goal["pct"]), (800, 80))

        # 3. Workout peer baseline comparison
        peers = [
            ("2026-01-20T07:00:00+08:00", {"activityName": "Running", "totalDistance": 10000, "totalTimeSeconds": 3300, "hrAvgValue": 155}),
            ("2026-01-28T07:00:00+08:00", {"activityName": "Running", "totalDistance": 10000, "totalTimeSeconds": 3300, "hrAvgValue": 155}),
        ]
        current = {"activityName": "Running", "totalDistance": 10000, "totalTimeSeconds": 3000, "hrAvgValue": 150}
        peer = workout_peer_baseline(current, peers)
        self.assertIsNotNone(peer)
        self.assertIn("配速比均值快", peer["summary"])
        self.assertIn("均心率 -5 bpm", peer["summary"])

        # 4. End-to-end: settings diagnostics + backup reminder + export CSV with local notes & share privacy
        with TemporaryDirectory() as directory:
            store = Store(directory)
            store.initialize()
            run = store.start("fixture", "2026-02-15T10:00:00+08:00")
            store.commit(run, "workouts", [
                ("w1", "2026-01-20T07:00:00+08:00", peers[0][1]),
                ("w2", "2026-01-28T07:00:00+08:00", peers[1][1]),
                ("w3", "2026-02-10T07:00:00+08:00", current),
            ])
            store.commit(run, "recovery", [("r1", "2026-02-10T07:00:00+08:00", {"entryData": {"Balance": 0.8, "RestingHRBpm": 48}})])
            store.save_workout_note("w3", tags="节奏跑", gear="Vaporfly 3", rpe=7, note="体感顺畅")
            self.assertIsNotNone(backup_reminder(directory, True))

            with TestClient(create_app(directory)) as browser:
                settings_html = browser.get("/settings", params={"diagnostics": "true"}).text
                self.assertIn("24/7 原始字段体检", settings_html)
                self.assertIn("RestingHRBpm", settings_html)
                self.assertIn("尚未完成过备份验证", settings_html)

                detail_html = browser.get("/workout", params={"id": "w3"}).text
                self.assertIn("较近 90 天同类均值", detail_html)

                # Columns CSV includes local notes and supports tag filter; Share CSV omits private notes
                cols_csv = browser.get("/export.csv", params={"source": "workouts", "purpose": "columns", "tag": "节奏跑"}).text
                self.assertIn("Vaporfly 3", cols_csv)
                self.assertIn("体感顺畅", cols_csv)
                share_csv = browser.get("/export.csv", params={"source": "workouts", "purpose": "share", "tag": "节奏跑"}).text
                self.assertNotIn("Vaporfly 3", share_csv)
                self.assertNotIn("体感顺畅", share_csv)

                # Security headers: CSP restricts script-src; POST /workout/notes redirect sets Cache-Control: no-store
                self.assertIn("script-src 'self'", browser.get("/").headers.get("content-security-policy", ""))
                note_redirect = browser.post(
                    "/workout/notes",
                    data={"key": "w3", "tags": "节奏跑", "gear": "Vaporfly 3", "rpe": "7", "note": "体感顺畅"},
                    headers={"origin": "http://testserver"},
                    follow_redirects=False,
                )
                self.assertEqual(note_redirect.headers.get("cache-control"), "no-store")

        # Adaptive sleep sparkline (zero_base=False) preserves clear vertical variation for 6.5h-8.0h sleep
        sleep_sp = sparkline_points([6.5, 7.2, 8.0], width=120, height=40, pad=4, zero_base=False)
        ys = [dot["y"] for dot in sleep_sp["dots"]]
        self.assertGreater(max(ys) - min(ys), 15)
