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
