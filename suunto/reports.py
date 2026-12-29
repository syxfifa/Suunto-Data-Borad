"""Local training and wellness reports backed by captured Suunto fields."""

from collections import Counter, defaultdict
from datetime import date, datetime, time, timedelta
from statistics import mean, median
from urllib.parse import urlencode

from .wellness_fields import reading, sleep_category, STAGE_MINUTE_DIVISORS
from .sync import TZ, timestamp
from .views import WORKOUT_DIVISORS, chart, covers, numeric, summary, workout_display_value, workout_speed, workout_value


# Optional metrics bind to observed entryData keys. The instance owner confirms
# their meaning and units before the charts convert units or group sleep sessions.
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


def dates(first, last):
    return [first + timedelta(days=i) for i in range((last - first).days + 1)]


def midnight(day):
    return datetime.combine(day, time.min, TZ)


def sport_name(row):
    return row.get("activityName") or "未标注运动类型"


def sport_counts(rows):
    return Counter(sport_name(item) for _, item in rows).most_common()


def sport_breakdown(rows, covered):
    grouped = defaultdict(list)
    for item in rows:
        grouped[sport_name(item[1])].append(item)
    items = [{"name": name, **period_totals(entries, covered)} for name, entries in grouped.items()]
    items.sort(key=lambda item: (-(item["minutes"] or 0), -(item["km"] or 0), -(item["n"] or 0), item["name"]))
    return items


def period_totals(rows, covered):
    vals = [workout_value(row, "tss") for _, row in rows]
    known = bool(rows) or covered
    return {
        "n": len(rows) if known else None,
        "km": observed_total([workout_value(row, "distance") for _, row in rows], WORKOUT_DIVISORS["distance"]) if known else None,
        "minutes": observed_total([workout_value(row, "duration") for _, row in rows], WORKOUT_DIVISORS["duration"]) if known else None,
        "climb": observed_total([workout_value(row, "ascent") for _, row in rows], 1) if known else None,
        "tss": observed_total(vals, 1) if known else None,
        "tss_count": sum(v is not None for v in vals),
        "covered": covered,
    }


def observed_total(values, divisor):
    return round(sum(values) / divisor, 2) if all(value is not None for value in values) else None


def period_summary(rows, begin, end, intervals):
    covered = covers(intervals, begin, end)
    start, finish = begin.isoformat(), end.isoformat()
    confirmed_until = max((min(finish, item["end_at"]) for item in intervals
                           if item["start_at"] < finish and item["end_at"] > start), default=None)
    included = [(at, row) for at, row in rows if start <= at < finish]
    return {**period_totals(included, covered), "confirmed_until": confirmed_until}


def weekly_progress(rows, previous_rows, begin, now, intervals):
    week = period_summary(rows, begin, now, intervals)
    delta = None
    offset = timedelta(days=7)
    # Use only the continuous coverage starting on Monday, and match the
    # cutoff to the same weekday and time last week.
    cutoff = max((min(now, datetime.fromisoformat(item["end_at"])) for item in intervals
                  if item["start_at"] <= begin.isoformat() < item["end_at"]), default=None)
    if cutoff and cutoff > begin and covers(intervals, begin - offset, cutoff - offset):
        current = period_summary(rows, begin, cutoff, intervals)
        previous = period_summary(previous_rows, begin - offset, cutoff - offset, intervals)
        delta = {"n": current["n"] - previous["n"], "at": cutoff,
                 "km": round(current["km"] - previous["km"], 2)
                 if current["km"] is not None and previous["km"] is not None else None}
    return {**week, "delta": delta}


