"""Resolve optional metrics from keys present in one local entryData object."""

from functools import lru_cache


STAGE_MINUTE_DIVISORS = {"seconds": 60, "minutes": 1, "ms": 60000}
TIME_UNITS = {"s": "seconds", "sec": "seconds", "seconds": "seconds",
              "min": "minutes", "minutes": "minutes", "ms": "ms", "milliseconds": "ms"}
NAP_TOKENS = frozenset({"nap", "naps", "day_nap", "daytime_nap", "short_sleep", "siesta", "午睡", "小睡"})
NIGHT_TOKENS = frozenset({
    "night", "nights", "night_sleep", "nightsleep", "main", "main_sleep",
    "primary", "primary_sleep", "core", "normal", "regular", "晚睡", "夜间", "夜间睡眠",
})


def _aliases():
    aliases = {}
    names = {
        "bedtime": (
            "bedtime", "bedtimestart", "bedtimestarttime", "bedtimestartdatetime",
            "sleepstart", "sleepstarttime", "sleepstartdatetime",
        ),
        "wake": (
            "waketime", "wakeuptime", "wakeup", "wakeupdatetime",
            "bedtimeend", "bedtimeendtime", "bedtimeenddatetime",
            "sleepend", "sleependtime", "sleependdatetime",
        ),
        "sleep_kind": ("sleeptype", "sleepkind", "sleepcategory"),
        "is_nap": ("isnap",),
        "quality": ("sleepquality", "sleepqualityscore"),
        "hrv": ("hrvms", "hrvmilliseconds", "heartratevariabilityms"),
        "resting_hr": ("restinghrbpm", "restingheartratebpm"),
    }
    for metric, keys in names.items():
        for key in keys:
            aliases[key] = (metric, None)
    for key in ("hrv", "heartratevariability"):
        aliases[key] = ("hrv", "from_record")
    for key in ("restinghr", "restingheartrate"):
        aliases[key] = ("resting_hr", "from_record")
    for metric in ("deep", "light", "rem"):
        for stem in (metric, metric + "sleep", metric + "sleepduration", metric + "sleeptime", metric + "duration"):
            aliases[stem] = (metric, "from_record")
            for unit, suffixes in (("seconds", ("seconds", "sec", "s")), ("minutes", ("minutes", "min")),
                                   ("ms", ("milliseconds", "ms"))):
                for suffix in suffixes:
                    aliases[stem + suffix] = (metric, unit)
    return aliases


_ALIASES = _aliases()


@lru_cache(maxsize=512)
def _matches(keys):
    found = {}
    for name in keys:
        normalized = name.casefold().replace("_", "").replace("-", "")
        match = _ALIASES.get(normalized)
        if match:
            metric, unit = match
            # Two plausible source fields in the same row are ambiguous.
            found[metric] = (None, None) if metric in found else (name, unit)
    units = {k.casefold().replace("_", "").replace("-", ""): k for k in keys if k.casefold().endswith("unit")}
    return found, units


def reading(data, metric, overrides, stage_unit="seconds"):
    explicit = overrides.get(metric)
    if explicit:
        return data.get(explicit), stage_unit
    matches, units = _matches(tuple(data))
    field, unit = matches.get(metric, (None, None))
    if field is None or field in overrides.values():
        return None, None
    if unit == "from_record":
        sibling = field.casefold().replace("_", "").replace("-", "") + "unit"
        label = data.get(units.get(sibling))
        if not isinstance(label, str):
            return None, None
        label = label.strip().casefold()
        unit = TIME_UNITS.get(label)
        if metric == "resting_hr":
            return (data[field], "bpm") if label == "bpm" else (None, None)
        if unit is None or metric == "hrv" and unit != "ms":
            return None, None
    value = data[field]
    if metric in ("bedtime", "wake") and (not isinstance(value, str) or len(value) < 16):
        return None, None
    if metric == "sleep_kind" and not isinstance(value, (str, int)):
        return None, None
    if metric == "is_nap" and not isinstance(value, (bool, int, str)):
        return None, None
    return value, unit


