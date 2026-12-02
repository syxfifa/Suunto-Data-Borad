"""Resolve optional metrics from keys present in one local entryData object."""

from functools import lru_cache


STAGE_MINUTE_DIVISORS = {"seconds": 60, "minutes": 1, "ms": 60000}
TIME_UNITS = {"s": "seconds", "sec": "seconds", "seconds": "seconds",
              "min": "minutes", "minutes": "minutes", "ms": "ms", "milliseconds": "ms"}


def _aliases():
    aliases = {}
    names = {
        "bedtime": ("bedtime", "sleepstart", "sleepstarttime", "sleepstartdatetime"),
        "wake": ("waketime", "wakeuptime", "sleepend", "sleependtime", "sleependdatetime"),
        "sleep_kind": ("sleeptype", "sleepkind", "sleepcategory"),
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
    if metric == "sleep_kind" and type(value) not in (str, int):
        return None, None
    return value, unit
