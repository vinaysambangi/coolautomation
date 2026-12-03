"""Builds and updates the unit and line objects that live in the JSON file."""
from coolautomation.brand_rules import FAN_SPEEDS, lock_options

BASE_STATE_KEYS = ("power", "set_temp", "room_temp", "mode", "error", "filter", "demand")


def line_of(uid):
    """'L1.101' -> 'L1'"""
    return uid.split(".")[0]


def lock_summary(raw):
    """Raw `lock` reply ('-o -m -t', '+', ...) -> 'Locked' / 'Unlocked' / 'Partial'."""
    tokens = raw.split()
    locked = [token for token in tokens if token.startswith("+")]
    if not locked:
        return "Unlocked"
    return "Locked" if len(locked) == len(tokens) else "Partial"


# --------------------------------------------------------------- unit level
def build_unit_entry(row, brand, swing_value=None, lock_raw=None):
    """Create one unit object. Optional keys exist only if the unit supports them."""
    state = {key: row[key] for key in BASE_STATE_KEYS}
    controls = ["power", "mode", "temperature"]          # temperature = +1 / -1 buttons

    if row["fan"] in FAN_SPEEDS:
        state["fan"] = row["fan"]
        controls.append("fan_speed")
    if swing_value is not None:
        state["swing"] = swing_value
        controls.append("swing")
    if lock_raw is not None:
        state["lock"] = lock_summary(lock_raw)
        state["lock_raw"] = lock_raw
        controls.append("lock")
    state["online"] = True

    entry = {"uid": row["uid"], "line": line_of(row["uid"]), "brand": brand,
             "controls": controls, "state": state}
    if lock_raw is not None:
        entry["lock_options"] = lock_options(brand)
    return entry


def apply_ls_row(entry, row):
    state = entry["state"]
    for key in BASE_STATE_KEYS:
        state[key] = row[key]
    if "fan" in state:
        state["fan"] = row["fan"]
    state["online"] = True


def mark_offline(entry):
    entry["state"]["online"] = False


def apply_swing(entry, value):
    if "swing" in entry["state"]:
        entry["state"]["swing"] = value


def apply_lock(entry, raw):
    if "lock" in entry["state"]:
        entry["state"]["lock"] = lock_summary(raw)
        entry["state"]["lock_raw"] = raw


# --------------------------------------------------------------- line level
def _values(states, key):
    return [state[key] for state in states if key in state]


def _common_or_mixed(values):
    first = values[0]
    return first if all(value == first for value in values) else "Mixed"


def _average(values):
    return round(sum(values) / len(values), 1)


def build_line_entry(units):
    """Summarise all units of one line. Optional keys only if some unit has them."""
    online = [unit for unit in units if unit["state"].get("online", True)]
    states = [unit["state"] for unit in (online or units)]

    line = {
        "power": "ON" if any(s["power"] == "ON" for s in states) else "OFF",
        "set_temp": _common_or_mixed(_values(states, "set_temp")),
        "room_temp": _average(_values(states, "room_temp")),
        "mode": _common_or_mixed(_values(states, "mode")),
        "error": "OK" if all(s["error"] == "OK" for s in states) else "Error",
    }
    for key in ("fan", "swing", "lock"):
        values = _values(states, key)
        if values:
            line[key] = _common_or_mixed(values)
    return line


def rebuild_derived(data):
    """Recompute the `line` objects and `Globalpower` from the `units`."""
    by_line = {}
    for entry in data["units"].values():
        by_line.setdefault(entry["line"], []).append(entry)
    data["line"] = {name: build_line_entry(units) for name, units in sorted(by_line.items())}
    any_on = any(unit["state"]["power"] == "ON" for unit in data["units"].values())
    data["Globalpower"] = "ON" if any_on else "OFF"