def aurora_week(first, selected, today, workouts, sleep, recovery, intervals, fields, stage_unit="seconds"):
    """Summarize Beijing calendar days without equating missing samples to zero."""
    days = dates(first, first + timedelta(days=6))
    grouped = defaultdict(list)
    for stamp, row in workouts:
        grouped[stamp[:10]].append((stamp, row))
    sessions = sleep_sessions(sleep, fields)
    durations = defaultdict(list)
    sleep_quality = defaultdict(list)
    stage_minutes = {key: defaultdict(list) for key in ("deep", "light", "rem")}
    sleep_days = set()
    for item in sessions:
        sleep_days.add(item["day"])
        duration = item["duration"]
        if duration is not None and duration >= 0:
            durations[item["day"]].append(duration)
        quality = numeric(reading(item["data"], "quality", fields)[0])
        if quality is not None:
            sleep_quality[item["day"]].append(quality)
        for key in ("deep", "light", "rem"):
            raw, unit = reading(item["data"], key, fields, stage_unit)
            val = numeric(raw)
            if val is not None and val >= 0:
                stage_minutes[key][item["day"]].append(val / STAGE_MINUTE_DIVISORS[unit])
    balance, morning = defaultdict(list), {}
    stress_states = defaultdict(list)
    hrv_by_day = values_by_day(recovery, "hrv", fields)
    rhr_by_day = values_by_day(recovery, "resting_hr", fields)
    recovery_days = set()
    for stamp, row in recovery:
        recovery_days.add(stamp[:10])
        data = row.get("entryData")
        if not isinstance(data, dict):
            continue
        day = stamp[:10]
        value = numeric(data.get("Balance"))
        if value is not None and 0 <= value <= 1:
            balance[day].append(value)
            if "05:00" <= stamp[11:16] < "10:00":
                morning.setdefault(day, value)
        state = numeric(data.get("StressState"))
        if state in (1, 2, 3, 4):
            stress_states[day].append(int(state))

    snapshots = []
    for day in days:
        key = day.isoformat()
        rows = grouped[key]
        covered = day < today and covers(intervals, midnight(day), midnight(day + timedelta(days=1)))
        totals = period_totals(rows, covered)
        sleep_hours = round(sum(durations[key]) / 3600, 1) if durations[key] else None
        resource = morning.get(key)
        label = "晨间身体资源"
        if resource is None and balance[key]:
            resource = mean(balance[key])
            label = "日均身体资源"
        stages = []
        stage_sum = sum(sum(stage_minutes[k][key]) for k in ("deep", "light", "rem"))
        if stage_sum > 0:
            for k, name in (("deep", "深睡"), ("light", "浅睡"), ("rem", "REM")):
                mins = round(sum(stage_minutes[k][key]))
                if mins > 0:
                    stages.append({"key": k, "label": name, "minutes": mins, "pct": round(mins / stage_sum * 100)})
        day_stress = stress_states[key]
        stress_pct = round(day_stress.count(4) / len(day_stress) * 100) if day_stress else None
        snapshots.append({
            "date": day, "n": totals["n"], "covered": covered,
            "future": day > today, "picked": day == selected, "sleep": sleep_hours,
            "sleep_breakdown": sleep_day_breakdown(sessions, key, digits=1),
            "sleep_quality": round(mean(sleep_quality[key])) if sleep_quality[key] else None,
            "sleep_stages": stages,
            "hrv": round(median(hrv_by_day[key]), 1) if hrv_by_day.get(key) else None,
            "resting_hr": round(median(rhr_by_day[key])) if rhr_by_day.get(key) else None,
            "stress_pct": stress_pct,
            "resource": round(resource * 100) if resource is not None else None,
            "sleep_recorded": key in sleep_days, "recovery_recorded": key in recovery_days,
            "resource_label": label, "km": totals["km"], "minutes": totals["minutes"], "tss": totals["tss"],
        })
    labels = [day.strftime("%m/%d") for day in days]
    def make_series(name, field, unit, *, activity=False):
        result = chart(name, labels, {unit: [item[field] for item in snapshots]}, "bar")
        result["aurora"] = True
        result["selected"] = (selected - first).days
        if activity:
            result["ranges"] = [(day.isoformat(), day.isoformat()) for day in days]
            result["covered"] = [item["covered"] for item in snapshots]
            result["counts"] = [item["n"] for item in snapshots]
        return result

    return snapshots, [
        [make_series("睡眠时长", "sleep", "小时"), make_series("身体资源", "resource", "%")],
        [make_series("训练负荷", "tss", "TSS", activity=True), make_series("训练距离", "km", "km", activity=True)],
    ]


