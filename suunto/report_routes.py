"""Overview, training reports and day-to-day display preferences."""

import asyncio
from datetime import date, datetime, time as clock_time, timedelta
import json
from typing import Annotated
from urllib.parse import urlencode

from fastapi import APIRouter, Form, HTTPException, Query, Request
from fastapi.responses import RedirectResponse

from .reports import (acwr_series, aerobic_efficiency_series, aurora_week, daily_report, dates,
                      grouped_totals, hr_zone_distribution, intensity_charts, longest_streak, midnight,
                      period_block_comparison, period_summary, pmc_series, recovery_baselines,
                      resolved_sleep_day, sleep_day_breakdown, sleep_range_breakdown, sleep_sessions,
                      sparkline_points, sport_breakdown, sport_counts, sport_name, training_milestones,
                      week_bar_chart, weekly_goal_progress, weekly_progress, wellness, workout_peer_baseline)
from .sync import TZ
from .views import (covers, local_return, lower_bound, numeric, records, summary, workout_chart,
                    workout_filter, workout_metrics, workout_page, workout_sql, workout_value)
from .web_shared import HOME_HEADERS, NO_CACHE, SOURCE_LABELS, TEMPLATES


def activity_link(start, end, sport="", return_to=""):
    return "/activities?" + urlencode({"start": start, "end": end, "sport": sport, "return_to": return_to})


def review_activities(store, begin, end, back, *, limit):
    _, _, _, rows, keys, names = workout_page(store, begin, end, 1, size=limit)
    return [(name or row[1] or "未命名活动", row[0][11:16],
             "/workout?" + urlencode({"id": key, "return_to": back}))
            for row, key, name in zip(rows, keys, names)]


def data_notice(store, source, begin, end, *, covered, has_records, missing_metric=False, filtered=False):
    label = SOURCE_LABELS[source]
    args = {"source": source}
    source_link = "/settings?" + urlencode(args) + "#source-status-" + source
    if begin and end and begin >= end:
        return (f"{label} · 所选日期尚未到来。", None)
    if not covered:
        start, finish = begin.isoformat() if begin else None, end.isoformat() if end else None
        item = store.failure_window(source, start, finish)
        if item:
            if item["retryable"]:
                args.update(window_start=item["start_at"], window_end=item["end_at"])
                source_link = "/settings?" + urlencode(args) + "#sync-window-target"
            return (f"{label} · 所选日期有同步失败的时段。", (source_link, "查看对应同步状态"))
        return (f"{label} · 所选日期尚未确认完整同步。", (source_link, "查看同步覆盖"))
    if not has_records:
        suffix = "暂无符合筛选条件的记录" if filtered else "暂无记录"
        return (f"{label} · 已查询，所选日期{suffix}。", None)
    if missing_metric:
        metric = {"sleep": "有效睡眠时长", "recovery": "有效身体资源读数"}.get(source)
        message = f"有记录，但缺少{metric}。" if metric else "部分活动缺少指标。"
        return (f"{label} · {message}", None)
    return None


def add_review_links(series, sport, back, today):
    for item in series:
        item["links"] = [activity_link(start, end, sport, back) if start <= today.isoformat() else None
                         for start, end in item["ranges"]]


def report_date_links(request, current, choices, **filters):
    if request.query_params.get("chart_view") == "table":
        filters["chart_view"] = "table"
    return [(f"近 {days} 天", request.url.path + "?" + urlencode({**filters, "days": days}), days == current)
            for days in choices]


def report_window(request, days, start, end, *, maximum, filters):
    """Resolve a rolling preset or an inclusive Beijing calendar range."""
    now = datetime.now(TZ)
    today = now.date()
    earliest = date(1900, 1, 1)
    custom = start is not None or end is not None
    if custom:
        if not start or not end:
            raise HTTPException(422, "请填写开始日期和结束日期。")
        if start > end:
            raise HTTPException(422, "结束日期不能早于开始日期。")
        if start < earliest or end > today:
            raise HTTPException(422, "请选择 1900 年 1 月 1 日至今天之间的日期。")
        if (end - start).days >= maximum:
            raise HTTPException(422, f"一次最多查看 {maximum} 天，请缩短日期范围。")
    else:
        start, end = today - timedelta(days=days - 1), today
    controls = dict(filters)
    if request.query_params.get("chart_view") == "table":
        controls["chart_view"] = "table"
    links = []
    for label, delta in (("上一周", -min(7, (start - earliest).days)),
                         ("下一周", min(7, (today - end).days))):
        if delta:
            shifted = timedelta(days=delta)
            href = request.url.path + "?" + urlencode({**controls, "start": start + shifted, "end": end + shifted})
            links.append((label, href, False))
    return {"first": start, "last": end, "end_at": min(now, midnight(end + timedelta(days=1))),
            "today": today, "length": (end - start).days + 1, "links": links, "controls": controls,
            "bounds": {"start": start, "end": end} if custom else {"days": days}}


def date_form_window(request, days, start, end, *, maximum, filters):
    parsed, malformed = {}, []
    for name, value in (("start", start), ("end", end)):
        try:
            parsed[name] = date.fromisoformat(value) if value else None
        except ValueError:
            malformed.append(name)
    try:
        if malformed:
            raise HTTPException(422, "请输入有效日期（YYYY-MM-DD）。")
        return report_window(request, days, parsed["start"], parsed["end"], maximum=maximum, filters=filters)
    except HTTPException as exc:
        return {"first": start, "last": end, "today": datetime.now(TZ).date(), "links": [],
                "controls": filters, "malformed": malformed, "error": exc.detail}


