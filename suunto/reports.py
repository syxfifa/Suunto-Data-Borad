"""Local training and wellness reports backed by captured Suunto fields."""

from collections import Counter, defaultdict
from datetime import date, datetime, time, timedelta
from statistics import mean, median
from urllib.parse import urlencode

from .reports_wellness import (WELLNESS_FIELDS, _session_bounds, daily_report, line, mapping_fields,
                               parsed_stamp, recovery_baselines, resolved_sleep_day, sleep_day_breakdown,
                               sleep_range_breakdown, sleep_sessions, values_by_day, wellness)
from .wellness_fields import reading, STAGE_MINUTE_DIVISORS
from .sync import TZ
from .views import WORKOUT_DIVISORS, chart, covers, numeric, summary, workout_display_value, workout_speed, workout_value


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


def sparkline_points(values, *, selected_idx=None, width=120, height=34, pad=4, zero_base=True):
    """Build smooth SVG sparkline path, area fill path, and dots from observed values."""
    total = len(values)
    points = [(i, float(v)) for i, v in enumerate(values) if v is not None]
    if not points or all(v <= 0 for _, v in points):
        return {"has_data": False, "line": "", "area": "", "dots": [], "baseline_y": height - pad}
    vals = [v for _, v in points]
    if zero_base:
        low = min(0.0, min(vals))
        high = max(vals)
    else:
        vmin, vmax = min(vals), max(vals)
        margin = max(0.35, (vmax - vmin) * 0.18) if vmax > vmin else 0.5
        low = max(0.0, vmin - margin)
        high = vmax + margin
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


def weekly_goal_progress(week_rows, week_summary, preferences):
    """Evaluate weekly goal across distance (km), duration (hours), or climb (m), optionally scoped to one sport."""
    metric = preferences.get("weekly_goal_metric") or "km"
    if metric not in ("km", "hours", "climb"):
        metric = "km"
    target = preferences.get("weekly_goal_value")
    if target is None and metric == "km":
        target = preferences.get("weekly_km")
    if target is None or target <= 0:
        return None
    sport = (preferences.get("weekly_goal_sport") or "").strip()
    scoped_rows = [(at, row) for at, row in week_rows if not sport or sport_name(row) == sport]
    totals = period_totals(scoped_rows, week_summary["covered"]) if sport else week_summary
    meta = {
        "km": ("距离目标", "km", totals["km"]),
        "hours": ("时长目标", "小时", round(totals["minutes"] / 60, 2) if totals["minutes"] is not None else None),
        "climb": ("爬升目标", "m", totals["climb"]),
    }
    label, unit, current = meta[metric]
    pct = min(100, round(current / target * 100)) if current is not None else None
    title = f"每周{sport + ' ' if sport else ''}{label}"
    return {
        "metric": metric, "sport": sport, "title": title, "unit": unit,
        "target": target, "current": current, "pct": pct,
    }


def workout_peer_baseline(current_row, peer_rows, *, min_samples=2):
    """Compare one workout against recent same-sport peers (pace/speed, avg HR, aerobic EF)."""
    if len(peer_rows) < min_samples:
        return None
    cur_dist = workout_value(current_row, "distance")
    cur_dur = workout_value(current_row, "duration")
    cur_hr = workout_value(current_row, "heart_rate")
    cur_speed_unit, cur_speed_val = workout_speed(current_row)
    cur_ef = ((cur_dist / (cur_dur / 60)) / cur_hr) if (cur_dist and cur_dur and cur_dur > 0 and cur_hr and cur_hr > 0) else None

    peer_hrs, peer_efs, peer_mps = [], [], []
    for _, row in peer_rows:
        hr = workout_value(row, "heart_rate")
        if hr is not None and hr > 0:
            peer_hrs.append(hr)
        dist = workout_value(row, "distance")
        dur = workout_value(row, "duration")
        if dist and dist > 0 and dur and dur > 0:
            mps = dist / dur
            peer_mps.append(mps)
            if hr is not None and hr > 0:
                peer_efs.append((dist / (dur / 60)) / hr)

    notes = []
    if cur_dist and cur_dist > 0 and cur_dur and cur_dur > 0 and len(peer_mps) >= min_samples:
        cur_mps = cur_dist / cur_dur
        avg_mps = mean(peer_mps)
        if cur_speed_unit == "min/km":
            cur_sec = 1000 / cur_mps
            avg_sec = 1000 / avg_mps
            diff_sec = round(cur_sec - avg_sec)
            if abs(diff_sec) >= 2:
                m, s = divmod(abs(diff_sec), 60)
                verb = "快" if diff_sec < 0 else "慢"
                notes.append(f"配速比均值{verb} {m}'{s:02d}\"/km")
            else:
                notes.append("配速接近均值")
        else:
            diff_kmh = round((cur_mps - avg_mps) * 3.6, 1)
            notes.append(f"均速 {diff_kmh:+.1f} km/h")
    if cur_hr is not None and len(peer_hrs) >= min_samples:
        diff_hr = round(cur_hr - mean(peer_hrs))
        notes.append(f"均心率 {diff_hr:+d} bpm（均值 {round(mean(peer_hrs))}）")
    if cur_ef is not None and len(peer_efs) >= min_samples:
        diff_ef = round(cur_ef - mean(peer_efs), 2)
        notes.append(f"有氧效率 EF {diff_ef:+.2f}（均值 {round(mean(peer_efs), 2)}）")
    if not notes:
        return None
    return {"count": len(peer_rows), "sport": sport_name(current_row), "summary": " · ".join(notes)}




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