def grouped_totals(rows, first, last, coverage, monthly=False):
    grouped = defaultdict(list)
    for at, row in rows:
        day = date.fromisoformat(at[:10])
        label = day.strftime("%Y-%m") if monthly else (day - timedelta(days=day.weekday())).isoformat()
        grouped[label].append((at, row))
    periods = []
    start = first
    while start <= last:
        if monthly:
            label = start.strftime("%Y-%m")
            boundary = (start.replace(day=28) + timedelta(days=4)).replace(day=1)
        else:
            label = (start - timedelta(days=start.weekday())).isoformat()
            boundary = start + timedelta(days=7 - start.weekday())
        end = min(boundary, last + timedelta(days=1))
        entries = grouped[label]
        totals = period_summary(entries, midnight(start), midnight(end), coverage)
        by_sport = defaultdict(list)
        if not monthly:
            for entry in entries:
                by_sport[sport_name(entry[1])].append(entry)
        periods.append({"period": label, "start": start.isoformat(), "end": (end - timedelta(days=1)).isoformat(),
                        **totals, "sports": [
                            {"name": name, **period_totals(items, totals["covered"])}
                            for name, items in sorted(by_sport.items(), key=lambda pair: (-len(pair[1]), pair[0]))
                        ]})
        start = end
    return list(reversed(periods))


def acwr_series(rows, first, last, coverage):
    daily = defaultdict(list)
    for at, row in rows:
        daily[date.fromisoformat(at[:10])].append(workout_value(row, "tss"))
    labels, ratio = [], []
    for day in dates(first, last):
        start = day - timedelta(days=27)
        labels.append(day.isoformat())
        if not covers(coverage, midnight(start), midnight(day + timedelta(days=1))):
            ratio.append(None)
            continue
        values = [[*daily.get(d, [])] for d in dates(start, day)]
        if any(v is None or v < 0 for group in values for v in group):
            ratio.append(None)
            continue
        total = sum(map(sum, values))
        ratio.append(round(4 * sum(map(sum, values[-7:])) / total, 2) if total else None)
    return chart("急慢性负荷比（ACWR）", labels, {"ACWR": ratio})


def pmc_series(rows, first, last):
    """Compute CTL (42d EMA), ATL (7d EMA), and TSB (CTL - ATL) from observed daily TSS."""
    daily = defaultdict(list)
    missing_tss = 0
    for at, row in rows:
        value = workout_value(row, "tss")
        if value is not None and value >= 0:
            daily[date.fromisoformat(at[:10])].append(value)
        else:
            missing_tss += 1
    labels = [day.isoformat() for day in dates(first, last)]
    if not daily:
        empty = [None] * len(labels)
        result = chart("体能 / 疲劳 / 状态（PMC）", labels, {"CTL 体能": empty, "ATL 疲劳": empty, "TSB 状态": empty})
        result["hint"] = "CTL（42 日指数均值）· ATL（7 日指数均值）· TSB = CTL − ATL。需要活动包含 TSS 读数。"
        return result, None
    earliest_tss = min(daily)
    walk_start = min(earliest_tss, first)
    ctl = atl = 0.0
    ctl_map, atl_map, tsb_map = {}, {}, {}
    for day in dates(walk_start, last):
        day_tss = sum(daily.get(day, ()))
        ctl += (day_tss - ctl) / 42
        atl += (day_tss - atl) / 7
        if day >= earliest_tss:
            ctl_map[day] = round(ctl, 1)
            atl_map[day] = round(atl, 1)
            tsb_map[day] = round(ctl - atl, 1)
    span = dates(first, last)
    ctl_vals = [ctl_map.get(day) for day in span]
    atl_vals = [atl_map.get(day) for day in span]
    tsb_vals = [tsb_map.get(day) for day in span]
    result = chart("体能 / 疲劳 / 状态（PMC）", labels,
                   {"CTL 体能": ctl_vals, "ATL 疲劳": atl_vals, "TSB 状态": tsb_vals})
    result["hint"] = "CTL（42 日指数均值）· ATL（7 日指数均值）· TSB = CTL − ATL。缺 TSS 的活动在连续曲线中按 0 计。"
    latest_day = next((day for day in reversed(span) if day in ctl_map), None)
    if latest_day is None:
        return result, None
    latest_tsb = tsb_map[latest_day]
    state = ("恢复新鲜（适合比赛或减量）" if latest_tsb > 5 else
             "最佳适应区" if latest_tsb >= -10 else
             "高负荷积累" if latest_tsb >= -25 else
             "疲劳预警（注意恢复）")
    return result, {
        "date": latest_day.isoformat(), "ctl": ctl_map[latest_day],
        "atl": atl_map[latest_day], "tsb": latest_tsb, "state": state,
        "tss_days": len(daily), "missing_tss": missing_tss,
    }


