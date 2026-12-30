"""Sleep, recovery, and daily-activity report builders extracted from reports.py."""

from collections import defaultdict
from datetime import datetime, time, timedelta
from statistics import mean, median

from .sync import TZ, timestamp
from .views import chart, covers, numeric, workout_value
from .wellness_fields import STAGE_MINUTE_DIVISORS, reading, sleep_category


WELLNESS_FIELDS = {
    "bedtime": ("sleep", "入睡时间（ISO 日期时间）", "text"),
    "wake": ("sleep", "醒来时间（ISO 日期时间）", "text"),
    "sleep_kind": ("sleep", "睡眠类别", "scalar"),
    "deep": ("sleep", "深睡时长", "number"),
    "light": ("sleep", "浅睡时长", "number"),
    "rem": ("sleep", "REM 时长", "number"),
    "quality": ("sleep", "睡眠质量（原值）", "number"),
    "hrv": ("recovery", "HRV（毫秒）", "number"),
    "resting_hr": ("recovery", "静息心率（bpm）", "number"),
}


def _midnight(day):
    return datetime.combine(day, time.min, TZ)


def mapping_fields(fields, kind):
    valid = {"number": {"integer", "real"}, "text": {"text"}, "scalar": {"integer", "real", "text"}}
    return sorted({field["name"] for field in fields if field["type"] in valid[kind]})


def parsed_stamp(value):
    if value is not None:
        try:
            return timestamp(value)
        except (TypeError, ValueError, OverflowError):
            return None
    return None


def _session_bounds(at, data, fields):
    duration = numeric(data.get("Duration"))
    start = parsed_stamp(reading(data, "bedtime", fields)[0])
    end = parsed_stamp(reading(data, "wake", fields)[0])
    if start and end and datetime.fromisoformat(start) >= datetime.fromisoformat(end):
        start = end = None
    if end:
        wake_day = end[:10]
    elif duration is not None and 0 < duration <= 86400:
        anchor = start or at
        wake_day = (datetime.fromisoformat(anchor) + timedelta(seconds=duration)).date().isoformat()
    else:
        wake_day = (start or at)[:10]
    return duration, start, end, wake_day


def resolved_sleep_day(at, row, fields):
    return _session_bounds(at, row["entryData"], fields)[3]


def sleep_sessions(entries, fields):
    sessions = {}
    for at, row in entries:
        data = row["entryData"]
        duration, start, end, wake_day = _session_bounds(at, data, fields)
        kind, kind_label = sleep_category(data, fields)
        sleep_id = data.get("SleepId")
        valid_id = isinstance(sleep_id, (int, str)) and not isinstance(sleep_id, bool)
        if start and end:
            key = ("window", start, end)
        elif start:
            key = ("start", start)
        else:
            key = ("id", wake_day, kind, sleep_id if valid_id else at)
        item = {
            "day": wake_day, "stamp": at, "start": start, "end": end,
            "duration": duration, "kind": kind, "kind_label": kind_label, "data": data,
        }
        existing = sessions.get(key)
        if existing is None or (start and end and at >= existing["stamp"]) or (
            not (start and end) and (duration or 0, at) >= (existing["duration"] or 0, existing["stamp"])
        ):
            sessions[key] = item
    return sorted(sessions.values(), key=lambda item: (item["day"], item["start"] or item["stamp"], item["stamp"]))


def sleep_day_breakdown(sessions, day_key, digits=2):
    day_items = [item for item in sessions
                 if item["day"] == day_key and item["duration"] is not None and item["duration"] >= 0]
    if not any(item["kind"] in ("night", "nap") for item in day_items):
        return None
    parts = []
    for kind, label in (("night", "晚睡"), ("nap", "午睡"), (None, "未标类别")):
        matched = [item["duration"] for item in day_items if item["kind"] == kind]
        if matched:
            hours = round(sum(matched) / 3600, digits)
            suffix = f"（{len(matched)} 次）" if len(matched) > 1 else ""
            parts.append(f"{label} {hours} 小时{suffix}")
    return " · ".join(parts) if parts else None


def sleep_range_breakdown(sessions):
    valid = [item for item in sessions if item["duration"] is not None and item["duration"] >= 0]
    if not any(item["kind"] in ("night", "nap") for item in valid):
        return None
    parts = []
    for kind, label in (("night", "晚睡"), ("nap", "午睡"), (None, "未标类别")):
        matched = [item["duration"] for item in valid if item["kind"] == kind]
        if matched:
            parts.append(f"{label} {len(matched)} 段（共 {round(sum(matched) / 3600, 2)} 小时）")
    return " · ".join(parts) if parts else None


def values_by_day(entries, key, fields):
    output = defaultdict(list)
    for at, row in entries:
        value = numeric(reading(row["entryData"], key, fields)[0])
        if value is not None:
            output[at[:10]].append(value)
    return output