def _classify_nap_flag(value):
    if isinstance(value, bool):
        return "nap" if value else "night"
    if type(value) is int and value in (0, 1):
        return "nap" if value == 1 else "night"
    if isinstance(value, str):
        token = value.strip().casefold()
        if token in ("true", "1"):
            return "nap"
        if token in ("false", "0"):
            return "night"
    return None


def _classify_sleep_type(value):
    if isinstance(value, bool):
        return "nap" if value else "night"
    if isinstance(value, str):
        token = value.strip().casefold().replace("-", "_").replace(" ", "_")
        if token in NAP_TOKENS:
            return "nap"
        if token in NIGHT_TOKENS:
            return "night"
    return None


def sleep_category(data, overrides):
    """Classify sleep strictly from native Suunto fields without time/duration guessing."""
    if overrides.get("sleep_kind"):
        raw = reading(data, "sleep_kind", overrides)[0]
        field_norm = overrides["sleep_kind"].casefold().replace("_", "").replace("-", "")
        kind = _classify_nap_flag(raw) if "nap" in field_norm else _classify_sleep_type(raw)
        if kind == "nap":
            return "nap", "午睡"
        if kind == "night":
            return "night", "晚睡"
        if isinstance(raw, str):
            raw = raw.strip() or None
        elif type(raw) is not int:
            raw = None
        return None, raw

    raw_nap = reading(data, "is_nap", overrides)[0]
    raw_type = reading(data, "sleep_kind", overrides)[0]
    nap_kind = _classify_nap_flag(raw_nap)
    type_kind = _classify_sleep_type(raw_type)
    if nap_kind and type_kind and nap_kind != type_kind:
        return None, None
    kind = nap_kind or type_kind
    if kind == "nap":
        return "nap", "午睡"
    if kind == "night":
        return "night", "晚睡"
    if isinstance(raw_type, str):
        raw_type = raw_type.strip() or None
    elif type(raw_type) is not int:
        raw_type = None
    return None, raw_type


METRIC_LABELS = {
    "bedtime": "入睡时间", "wake": "醒来时间", "sleep_kind": "睡眠类别", "is_nap": "午睡标记",
    "deep": "深睡时长", "light": "浅睡时长", "rem": "REM 时长", "quality": "睡眠质量",
    "hrv": "HRV（ms）", "resting_hr": "静息心率（bpm）",
}


def inspect_entry_fields(source, sample_row, overrides, stage_unit="seconds"):
    """Inspect keys in one observed sleep/recovery entryData without exposing private values."""
    data = sample_row.get("entryData") if isinstance(sample_row, dict) else None
    if not isinstance(data, dict):
        return []
    matches, units = _matches(tuple(data))
    override_by_field = {field: metric for metric, field in (overrides or {}).items() if field}
    rows = []
    for key in sorted(data):
        val = data[key]
        kind = "bool" if isinstance(val, bool) else type(val).__name__
        norm = key.casefold().replace("_", "").replace("-", "")
        if key in override_by_field:
            metric = override_by_field[key]
            status = f"已匹配（手动映射 → {METRIC_LABELS.get(metric, metric)}）"
        elif key in ("Duration", "Balance", "StressState", "SleepId"):
            status = "内置核心字段"
        elif norm in _ALIASES:
            metric, unit = _ALIASES[norm]
            matched_field, _ = matches.get(metric, (None, None))
            if matched_field is None:
                status = f"已跳过（{METRIC_LABELS.get(metric, metric)} 存在同名歧义字段）"
            elif unit == "from_record":
                resolved_val, resolved_unit = reading(data, metric, overrides or {}, stage_unit)
                if resolved_val is None:
                    status = f"已跳过（命中 {METRIC_LABELS.get(metric, metric)}，但缺少明确单位字段）"
                else:
                    status = f"已识别 → {METRIC_LABELS.get(metric, metric)}（单位 {resolved_unit or '原值'}）"
            else:
                status = f"已识别 → {METRIC_LABELS.get(metric, metric)}"
        else:
            status = "未映射（原样保留）"
        rows.append({"key": key, "type": kind, "status": status})
    return rows