def hr_zone_distribution(rows, weekly, first, last):
    """Aggregate observed heart-rate zones into 80/20 polarized bands (Z1-Z2, Z3, Z4-Z5)."""
    first_label = first - timedelta(days=first.weekday()) if weekly else first
    step = 7 if weekly else 1
    labels = []
    offset = 0
    while first_label + timedelta(days=offset) <= last:
        labels.append((first_label + timedelta(days=offset)).isoformat())
        offset += step
    buckets = {label: [0.0, 0.0, 0.0] for label in labels}
    has_data = set()
    matched = 0
    totals = [0.0, 0.0, 0.0]
    for at, row in rows:
        zones = summary(row).get("zones")
        group = zones.get("heartRate") if isinstance(zones, dict) else None
        if not isinstance(group, dict):
            continue
        values = [numeric(zone.get("totalTime")) if isinstance(zone := group.get(f"zone{i}"), dict) else None
                  for i in range(1, 6)]
        seconds = numeric(row.get("totalTimeSeconds"))
        if not any(v is not None for v in values) or any(v is not None and v < 0 for v in values):
            continue
        known = sum(v or 0 for v in values)
        if seconds is not None and known > seconds * 1.1 + 1:
            continue
        day = date.fromisoformat(at[:10])
        key = (day - timedelta(days=day.weekday())).isoformat() if weekly else day.isoformat()
        if key not in buckets:
            continue
        low = ((values[0] or 0) + (values[1] or 0)) / 60
        mid = (values[2] or 0) / 60
        high = ((values[3] or 0) + (values[4] or 0)) / 60
        buckets[key][0] += low
        buckets[key][1] += mid
        buckets[key][2] += high
        totals[0] += low
        totals[1] += mid
        totals[2] += high
        has_data.add(key)
        matched += 1
    columns = {
        "Z1–Z2 低强度": [round(buckets[label][0], 1) if label in has_data else None for label in labels],
        "Z3 混氧": [round(buckets[label][1], 1) if label in has_data else None for label in labels],
        "Z4–Z5 高强度": [round(buckets[label][2], 1) if label in has_data else None for label in labels],
    }
    result = {**chart("心率区间分布（分钟）", labels, columns, "bar"), "stacked": True}
    total_minutes = sum(totals)
    if total_minutes <= 0:
        result["hint"] = "需要包含心率区间明细的活动记录（可从设置页补齐缺失的运动详情）。"
        return result, None
    low_pct = round(totals[0] / total_minutes * 100, 1)
    mid_pct = round(totals[1] / total_minutes * 100, 1)
    high_pct = round(totals[2] / total_minutes * 100, 1)
    result["hint"] = (f"所选时段 {matched} 场有效心率区间：Z1–Z2 {low_pct}% · Z3 {mid_pct}% · Z4–Z5 {high_pct}%"
                      "（80/20 耐力参考：低强度约 75–80%）。")
    return result, {
        "workouts": matched, "total_minutes": round(total_minutes, 1),
        "low_pct": low_pct, "mid_pct": mid_pct, "high_pct": high_pct,
    }


def aerobic_efficiency_series(rows, weekly, first, last, sport=""):
    """Compute Aerobic Efficiency Factor (speed m/min / avg HR bpm) for a single sport."""
    candidates = []
    for at, row in rows:
        distance = workout_value(row, "distance")
        duration = workout_value(row, "duration")
        hr = workout_value(row, "heart_rate")
        if distance is not None and distance > 0 and duration is not None and duration > 0 and hr is not None and hr > 0:
            candidates.append((at, sport_name(row), (distance / (duration / 60)) / hr))
    target_sport = sport
    if not target_sport and candidates:
        target_sport = Counter(name for _, name, _ in candidates).most_common(1)[0][0]
    selected = [(at, ef) for at, name, ef in candidates if name == target_sport]
    first_label = first - timedelta(days=first.weekday()) if weekly else first
    step = 7 if weekly else 1
    labels = []
    offset = 0
    while first_label + timedelta(days=offset) <= last:
        labels.append((first_label + timedelta(days=offset)).isoformat())
        offset += step
    grouped = defaultdict(list)
    for at, ef in selected:
        day = date.fromisoformat(at[:10])
        key = (day - timedelta(days=day.weekday())).isoformat() if weekly else day.isoformat()
        grouped[key].append(ef)
    ef_vals = [round(mean(grouped[label]), 2) if grouped.get(label) else None for label in labels]
    trend_vals = []
    recent = []
    for value in ef_vals:
        if value is not None:
            recent.append(value)
        trend_vals.append(round(mean(recent[-4:]), 2) if value is not None and len(recent) >= 2 else None)
    title = f"有氧效率趋势 · {target_sport}（EF）" if target_sport else "有氧效率趋势（EF）"
    result = chart(title, labels, {"EF": ef_vals, "近期均值": trend_vals})
    result["hint"] = "EF = 速度（米/分）÷ 平均心率（bpm）。同一运动类型下数值越高，代表同等心率输出更快。"
    non_null = [v for v in ef_vals if v is not None]
    if not non_null:
        return result, None
    delta = round(non_null[-1] - non_null[0], 2) if len(non_null) >= 2 else None
    return result, {
        "sport": target_sport, "count": len(selected),
        "latest": non_null[-1], "average": round(mean(non_null), 2), "delta": delta,
    }