def recovery_baselines(recovery, target_day, fields, *, window_days=14, min_samples=3):
    """Compare target_day HRV and resting HR against the preceding rolling median baseline."""
    start = (target_day - timedelta(days=window_days)).isoformat()
    end = target_day.isoformat()
    result = {"hrv": None, "resting_hr": None}
    for key, digits, good_dir, threshold in (
        ("hrv", 1, 1, 3.0),
        ("resting_hr", 0, -1, 2.0),
    ):
        by_day = values_by_day(recovery, key, fields)
        today_vals = by_day.get(end)
        if not today_vals:
            continue
        baseline_days = [median(vals) for day_key, vals in by_day.items() if start <= day_key < end and vals]
        if len(baseline_days) < min_samples:
            continue
        today_val = median(today_vals)
        base_val = median(baseline_days)
        if digits == 0:
            base_out = round(base_val)
            delta_out = round(today_val) - base_out
        else:
            base_out = round(base_val, digits)
            delta_out = round(today_val - base_val, digits)
        band = max(threshold, abs(base_val) * 0.08) if key == "hrv" else threshold
        if delta_out >= band:
            label, tone = ("高于基线", "good") if good_dir > 0 else ("高于基线", "warn")
        elif delta_out <= -band:
            label, tone = ("低于基线", "warn") if good_dir > 0 else ("低于基线", "good")
        else:
            label, tone = "接近基线", "neutral"
        result[key] = {
            "baseline": base_out,
            "delta": delta_out,
            "samples": len(baseline_days),
            "window": window_days,
            "label": label,
            "tone": tone,
        }
    return result


def line(title, labels, groups, aggregate=mean):
    return chart(title, labels, {label: [round(aggregate(source[day]), 2) if source.get(day) else None
                                         for day in labels] for label, source in groups.items()})


def wellness(sleep, recovery, training, days, fields, stage_unit, *, training_coverage=()):
    labels = [day.isoformat() for day in days]
    sessions = [item for item in sleep_sessions(sleep, fields) if item["day"] in labels]
    totals, stage_values = defaultdict(list), {}
    for item in sessions:
        if item["duration"] is not None and item["duration"] >= 0:
            totals[item["day"]].append(item["duration"] / 3600)
    for key, label in (("deep", "深睡"), ("light", "浅睡"), ("rem", "REM")):
        sums = defaultdict(list)
        for item in sessions:
            raw, unit = reading(item["data"], key, fields, stage_unit)
            value = numeric(raw)
            if value is not None and value >= 0:
                sums[item["day"]].append(value / STAGE_MINUTE_DIVISORS[unit])
        if sums:
            stage_values[label] = sums
    sleep_week = {}
    for index, day in enumerate(labels):
        previous = [sum(totals[d]) for d in labels[max(0, index-6):index+1] if d in totals]
        if previous:
            sleep_week[day] = [mean(previous)]
    charts = [line("睡眠时长与 7 日均值（小时）", labels, {"时长": totals, "7 日均值": sleep_week}, sum)]
    if stage_values:
        stages = line("睡眠阶段（分钟）", labels, stage_values, sum)
        charts.append({**stages, "kind": "bar", "stacked": True})
    quality = defaultdict(list)
    for item in sessions:
        value = numeric(reading(item["data"], "quality", fields)[0])
        if value is not None:
            quality[item["day"]].append(value)
    if quality:
        charts.append(line("睡眠质量（原值）", labels, {"质量": quality}))
    bedtime, wake = defaultdict(list), defaultdict(list)
    for item in sessions:
        if item["kind"] == "nap":
            continue
        if item["start"]:
            start = datetime.fromisoformat(item["start"])
            hour = start.hour + start.minute / 60
            bedtime[item["day"]].append(hour + 24 if hour < 12 else hour)
        if item["end"]:
            end = datetime.fromisoformat(item["end"])
            wake[item["day"]].append(end.hour + end.minute / 60)
    if bedtime:
        charts.append(line("入睡时刻（凌晨记作次日小时）", labels, {"入睡": bedtime}, median))
    if wake:
        charts.append(line("醒来时刻（小时）", labels, {"醒来": wake}, median))
    for item in charts:
        item["group"] = "sleep"
    balance, morning = defaultdict(list), defaultdict(list)
    same_day = defaultdict(dict)
    stress = {label: defaultdict(list) for label in ("休息或恢复", "活动", "静止", "压力")}
    by_day = defaultdict(list)
    for at, row in recovery:
        data = row["entryData"]
        value = numeric(data.get("Balance"))
        if value is not None and 0 <= value <= 1:
            balance[at[:10]].append(value * 100)
            same_day[at[:10]][at[11:19]] = round(value * 100, 2)
            if "05:00" <= at[11:16] < "10:00" and not morning[at[:10]]:
                morning[at[:10]].append(value * 100)
        state = numeric(data.get("StressState"))
        if state in (1, 2, 3, 4):
            by_day[at[:10]].append(int(state))
    for day, states in by_day.items():
        for i, group in enumerate(stress.values(), 1):
            group[day] = [states.count(i) / len(states) * 100]
    charts.append(line("身体资源（%）", labels, {"日均": balance, "晨间首读": morning}))
    charts.append({**line("压力状态（有效样本占比 %）", labels, stress), "kind": "bar", "stacked": True})
    charts[-2].update(group="recovery", hint="晨间首读取北京时间 05:00–10:00 的首条有效读数，日均使用当天所有有效读数。")
    charts[-1].update(group="recovery", hint="按有效样本计算各状态占比。")
    latest_metrics = []
    for key, title in (("hrv", "HRV（ms）"), ("resting_hr", "静息心率（bpm）")):
        values = values_by_day(recovery, key, fields)
        baseline = {}
        for i, day in enumerate(labels):
            prior = [median(values[d]) for d in labels[max(0, i-14):i] if d in values]
            if len(prior) >= 3:
                baseline[day] = [median(prior)]
        if values:
            charts.append(line(title, labels, {"日中位数": values, "14 日个人基线": baseline}, median))
            charts[-1].update(group="metrics", hint="按日取中位数。14 日个人基线至少需要此前 3 天有效读数。")
            for at, row in reversed(recovery):
                value = numeric(reading(row["entryData"], key, fields)[0])
                if at[:10] in labels and value is not None:
                    in_range = [values[day] for day in labels if day in values]
                    latest_metrics.append((title, value, at, len(in_range), sum(map(len, in_range))))
                    break
    tss = defaultdict(list)
    for at, row in training:
        tss[at[:10]].append(workout_value(row, "tss"))
    known_tss = {d: values for d, values in tss.items() if all(v is not None for v in values)}
    for day in days:
        label = day.isoformat()
        if label not in tss and covers(training_coverage, _midnight(day), _midnight(day + timedelta(days=1))):
            known_tss[label] = [0]
    charts.append(line("同期训练负荷（TSS）", labels, {"TSS": known_tss}, sum))
    charts[-1]["group"] = "recovery"
    latest = max((d for d in same_day if d in labels), default=None)
    if latest:
        points = same_day[latest]
        charts.append(chart(f"{latest} 日内身体资源（%）", sorted(points),
                            {"身体资源": [points[k] for k in sorted(points)]}))
        charts[-1]["group"] = "recovery"
    rows = [[item["day"], item["start"], item["end"],
             item["kind_label"],
             round(item["duration"]/3600, 2) if item["duration"] is not None and item["duration"] >= 0 else None]
            for item in reversed(sessions)]
    return charts, rows, len(totals), latest_metrics