def _effective_today_end(coverage, begin, now, grace):
    """Within the sync interval grace window, treat today's latest confirmed sync timestamp as the cutoff."""
    start = begin.isoformat()
    checked_until = max(
        (min(now, datetime.fromisoformat(item["end_at"])) for item in coverage
         if item["start_at"] <= start < item["end_at"]),
        default=None,
    )
    if checked_until and checked_until > begin and (now - checked_until) <= grace:
        return checked_until
    return now


def _has_day_data(store, target_day, fields):
    begin = midnight(target_day)
    end = midnight(target_day + timedelta(days=1))
    if store.query(
        "SELECT 1 FROM records WHERE source IN ('workouts', 'recovery') AND occurred_at>=? AND occurred_at<? LIMIT 1",
        (begin.isoformat(), end.isoformat()),
    ):
        return True
    sleep_rows = records(store, "sleep", midnight(target_day - timedelta(days=1)), midnight(target_day + timedelta(days=2)))
    target_key = target_day.isoformat()
    return any(item["day"] == target_key for item in sleep_sessions(sleep_rows, fields))


def report_router(store, config, dashboard, mcp_state, retry_after, account_has_data):
    router = APIRouter()

    @router.get("/")
    def index(request: Request, day: str = "", overview: str = "week"):
        today = datetime.now(TZ)
        earliest = date(1900, 1, 1)
        preferences = config.read()
        wellness_fields = preferences.get("wellness_fields", {})
        auto_fallback_yesterday = False
        try:
            if day:
                chosen = date.fromisoformat(day)
                if not earliest <= chosen <= today.date():
                    raise ValueError
            else:
                chosen = today.date()
                yesterday = chosen - timedelta(days=1)
                if yesterday >= earliest and not _has_day_data(store, chosen, wellness_fields) and _has_day_data(store, yesterday, wellness_fields):
                    chosen = yesterday
                    auto_fallback_yesterday = True
            date_error = False
        except ValueError:
            chosen, date_error = today.date(), True
        review_start = chosen - timedelta(days=chosen.weekday())
        review_end = review_start + timedelta(days=6)
        query_end = min(today, midnight(review_end + timedelta(days=1)))
        intervals = store.coverage("workouts")
        review_workouts = records(store, "workouts", midnight(review_start), query_end)
        review_recovery = records(store, "recovery", midnight(review_start - timedelta(days=14)), query_end)
        snapshots, review_charts = aurora_week(
            review_start, chosen, today.date(),
            review_workouts,
            records(store, "sleep", midnight(review_start - timedelta(days=1)), today if review_end >= today.date()
                    else midnight(review_end + timedelta(days=2))),
            review_recovery,
            intervals, preferences.get("wellness_fields", {}),
            preferences.get("sleep_stage_unit", "seconds"),
        )
        day = today.date()
        week_start = day - timedelta(days=day.weekday())
        periods = {"week": ("本周", week_start),
                   "month": ("本月", day.replace(day=1)),
                   "7": ("近 7 天", day - timedelta(days=6)),
                   "28": ("近 28 天", day - timedelta(days=27))}
        overview = overview if overview in periods else "week"
        label, summary_start = periods[overview]
        view_args = {"chart_view": "table"} if request.query_params.get("chart_view") == "table" else {}
        review_query = urlencode({"overview": overview, **view_args})
        back = "/?" + urlencode({"day": chosen, "overview": overview, **view_args}) + "#aurora-review"
        add_review_links(review_charts[1], "", back, today.date())
        selected = snapshots[(chosen - review_start).days]
        selected["baselines"] = recovery_baselines(review_recovery, chosen, wellness_fields)
        selected_end = min(today, midnight(chosen + timedelta(days=1)))
        selected_begin = midnight(chosen)
        grace = timedelta(minutes=max(30, int(preferences.get("sync_interval_minutes") or 30)) + 5)
        workouts_end = _effective_today_end(intervals, selected_begin, selected_end, grace) if chosen == day else selected_end
        selected.update(period_summary(review_workouts, selected_begin, workouts_end, intervals))
        selected_activities = review_activities(store, selected_begin, selected_end, back, limit=3) if selected["n"] else []
        selected["notices"] = {}
        for source, has_records, missing_metric in (
            ("sleep", selected["sleep_recorded"], selected["sleep"] is None),
            ("recovery", selected["recovery_recorded"], selected["resource"] is None),
            ("workouts", selected["n"], any(selected[key] is None for key in ("km", "minutes", "tss"))),
        ):
            coverage = intervals if source == "workouts" else store.coverage(source)
            notice_begin = selected_begin - timedelta(hours=6) if source == "sleep" else selected_begin
            notice_end = _effective_today_end(coverage, notice_begin, selected_end, grace) if chosen == day else selected_end
            if source == "workouts" or missing_metric:
                selected["notices"][source] = data_notice(
                    store, source, notice_begin, notice_end, covered=covers(coverage, notice_begin, notice_end),
                    has_records=has_records, missing_metric=missing_metric,
                )
        data = records(store, "workouts", midnight(min(week_start, summary_start)), today)
        previous_start = midnight(week_start - timedelta(days=7))
        previous_end = today - timedelta(days=7)
        previous_rows = records(store, "workouts", previous_start, previous_end)
        week = weekly_progress(data, previous_rows, midnight(week_start), today, intervals)
        week_rows = [(at, row) for at, row in data if at[:10] >= week_start.isoformat()]
        week_sports = sport_breakdown(week_rows, week["covered"])
        goal_progress = weekly_goal_progress(week_rows, week, preferences)
        rolling_start = chosen - timedelta(days=6)
        rolling_workouts = records(store, "workouts", midnight(rolling_start), selected_end)
        rolling_sleep = records(
            store, "sleep", midnight(rolling_start - timedelta(days=1)),
            today if chosen >= today.date() else midnight(chosen + timedelta(days=2)),
        )
        rolling_days, _ = aurora_week(
            rolling_start, chosen, today.date(),
            rolling_workouts, rolling_sleep, [], intervals,
            preferences.get("wellness_fields", {}), preferences.get("sleep_stage_unit", "seconds"),
        )
        week_inline_chart = week_bar_chart(rolling_workouts, rolling_start, day, selected_day=chosen)
        sleep_spark = sparkline_points([item["sleep"] for item in rolling_days], selected_idx=6, width=156, height=46, pad=5, zero_base=False)
        training_sparks = {
            metric: sparkline_points([item[metric] for item in rolling_days], selected_idx=6, width=118, height=32, pad=4)
            for metric in ("km", "minutes", "tss")
        }
        period = period_summary(data, midnight(summary_start), today, intervals)
        data = [(at, row) for at, row in data if at[:10] >= summary_start.isoformat()]
        period_sports = sport_breakdown(data, period["covered"])
        prior = period_summary(previous_rows, previous_start, previous_end, intervals) if overview == "week" else None
        period_links = [(name, "/?" + urlencode({"day": chosen, "overview": key, **view_args}) + "#overview-summary", key == overview)
                        for key, (name, _) in periods.items()]
        stats = store.home_sync_status()
        connection = mcp_state()
        retry = retry_after()
        needs_connection = connection == "authorization_required"
        existing_data = account_has_data() if needs_connection else False
        returning_user = needs_connection and (existing_data or preferences.get("suunto_connected_before"))
        if needs_connection:
            warning = None
        elif retry:
            warning = f"Suunto 请求受限，请等待 {retry} 秒后再试。"
        elif connection == "error":
            warning = "Suunto 连接异常。看板仍可查看本地记录。"
        else:
            warning = {"partial": "最近一轮同步只更新了部分数据。", "failed": "最近一轮同步失败。"}.get(stats["latest_status"])
        return TEMPLATES.TemplateResponse(
            request=request, name="discovery.html",
            context={"overview": overview, "period": period, "period_label": label, "period_start": summary_start,
                     "period_end": today.isoformat(timespec="minutes"), "period_links": period_links,
                     "prior": prior, "review_query": review_query, "chosen_day": chosen,
                     "date_error": date_error, "requested_day": request.query_params.get("day", ""),
                     "week": week, "selected_cutoff": workouts_end.strftime("%H:%M") if chosen == day else None,
                     "auto_fallback_yesterday": auto_fallback_yesterday,
                     "selected_link": activity_link(chosen, chosen, return_to=back), "today": day,
                     "selected_activities": selected_activities,
                     "sleep_review_link": "/sleep-recovery?" + urlencode({
                         "start": review_start, "end": min(review_end, day), "review_day": chosen,
                         "return_to": back, **view_args,
                     }) + "#wellness-review",
                     "summary_link": "/training?" + urlencode({"start": summary_start, "end": day, "period": "week", **view_args}),
                     "week_chart_links": {
                         path: path + "?" + urlencode({"start": review_start, "end": min(review_end, day), **view_args})
                         for path in ("/training", "/sleep-recovery")
                     },
                     "needs_connection": needs_connection, "existing_data": existing_data, "returning_user": returning_user,
                     "sports": sport_counts(data), "week_sports": week_sports, "period_sports": period_sports,
                     "week_inline_chart": week_inline_chart, "sleep_spark": sleep_spark, "training_sparks": training_sparks,
                     "last_sync": stats["last_success_at"],
                     "sync_warning": warning, "freshness": store.home_sources(SOURCE_LABELS, stats["source_success"]),
                     "weekly_goal": preferences.get("weekly_km"), "goal_progress": goal_progress, "review_days": snapshots,
                     "selected": selected, "week_from": review_start,
                     "week_to": review_end, "review_charts": review_charts,
                     "previous_day": chosen - timedelta(days=1) if chosen - timedelta(days=1) >= earliest else None,
                     "next_day": chosen + timedelta(days=1) if chosen < today.date() else None,
                     "previous_week": chosen - timedelta(days=7) if chosen - timedelta(days=7) >= earliest else None,
                     "next_week": min(today.date(), chosen + timedelta(days=7)) if review_end < today.date() else None},
            headers=HOME_HEADERS, status_code=422 if date_error else 200,
        )

    @router.get("/training")
    def training(request: Request, period: str = "", sport: str = "",
                 days: Annotated[int, Query(ge=7, le=366)] = 90, report: str = "week",
                 start: str = "", end: str = "", analysis: str = ""):
        report = "month" if report == "month" else "week"
        advanced = analysis == "advanced"
        filters = {"sport": sport, "report": report}
        if period in ("week", "day"):
            filters["period"] = period
        if advanced:
            filters["analysis"] = "advanced"
        window = date_form_window(request, days, start, end, maximum=366, filters=filters)
        if window.get("error"):
            return dashboard(request, "训练趋势", status_code=422, show_period=True, report_window=window,
                             report_ranges=report_date_links(request, None, (7, 28, 90, 365), **filters),
                             report=report, weekly=period == "week", sport=sport, sports=[sport] if sport else [])
        first_day, last_day = window["first"], window["last"]
        weekly = period == "week" or (period != "day" and window["length"] >= 365)
        coverage = store.coverage("workouts")
        first = first_day.isoformat()
        context_start = min(first_day - timedelta(days=84) if advanced else first_day, last_day - timedelta(days=55))
        rows = records(store, "workouts", midnight(context_start), window["end_at"])
        sports = {sport_name(row) for _, row in rows}
        if sport and sport not in sports:
            where, values = workout_filter("source='workouts'", [], sport=sport)
            if store.query(f"SELECT 1 FROM records WHERE {where} LIMIT 1", values):
                sports.add(sport)
            else:
                sport = ""
                window["controls"]["sport"] = ""
                filters["sport"] = ""
        history = [(at, row) for at, row in rows if not sport or sport_name(row) == sport]
        current = [(at, row) for at, row in history if at[:10] >= first]
        series = workout_chart(current, weekly, first_day, last_day, coverage, TZ, extended=True,
                               primary_only=not advanced)
        params = {**window["controls"], **window["bounds"]}
        back = "/training?" + urlencode(params)
        add_review_links(series, sport, back + "#training-charts", last_day)
        totals = grouped_totals(current, first_day, last_day, coverage, monthly=report == "month")
        open_week = request.query_params.get("week_details") or next((item["period"] for item in totals if item["sports"]), "")
        for item in totals:
            item["link"] = activity_link(item["start"], item["end"], sport, back + "#training-reports")
            week_back = "/training?" + urlencode({**params, "week_details": item["period"]}) + "#week-" + item["period"]
            for part in item["sports"]:
                part["link"] = activity_link(item["start"], item["end"], part["name"], week_back)
        report_links = {key: "/training?" + urlencode({**params, "report": key}) + "#training-reports"
                        for key in ("week", "month")}
        acwr = pmc = hr_zones = ef = None
        pmc_summary = zone_summary = ef_summary = None
        if advanced:
            pmc, pmc_summary = pmc_series(history, first_day, last_day)
            hr_zones, zone_summary = hr_zone_distribution(current, weekly, first_day, last_day)
            ef, ef_summary = aerobic_efficiency_series(current, weekly, first_day, last_day, sport=sport)
            acwr = acwr_series(history, first_day, last_day, coverage)
        report_ranges = report_date_links(request, None if start else days, (7, 28, 90, 365), **filters)
        analysis_args = {key: value for key, value in params.items() if key != "analysis"}
        remembered_scopes = {key: str(value) for key, value in params.items()
                             if key in {"sport", "period", "report", "days", "start", "end"} and value != ""}
        if not advanced:
            analysis_args["analysis"] = "advanced"
        range_summary = period_summary(current, midnight(first_day), window["end_at"], coverage)
        block_comparison = period_block_comparison(history, last_day, coverage, block_days=28)
        m_where, m_params = workout_filter("source='workouts'", [], sport=sport)
        milestone_rows = [
            (item["occurred_at"], json.loads(item["payload"]), item["record_key"])
            for item in store.query(
                f"SELECT occurred_at, payload, record_key FROM records WHERE {m_where} ORDER BY occurred_at, record_key",
                m_params,
            )
        ]
        milestones = training_milestones(milestone_rows, sport=sport, return_to=back + "#training-blocks")
        notice = data_notice(
            store, "workouts", midnight(first_day), window["end_at"], covered=range_summary["covered"],
            has_records=current, missing_metric=any(range_summary[key] is None for key in ("km", "minutes")),
            filtered=bool(sport),
        )
        return dashboard(request, "训练趋势", show_period=True, weekly=weekly, report_ranges=report_ranges,
                         report_window=window, charts=series[:3], sport=sport, sports=sorted(sports), days=window["length"],
                         sport_links={name: "/training?" + urlencode({**params, "sport": name}) for name in sports},
                         advanced_charts=[pmc, hr_zones, ef, acwr, *series[3:]] if advanced else [],
                         pmc_summary=pmc_summary, zone_summary=zone_summary, ef_summary=ef_summary,
                         analysis_link="/training?" + urlencode(analysis_args) + "#training-analysis",
                         acwr_days=sum(value is not None for value in acwr["columns"]["ACWR"]) if advanced else 0,
                         report=report, training_totals=totals, report_links=report_links,
                         open_week=open_week, remembered_scopes=remembered_scopes,
                         range_summary=range_summary, range_notice=notice,
                         block_comparison=block_comparison, milestones=milestones,
                         streak=longest_streak(current), training_mix=sport_counts(current))

    @router.get("/activities")
    def workouts(request: Request, start: str = "", end: str = "",
                 page: Annotated[int, Query(ge=1)] = 1, sport: str = "", q: str = "",
                 km: str = "", minutes: str = "", tss: str = "",
                 tag: str = "", gear: str = "",
                 sort: str = "date", order: str = "desc", return_to: str = ""):
        today = datetime.now(TZ).date()
        activity_span = store.query(
            "SELECT min(occurred_at) AS first, max(occurred_at) AS last FROM records WHERE source='workouts'"
        )[0]
        week = today - timedelta(days=today.weekday())
        presets = {str(days): (f"近 {days} 天", today - timedelta(days=days-1), today) for days in (7, 28, 30, 90)}
        presets.update({"week": ("本周", week, today), "last-week": ("上周", week - timedelta(days=7), week - timedelta(days=1)),
                        "month": ("本月", today.replace(day=1), today), "all": ("全部日期", None, None)})
        activity_types = store.query("""
            SELECT DISTINCT coalesce(nullif(json_extract(payload, '$.activityName'), ''), '未标注运动类型') AS sport
            FROM records WHERE source='workouts' ORDER BY sport
        """)
        taxonomy = store.workout_taxonomy()
        tag, gear = tag.strip(), gear.strip()
        search_state = {"sport": sport, "q": q, "km": km, "minutes": minutes, "tss": tss,
                        "tag": tag, "gear": gear, "sort": sort, "order": order}
        review_return = local_return(return_to, "/", "/training", "/sleep-recovery")
        range_filters = {**search_state, "return_to": review_return or ""}
        filters = {"filters": True, "activity_span": activity_span, "activity_types": activity_types,
                   "workout_taxonomy": taxonomy,
                   "search": search_state, "review_return": review_return,
                   "activity_ranges": [(name, "/activities?" + urlencode({**range_filters, "range": key}), False)
                                       for key, (name, _, _) in presets.items()],
                   "search_query": urlencode({key: value for key, value in search_state.items() if value not in ("", None)})}
        start, end = start.strip(), end.strip()
        try:
            first = date.fromisoformat(start.replace("/", "-")) if start else None
            last = date.fromisoformat(end.replace("/", "-")) if end else None
            if last == date.max or (first and last and last < first):
                raise ValueError
        except ValueError:
            return dashboard(request, "运动活动", **filters, start=start, end=end,
                             message="请选择有效的日期（YYYY-MM-DD），结束日期应等于或晚于开始日期。")
        try:
            km, minutes, tss = lower_bound(km, 100000), lower_bound(minutes, 600000), lower_bound(tss, 100000)
        except ValueError:
            return dashboard(request, "运动活动", **filters, start=start, end=end, message="请输入有效的筛选数值。")
        default_range = first is None and last is None and not {"start", "end"}.intersection(request.query_params)
        selected_range = request.query_params.get("range")
        preset = presets.get(selected_range)
        if preset and default_range:
            _, first, last = preset
            default_range = False
        if default_range:
            first = today - timedelta(days=27)
        preset_end = today if default_range else last
        active_label = preset[0] if preset and (first, preset_end) == preset[1:] else next(
            (name for name, begin, finish in presets.values() if (begin, finish) == (first, preset_end)), None)
        filters["activity_ranges"] = [(name, href, name == active_label) for name, href, _ in filters["activity_ranges"]]
        date_scope = {"start": first or "", "end": last or ""}
        if default_range or (preset and (first, preset_end) == preset[1:]):
            date_scope = {"range": "28" if default_range else selected_range}
        activity_view = {**search_state, **date_scope}
        if "range" in date_scope:
            filters["search_query"] += "&" + urlencode(date_scope)
        begin = datetime.combine(first, clock_time.min, TZ) if first else None
        finish = datetime.combine(last + timedelta(days=1), clock_time.min, TZ) if last else None
        count, page, pages, rows, keys, names = workout_page(
            store, begin, finish, page, sport=sport, search=q.strip(), sort=sort, order=order,
            tag=tag, gear=gear,
            minimums={"distance": km * 1000 if km is not None else None,
                      "duration": minutes * 60 if minutes is not None else None, "tss": tss})
        activity_notes = store.workout_notes_map(keys)
        summary = empty_action = None
        if count == 0:
            if sport or q.strip() or tag or gear or any(value is not None for value in (km, minutes, tss)):
                summary, empty_action = "没有符合筛选条件的活动。", (activity_link(first or "", last or ""), "清除活动筛选")
        until = min(finish, datetime.now(TZ)) if finish else datetime.now(TZ)
        notice = None
        if begin or finish or not count:
            notice = data_notice(store, "workouts", begin, until,
                                 covered=bool(begin and covers(store.coverage("workouts"), begin, until)),
                                 has_records=count or summary, missing_metric=any(None in row[2:6] for row in rows))
        if count == 0 and summary is None and notice:
            summary, empty_action = notice
            notice = None
        export_query = urlencode({"source": "workouts", "start": first or "", "end": last or "",
                                  **{key: search_state[key] for key in ("sport", "q", "tag", "gear", "km", "minutes", "tss")}})
        current_page = "/activities?" + urlencode({"start": first or "", "end": last or "", "page": page,
                                                 **activity_view, "return_to": filters["review_return"] or ""})
        filter_values = {"start": first or "", "end": last or "", **search_state,
                         "return_to": filters["review_return"] or ""}
        labels = {"start": "起始", "end": "截止", "sport": "运动类型", "q": "关键词",
                  "tag": "标签", "gear": "装备",
                  "km": "最短距离 km", "minutes": "最短时长 分钟", "tss": "最低 TSS",
                  "sort": "排序", "order": "方向"}
        sort_labels = {"distance": "距离", "duration": "时长", "tss": "TSS", "asc": "从小到大"}
        active_filters = []
        for key, label in labels.items():
            value = filter_values[key]
            if value and value not in {"sort": ("date",), "order": ("desc",)}.get(key, ()):
                cleared = {**filter_values, key: ""}
                if key in ("sort", "order"):
                    cleared.pop(key)
                shown = sort_labels.get(value, value) if key in ("sort", "order") else value
                active_filters.append((label, shown, "/activities?" + urlencode(cleared)))
        details = ["/workout?" + urlencode({"id": key, "return_to": current_page + f"#activity-{index}"})
                   for index, key in enumerate(keys)]
        return dashboard(request, "运动活动", **filters, start=first, end=last, detail_links=details,
                         headings=("北京时间", "运动类型", "距离（km）", "时长（分钟）", "平均心率", "训练效果 PTE"),
                         rows=rows, activity_keys=keys, activity_names=names, activity_notes=activity_notes,
                         result_count=count, page=page, pages=pages,
                         empty_message=summary, empty_action=empty_action, active_filters=active_filters,
                         export_query=export_query, activities_notice=notice,
                         activity_view={key: str(value) for key, value in activity_view.items()})

    @router.get("/workout")
    def workout(request: Request, id: str, return_to: str = ""):
        found = store.query("SELECT occurred_at, payload FROM records WHERE source='workouts' AND record_key=?", (id,))
        if not found:
            raise HTTPException(404, "找不到该活动。")
        row = json.loads(found[0]["payload"])
        detail = summary(row)
        labels = {"avgTemperature": "平均温度", "humidity": "湿度", "windSpeed": "风速",
                  "windDirection": "风向", "feeling": "主观感受"}
        featured = {"avgSpeed", "ascent", "descent", "avgCadence", "maxCadence",
                    "avgPower", "pte", "peakEpoc", "recoveryTime", "zones"}
        optional = {labels.get(key, key): value for key, value in detail.items()
                    if key not in featured and value is not None}
        back = local_return(return_to, "/activities", "/compare", "/sleep-recovery", "/")
        detail_url = "/workout?" + urlencode({"id": id, "return_to": back or ""})
        compare_url = "/compare?" + urlencode({"first": id, "sport": sport_name(row), "return_to": detail_url})
        recommended_url = None
        stamp = found[0]["occurred_at"]
        if stamp:
            where, params = workout_filter("source='workouts' AND occurred_at<?", [stamp], sport=sport_name(row))
            distance = workout_value(row, "distance")
            ordering = "occurred_at DESC, record_key DESC"
            if distance and distance > 0:
                metric = workout_sql("distance")
                ordering = f"CASE WHEN {metric} BETWEEN ? AND ? THEN 0 ELSE 1 END, " + ordering
                params.extend((distance * .9, distance * 1.1))
            matches = store.query(f"SELECT record_key FROM records WHERE {where} ORDER BY {ordering} LIMIT 1", params)
            if matches:
                recommended_url = "/compare?" + urlencode({"first": matches[0]["record_key"], "second": id,
                                                           "sport": sport_name(row), "return_to": detail_url})
        peer_baseline = None
        if stamp:
            try:
                peer_begin = (datetime.fromisoformat(stamp) - timedelta(days=90)).isoformat()
            except ValueError:
                peer_begin = None
            if peer_begin:
                p_where, p_params = workout_filter(
                    "source='workouts' AND record_key!=? AND occurred_at>=? AND occurred_at<=?",
                    [id, peer_begin, stamp], sport=sport_name(row),
                )
                peer_rows = [
                    (item["occurred_at"], json.loads(item["payload"]))
                    for item in store.query(f"SELECT occurred_at, payload FROM records WHERE {p_where}", p_params)
                ]
                peer_baseline = workout_peer_baseline(row, peer_rows)
        metrics = workout_metrics(row)
        key_labels = ("距离（km）", "时长（分钟）", "平均配速（min/km）", "平均速度（km/h）", "平均心率（bpm）", "TSS")
        return dashboard(request, row.get("workoutName") or sport_name(row), workout=row, workout_id=id,
                         workout_at=found[0]["occurred_at"],
                         workout_note=store.workout_note(id),
                         workout_taxonomy=store.workout_taxonomy(),
                         peer_baseline=peer_baseline,
                         note_saved=request.query_params.get("saved") == "1",
                         metrics={key: metrics[key] for key in key_labels if key in metrics},
                         extra_metrics={key: value for key, value in metrics.items() if key not in key_labels},
                         workout_return=back, compare_url=compare_url, recommended_url=recommended_url,
                         charts=intensity_charts(row), optional_metrics=optional)

    @router.post("/workout/notes")
    def save_workout_notes(key: Annotated[str, Form()], tags: Annotated[str, Form()] = "",
                           gear: Annotated[str, Form()] = "", rpe: Annotated[str, Form()] = "",
                           note: Annotated[str, Form()] = "", return_to: Annotated[str, Form()] = ""):
        found = store.query("SELECT 1 FROM records WHERE source='workouts' AND record_key=? LIMIT 1", (key,))
        if not found:
            raise HTTPException(404, "找不到该活动。")
        try:
            store.save_workout_note(key, tags=tags, gear=gear, rpe=rpe.strip() or None, note=note,
                                    updated_at=datetime.now(TZ).isoformat(timespec="seconds"))
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        back = local_return(return_to, "/activities", "/compare", "/sleep-recovery", "/")
        params = {"id": key, "saved": "1"}
        if back:
            params["return_to"] = back
        return RedirectResponse("/workout?" + urlencode(params) + "#workout-notes", 303, headers=NO_CACHE)

    @router.get("/sleep-recovery")
    def sleep_recovery(request: Request, days: Annotated[int, Query(ge=7, le=90)] = 28,
                       start: str = "", end: str = "", review_day: str = "", return_to: str = ""):
        home_review = local_return(return_to, "/")
        filters = {"return_to": home_review} if home_review else {}
        window = date_form_window(request, days, start, end, maximum=90, filters=filters)
        if window.get("error"):
            return dashboard(request, "睡眠与恢复", status_code=422, wellness_days=days, report_window=window,
                             home_review=home_review, report_ranges=report_date_links(request, None, (7, 28, 90), **filters))
        span = dates(window["first"], window["last"])
        try:
            day = date.fromisoformat(review_day) if review_day else span[-1]
            if not span[0] <= day <= span[-1]:
                raise ValueError
            review_error = False
        except ValueError:
            day, review_error = span[-1], True
        review_args = {**window["controls"], **window["bounds"]}
        day_links = {
            item.isoformat(): "/sleep-recovery?" + urlencode({**review_args, "review_day": item}) + "#wellness-review"
            for item in span
        }
        day_key = day.isoformat()
        review_link = day_links[day_key]
        preferences = config.read()
        fields = preferences.get("wellness_fields", {})
        unit = preferences.get("sleep_stage_unit", "seconds")
        sleep_query_end = (window["end_at"] if span[-1] >= window["today"]
                           else midnight(span[-1] + timedelta(days=2)))
        sleep = records(store, "sleep", midnight(span[0] - timedelta(days=1)), sleep_query_end)
        recovery = records(store, "recovery", midnight(span[0]), window["end_at"])
        training = records(store, "workouts", midnight(span[0] - timedelta(days=1)), window["end_at"])
        training_coverage = store.coverage("workouts")
        charts, sleep_rows, count, latest_metrics = wellness(
            sleep, recovery, training, span, fields, unit, training_coverage=training_coverage)
        span_labels = {item.isoformat() for item in span}
        span_sessions = [item for item in sleep_sessions(sleep, fields) if item["day"] in span_labels]
        review_sleep_breakdown = sleep_day_breakdown(span_sessions, day_key)
        sleep_kind_summary = sleep_range_breakdown(span_sessions)
        sleep_chart = charts[0]
        sleep_hours = sleep_chart["columns"]["时长"][(day - span[0]).days]
        night = [row for row in sleep_rows if row[0] == day_key]
        sleep_begin = midnight(day) - timedelta(hours=6)
        sleep_end = min(window["end_at"], midnight(day + timedelta(days=1)))
        sleep_notice = data_notice(
            store, "sleep", sleep_begin, sleep_end,
            covered=covers(store.coverage("sleep"), sleep_begin, sleep_end),
            has_records=night, missing_metric=sleep_hours is None,
        )
        review_training = []
        for label, activity_day in (("前一天训练", day - timedelta(days=1)), ("当天活动", day)):
            begin = midnight(activity_day)
            end_at = min(window["end_at"], midnight(activity_day + timedelta(days=1)))
            entries = [(at, row) for at, row in training if at[:10] == activity_day.isoformat()]
            totals = period_summary(entries, begin, end_at, training_coverage)
            items = review_activities(store, begin, end_at, review_link, limit=5) if entries else []
            notice = data_notice(
                store, "workouts", begin, end_at, covered=totals["covered"], has_records=entries,
                missing_metric=any(totals[key] is None for key in ("km", "minutes")),
            )
            review_training.append({"label": label, "date": activity_day, "totals": totals, "notice": notice,
                                    "activities": items, "link": activity_link(activity_day, activity_day, return_to=review_link)})
        recovery_chart = next(chart for chart in charts if chart["group"] == "recovery")
        for chart in (sleep_chart, recovery_chart):
            chart["links"] = [day_links[value] for value in chart["labels"]]
        first = span[0].isoformat()
        latest_balance = next(((at, round(value * 100, 2)) for at, row in reversed(recovery)
                               if (value := numeric(row["entryData"].get("Balance"))) is not None
                               and 0 <= value <= 1), None)
        metric_states = []
        readings = {item[0]: item for item in latest_metrics}
        for key, name, title in (("hrv", "HRV", "HRV（ms）"), ("resting_hr", "静息心率", "静息心率（bpm）")):
            if title not in readings:
                message = "所选时段没有可识别的有效读数"
            else:
                graph = next(item for item in charts if item["title"] == title)
                baseline = graph["columns"]["14 日个人基线"]
                reading_day = readings[title][2][:10]
                message = "基线样本不足" if baseline[graph["labels"].index(reading_day)] is None else ""
            metric_states.append((name, readings.get(title), message))
        groups = [(key, title, [item for item in charts if item["group"] == key])
                  for key, title in (("sleep", "睡眠"), ("recovery", "恢复"), ("metrics", "HRV 与静息心率"))]
        report_ranges = report_date_links(request, None if start else days, (7, 28, 90), **filters)
        notices = []
        for source, has_records, has_metric in (("sleep", sleep_rows, count), ("recovery", recovery, latest_balance)):
            begin = midnight(span[0]) - timedelta(hours=6) if source == "sleep" else midnight(span[0])
            end = window["end_at"]
            if not has_metric:
                notices.append(data_notice(store, source, begin, end,
                    covered=covers(store.coverage(source), begin, end), has_records=has_records, missing_metric=True))
        return dashboard(request, "睡眠与恢复", charts=charts, wellness_groups=groups, report_ranges=report_ranges,
                         report_window=window, wellness_days=len(span), sleep_rows=sleep_rows,
                         sleep_kind_summary=sleep_kind_summary, metric_states=metric_states,
                         latest_balance=latest_balance, recovery_days=len({at[:10] for at, _ in recovery}),
                         recovery_latest=recovery[-1][0][:10] if recovery else None,
                         sleep_count=count,
                         sleep_samples=sum(resolved_sleep_day(at, row, fields) in span_labels for at, row in sleep),
                         latest_sleep=next(
                             ((label, hours) for label, hours in zip(
                                 reversed(sleep_chart["labels"]), reversed(sleep_chart["columns"]["时长"]))
                              if hours is not None),
                             None,
                         ),
                         wellness_notices=notices, review_day=day, review_args=review_args, review_error=review_error,
                         home_review=home_review,
                         review_training=review_training, review_sleep=sleep_hours,
                         review_sleep_breakdown=review_sleep_breakdown, review_sleep_notice=sleep_notice,
                         previous_review=day_links.get((day - timedelta(days=1)).isoformat()),
                         next_review=day_links.get((day + timedelta(days=1)).isoformat()),
                         status_code=422 if review_error else 200)

    @router.get("/daily-activity")
    def daily_activity(request: Request, source: str = "", period: str = "day",
                       days: Annotated[int, Query(ge=7, le=366)] = 28, start: str = "", end: str = ""):
        preferences = config.read()
        goal = preferences.get("step_goal")
        period = period if period in ("day", "week", "month") else "day"
        providers = store.daily_providers()
        preferred = source if "source" in request.query_params else preferences.get("primary_source")
        selected_source = preferred if preferred in providers else ""
        filters = {"period": period, "source": selected_source}
        window = date_form_window(request, days, start, end, maximum=366, filters=filters)
        if window.get("error"):
            return dashboard(request, "日常活动", status_code=422, daily_stats=None, providers=providers,
                             report_window=window, report_ranges=report_date_links(request, None, (7, 28, 90, 365), **filters),
                             daily_period=period, daily_source=selected_source)
        charts, _, selected, metrics = daily_report(
            records(store, "daily_activity", midnight(window["first"]), window["end_at"]),
            dates(window["first"], window["last"]), selected_source, goal, period)
        report_ranges = report_date_links(request, None if start else days, (7, 28, 90, 365), **filters)
        return dashboard(request, "日常活动", charts=charts, daily_stats=metrics, providers=providers,
                         report_ranges=report_ranges, report_window=window,
                         provider=selected, daily_period=period, step_goal=goal,
                         daily_source=selected_source,
                         daily_saved={"source": "已保存常用来源。", "goal": "已保存每日步数目标。"}
                         .get(request.query_params.get("saved")))

    @router.post("/daily-activity/preferences")
    async def daily_preferences(request: Request, action: Annotated[str, Form()], days: Annotated[int, Form(ge=7, le=366)] = 28,
                                period: Annotated[str, Form()] = "day", source: Annotated[str, Form()] = "",
                                step_goal: Annotated[str, Form()] = "", chart_view: Annotated[str, Form()] = "",
                                start: Annotated[str, Form()] = "", end: Annotated[str, Form()] = ""):
        if period not in ("day", "week", "month") or source and source not in store.daily_providers():
            raise HTTPException(422, "请选择有效的日常活动时间范围或数据来源。")
        window = date_form_window(request, days, start, end, maximum=366, filters={})
        if window.get("error"):
            params = {"days": days, "period": period, "source": source, "start": start, "end": end}
            if chart_view == "table":
                params["chart_view"] = "table"
            return RedirectResponse("/daily-activity?" + urlencode(params), status_code=303, headers=NO_CACHE)
        if action == "source":
            changes = {"primary_source": source}
        elif action == "goal":
            try:
                goal = int(step_goal) if step_goal.strip() else None
                if goal is not None and not 1 <= goal <= 1000000:
                    raise ValueError
            except ValueError as exc:
                raise HTTPException(422, "请填写 1 至 1000000 步，或留空清除目标。") from exc
            changes = {"step_goal": goal}
        else:
            raise HTTPException(422, "未知的偏好操作。")
        await asyncio.to_thread(config.update, changes)
        params = {**window["bounds"], "period": period, "source": source, "saved": action}
        if chart_view == "table":
            params["chart_view"] = "table"
        query = urlencode(params)
        return RedirectResponse("/daily-activity?" + query, status_code=303, headers=NO_CACHE)

    return router