def sparkline_points(values, *, selected_idx=None, width=120, height=34, pad=4):
    """Build smooth SVG sparkline path, area fill path, and dots from observed values."""
    total = len(values)
    points = [(i, float(v)) for i, v in enumerate(values) if v is not None]
    if not points or all(v <= 0 for _, v in points):
        return {"has_data": False, "line": "", "area": "", "dots": [], "baseline_y": height - pad}
    vals = [v for _, v in points]
    low = min(0.0, min(vals))
    high = max(vals)
    span = high - low
    inner_w = max(1.0, width - 2 * pad)
    inner_h = max(1.0, height - 2 * pad)
    coords = []
    for idx, val in points:
        x = pad + (inner_w * idx / max(1, total - 1)) if total > 1 else width / 2
        y = (height - pad - inner_h * (val - low) / span) if span > 0 else height * 0.45
        coords.append((round(x, 1), round(y, 1), idx, val))
    if len(coords) == 1:
        x0, y0, idx0, val0 = coords[0]
        line = f"M {pad},{y0} L {width - pad},{y0}"
        area = f"M {pad},{height - pad} L {pad},{y0} L {width - pad},{y0} L {width - pad},{height - pad} Z"
    else:
        segs = [f"M {coords[0][0]},{coords[0][1]}"]
        for i in range(1, len(coords)):
            x_prev, y_prev = coords[i - 1][0], coords[i - 1][1]
            x_cur, y_cur = coords[i][0], coords[i][1]
            cx = round((x_prev + x_cur) / 2, 1)
            segs.append(f"C {cx},{y_prev} {cx},{y_cur} {x_cur},{y_cur}")
        line = " ".join(segs)
        area = f"{line} L {coords[-1][0]},{height - pad} L {coords[0][0]},{height - pad} Z"
    dots = [
        {"x": x, "y": y, "selected": idx == selected_idx, "value": val}
        for x, y, idx, val in coords
    ]
    return {"has_data": True, "line": line, "area": area, "dots": dots, "baseline_y": height - pad}