def daily_report(entries, days, source, goal, period):
    labels = [day.isoformat() for day in days]
    actual = defaultdict(lambda: defaultdict(dict))
    for stamp, row in entries:
        value = numeric(row["Sample"].get("Value"))
        if (row["Name"] in ("stepcount", "energyconsumption") and row["Aggregation"] == "sum"
                and value is not None and value >= 0):
            actual[row["Source"]][row["Name"]][stamp[:10]] = value
    providers = sorted(actual)
    source = source or max(providers, key=lambda key: (
        len(actual[key]["stepcount"]), len(actual[key]["energyconsumption"])), default="")
    steps = actual[source]["stepcount"] if source else {}
    groups = defaultdict(list)
    for day in days:
        group = ((day-timedelta(days=day.weekday())).isoformat() if period == "week" else
                 day.strftime("%Y-%m") if period == "month" else day.isoformat())
        groups[group].append(day.isoformat())
    charts = []
    for metric, title, divisor in (("stepcount", "步数", 1), ("energyconsumption", "日常能量（kcal）", 4184)):
        values = actual[source][metric] if source else {}
        series = [round(sum(values[d] for d in group if d in values) / divisor, 1)
                  if any(d in values for d in group) else None for group in groups.values()]
        name = source or "来源"
        display_labels = [f"{key} ({sum(d in values for d in group)}/{len(group)})" if period != "day" else key
                          for key, group in groups.items()]
        charts.append(chart(title, display_labels, {name: series}, "bar"))
        if period != "day":
            charts[-1]["hint"] = "标签括号为有效天数 / 这一柱所涵盖的天数。数值只汇总有记录的日期。"
    valid = [steps[day] for day in labels if day in steps]
    activity_days = steps.keys() | actual[source]["energyconsumption"].keys() if source else set()
    return charts, providers, source, {"days": len(valid), "missing": len(labels)-len(valid),
                                        "latest": max(activity_days, default=None),
                                        "average": round(mean(valid)) if valid else None,
                                        "goal_days": sum(v >= goal for v in valid) if goal else None}