def week_bar_chart(rows, week_start, today, *, selected_day=None):
    """Build 7-day inline bar + trend data for the Home weekly training card."""
    days = dates(week_start, week_start + timedelta(days=6))
    grouped = defaultdict(list)
    for stamp, row in rows:
        grouped[stamp[:10]].append((stamp, row))
    km_vals, min_vals, counts = [], [], []
    for d in days:
        entries = grouped[d.isoformat()]
        counts.append(len(entries))
        km_sum = sum(v for _, r in entries if (v := workout_value(r, "distance")) is not None and v > 0) / 1000
        min_sum = sum(v for _, r in entries if (v := workout_value(r, "duration")) is not None and v > 0) / 60
        km_vals.append(round(km_sum, 1))
        min_vals.append(round(min_sum))
    use_minutes = max(km_vals) <= 0 and max(min_vals) > 0
    unit = "分钟" if use_minutes else "km"
    series = min_vals if use_minutes else km_vals
    peak = max(series) if series else 0
    if peak <= 0:
        scale_max = 15
    elif peak <= 10:
        scale_max = 10
    elif peak <= 15:
        scale_max = 15
    elif peak <= 20:
        scale_max = 20
    else:
        step = 10 if peak <= 100 else 25
        scale_max = int(((peak * 1.15) // step + 1) * step)

    bars = []
    trend_pts = []
    # SVG viewBox 0 0 360 124: left 28px for Y-axis ticks, plot x=32..354, y=20..88 (height 68)
    plot_x0, plot_w = 32.0, 322.0
    top_y, base_y = 20.0, 88.0
    usable_h = base_y - top_y
    col_w = plot_w / 7.0
    for idx, (d, val, cnt) in enumerate(zip(days, series, counts)):
        pct = round(min(100.0, (val / scale_max) * 100.0), 1) if scale_max > 0 and val > 0 else 0.0
        cx = round(plot_x0 + col_w * idx + col_w / 2.0, 1)
        cy = round(base_y - (usable_h * pct / 100.0), 1)
        bars.append({
            "date": d.isoformat(),
            "label": d.strftime("%m/%d"),
            "value": val,
            "count": cnt,
            "pct": pct,
            "is_today": d == today,
            "is_selected": d == selected_day,
            "future": d > today,
            "cx": cx,
            "cy": cy,
        })
        if d <= today:
            trend_pts.append((cx, cy, val))

    trend_path = ""
    if len(trend_pts) >= 2 and peak > 0:
        segs = [f"M {trend_pts[0][0]},{trend_pts[0][1]}"]
        for i in range(1, len(trend_pts)):
            x0, y0 = trend_pts[i - 1][0], trend_pts[i - 1][1]
            x1, y1 = trend_pts[i][0], trend_pts[i][1]
            mid_x = round((x0 + x1) / 2.0, 1)
            segs.append(f"C {mid_x},{y0} {mid_x},{y1} {x1},{y1}")
        trend_path = " ".join(segs)
    y_ticks = [
        {"label": str(scale_max), "y": top_y},
        {"label": str(round(scale_max * 2 / 3)), "y": round(top_y + usable_h / 3, 1)},
        {"label": str(round(scale_max / 3)), "y": round(top_y + usable_h * 2 / 3, 1)},
        {"label": "0", "y": base_y},
    ]
    return {
        "unit": unit,
        "scale_max": scale_max,
        "has_data": peak > 0,
        "y_ticks": y_ticks,
        "bars": bars,
        "trend_path": trend_path,
        "trend_dots": [{"x": x, "y": y} for x, y, _ in trend_pts] if peak > 0 else [],
    }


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
        delta = today_val - base_val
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


def period_block_comparison(rows, end_day, coverage, *, block_days=28):
    """Compare the latest block ending on end_day with the immediately preceding block."""
    curr_start = end_day - timedelta(days=block_days - 1)
    prev_end = curr_start - timedelta(days=1)
    prev_start = prev_end - timedelta(days=block_days - 1)
    current = period_summary(rows, midnight(curr_start), midnight(end_day + timedelta(days=1)), coverage)
    previous = period_summary(rows, midnight(prev_start), midnight(prev_end + timedelta(days=1)), coverage)
    if not current["n"] and not previous["n"] and not current["covered"] and not previous["covered"]:
        return None
    metrics = []
    for key, label, unit, digits in (
        ("minutes", "总时长", "分钟", 1),
        ("km", "总距离", "km", 2),
        ("climb", "总爬升", "m", 0),
        ("tss", "总负荷", "TSS", 0),
        ("n", "活动次数", "次", 0),
    ):
        cur_val, prev_val = current[key], previous[key]
        delta = pct = None
        if cur_val is not None and prev_val is not None:
            raw_delta = cur_val - prev_val
            delta = round(raw_delta) if digits == 0 else round(raw_delta, digits)
            if prev_val > 0:
                pct = round((cur_val - prev_val) / prev_val * 100)
        metrics.append({
            "key": key, "label": label, "unit": unit,
            "current": cur_val, "previous": prev_val,
            "delta": delta, "pct": pct,
        })
    return {
        "block_days": block_days,
        "current": {"start": curr_start.isoformat(), "end": end_day.isoformat(), **current},
        "previous": {"start": prev_start.isoformat(), "end": prev_end.isoformat(), **previous},
        "metrics": metrics,
    }


def training_milestones(keyed_rows, *, sport="", return_to=""):
    """Extract all-time observed single-session and weekly milestones from local records."""
    if not keyed_rows:
        return []
    milestones = []
    single_specs = (
        ("distance", "单次最长距离", "km", 1000, 2),
        ("ascent", "单次最大爬升", "m", 1, 0),
        ("duration", "单次最长时长", "分钟", 60, 1),
        ("tss", "单次最高负荷", "TSS", 1, 0),
    )
    for metric, label, unit, divisor, digits in single_specs:
        best = None
        for at, row, key in keyed_rows:
            raw = workout_value(row, metric)
            if raw is None or raw <= 0:
                continue
            if best is None or raw > best[0] or (raw == best[0] and at > best[1]):
                best = (raw, at, row, key)
        if best:
            raw, at, row, key = best
            val = round(raw / divisor) if digits == 0 else round(raw / divisor, digits)
            name = row.get("workoutName") or sport_name(row)
            link = "/workout?" + urlencode({"id": key, "return_to": return_to}) if key else None
            milestones.append({
                "label": label, "value": val, "unit": unit,
                "date": at[:10], "detail": f"{name} · {at[:10]}", "link": link,
            })

    weeks = defaultdict(lambda: {"minutes": 0.0, "climb": 0.0, "km": 0.0, "n": 0})
    for at, row, _ in keyed_rows:
        day = date.fromisoformat(at[:10])
        monday = day - timedelta(days=day.weekday())
        bucket = weeks[monday]
        bucket["n"] += 1
        dur = workout_value(row, "duration")
        if dur is not None and dur > 0:
            bucket["minutes"] += dur / 60
        asc = workout_value(row, "ascent")
        if asc is not None and asc > 0:
            bucket["climb"] += asc
        dist = workout_value(row, "distance")
        if dist is not None and dist > 0:
            bucket["km"] += dist / 1000

    for field, label, unit, digits in (
        ("minutes", "单周最高时长", "分钟", 1),
        ("climb", "单周最高爬升", "m", 0),
    ):
        candidates = [(val[field], monday, val) for monday, val in weeks.items() if val[field] > 0]
        if not candidates:
            continue
        best_val, monday, stats = max(candidates, key=lambda item: (item[0], item[1]))
        sunday = monday + timedelta(days=6)
        val_out = round(best_val) if digits == 0 else round(best_val, digits)
        link = "/activities?" + urlencode({
            "start": monday.isoformat(), "end": sunday.isoformat(), "sport": sport, "return_to": return_to,
        })
        milestones.append({
            "label": label, "value": val_out, "unit": unit,
            "date": monday.isoformat(),
            "detail": f"{monday.isoformat()} 周 · {stats['n']} 次活动",
            "link": link,
        })
    return milestones


def longest_streak(rows):
    days = sorted({date.fromisoformat(at[:10]) for at, _ in rows})
    best = current = 0
    previous = None
    for day in days:
        current = current + 1 if previous and day - previous == timedelta(days=1) else 1
        best = max(best, current)
        previous = day
    return best


def compare_metrics(row):
    unit, speed = workout_speed(row)
    return [workout_display_value(row, "distance"), workout_display_value(row, "duration"),
            f"{speed} {unit}" if speed is not None else None,
            workout_value(row, "ascent"), workout_value(row, "heart_rate"), workout_value(row, "tss")]


def intensity_charts(row):
    zones = summary(row).get("zones")
    if not isinstance(zones, dict):
        return []
    charts = []
    for key, label in (("heartRate", "心率"), ("power", "功率"), ("speed", "速度"), ("pace", "配速")):
        group = zones.get(key)
        if not isinstance(group, dict):
            continue
        values = [numeric(zone.get("totalTime")) if isinstance(zone := group.get(f"zone{i}"), dict) else None
                  for i in range(1, 6)]
        seconds = numeric(row.get("totalTimeSeconds"))
        if any(v is not None for v in values) and all(v is None or v >= 0 for v in values):
            known = sum(v or 0 for v in values)
            if seconds is None or known <= seconds * 1.1 + 1:
                charts.append(chart(f"{label}区间（分钟）", [f"Z{i}" for i in range(1, 6)],
                                    {label: [round(v/60, 2) if v is not None else None for v in values]}, "bar"))
    return charts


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
        # SleepId can recur across nights or naps, so scope fallback keys by
        # wake day and sleep category; explicit session windows take precedence.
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
        if label not in tss and covers(training_coverage, midnight(day), midnight(day + timedelta(days=1))):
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
