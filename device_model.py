"""Create and update the dictionaries representing units, lines, and global state."""

from coolautomation.brand_rules import FAN_SPEEDS, lock_options  # Shared brand/capability rules.

BASE_STATE_KEYS = (  # State fields supplied for every indoor unit by the ls+ command.
    "power",
    "set_temp",
    "room_temp",
    "mode",
    "error",
    "filter",
    "demand",
)


def line_of(uid):
    """Get the line portion of a unit identifier.

    Args:
        uid: Unit ID, for example "L1.101".

    Returns:
        Line name, for example "L1".
    """
    return uid.split(".")[0]  # Text before the period identifies the line.


def lock_summary(raw):
    """Translate raw lock flags into a readable summary.

    Args:
        raw: Reply such as "-o -m -t" or "+".

    Returns:
        "Unlocked", "Locked", or "Partial".
    """
    tokens = raw.split()  # Split the raw flags into individual lock states.
    locked = [token for token in tokens if token.startswith("+")]  # "+" means that flag is locked.
    if not locked:  # No positive flags means none of the options is locked.
        return "Unlocked"  # Report the simple no-lock state.
    return "Locked" if len(locked) == len(tokens) else "Partial"  # Compare all versus some.


def build_unit_entry(row, brand, swing_value=None, lock_raw=None):
    """Create the stored object for one discovered indoor unit.

    Args:
        row: Parsed fields from one ls+ line.
        brand: Description of the unit's line brand.
        swing_value: Current swing value, or None when unsupported.
        lock_raw: Raw lock response, or None when unsupported.

    Returns:
        Dictionary containing unit identity, available controls, and state.
    """
    state = {key: row[key] for key in BASE_STATE_KEYS}  # Copy the required state fields.
    controls = ["power", "mode", "temperature"]  # Every unit supports these basic controls.
    if row["fan"] in FAN_SPEEDS:  # Only advertise fan control for recognized fan values.
        state["fan"] = row["fan"]  # Store the current fan value.
        controls.append("fan_speed")  # Let the UI know fan speed can be changed.
    if swing_value is not None:  # A non-None probe result means swing is supported.
        state["swing"] = swing_value  # Store its current swing position/mode.
        controls.append("swing")  # Advertise swing control.
    if lock_raw is not None:  # A raw lock reply means lock is supported.
        state["lock"] = lock_summary(lock_raw)  # Store a readable lock summary.
        state["lock_raw"] = lock_raw  # Preserve raw flags for exact device state.
        controls.append("lock")  # Advertise lock control.
    state["online"] = True  # A unit found during discovery is currently online.
    entry = {  # Assemble identity, capabilities, and state into one unit object.
        "uid": row["uid"],  # Keep the device's unique unit identifier.
        "line": line_of(row["uid"]),  # Link this unit to its HVAC line.
        "brand": brand,  # Keep the line brand for UI or control decisions.
        "controls": controls,  # Tell callers which control operations are available.
        "state": state,  # Store current values in a nested dictionary.
    }
    if lock_raw is not None:  # Only lock-capable units should have lock options.
        entry["lock_options"] = lock_options(brand)  # Store brand-specific choices.
    return entry  # Return the completed unit object.


def apply_ls_row(entry, row):
    """Copy the regular state fields from a fresh ls+ row into an existing unit.

    Args:
        entry: Existing stored unit dictionary.
        row: Newly parsed state row for that same unit.

    Returns:
        None. Mutates entry in place.
    """
    state = entry["state"]  # Short name for the existing nested state dictionary.
    for key in BASE_STATE_KEYS:  # Update every common field.
        state[key] = row[key]  # Replace stale value with the new device value.
    if "fan" in state:  # Preserve optional capabilities discovered earlier.
        state["fan"] = row["fan"]  # Update fan only for a unit that has fan state.
    state["online"] = True  # A row from this poll proves the unit is responding.


def mark_offline(entry):
    """Mark a known unit offline without deleting its last reported state."""
    entry["state"]["online"] = False  # Keep values for display but indicate no recent reply.


def apply_swing(entry, value):
    """Update swing state only when this unit supports swing."""
    if "swing" in entry["state"]:  # Capability is represented by the swing state key.
        entry["state"]["swing"] = value  # Replace the previously reported swing value.


def apply_lock(entry, raw):
    """Update readable and raw lock state only for lock-capable units."""
    if "lock" in entry["state"]:  # Capability is represented by the lock state key.
        entry["state"]["lock"] = lock_summary(raw)  # Update summary for display.
        entry["state"]["lock_raw"] = raw  # Keep the full device reply as well.


def _values(states, key):
    """Collect a state field from dictionaries that contain it."""
    return [state[key] for state in states if key in state]  # Skip units lacking optional data.


def _common_or_mixed(values):
    """Return one shared value or "Mixed" if values differ."""
    first = values[0]  # Use the first unit as the candidate common value.
    return first if all(value == first for value in values) else "Mixed"  # Compare the rest.


def _average(values):
    """Calculate the arithmetic average to one decimal place."""
    return round(sum(values) / len(values), 1)  # Sum values, divide by count, round.


def build_line_entry(units):
    """Summarize state for all units on one line.

    Args:
        units: List of unit dictionaries assigned to the same line.

    Returns:
        Dictionary of combined line-level values.
    """
    online = [unit for unit in units if unit["state"].get("online", True)]  # Prefer live values.
    states = [unit["state"] for unit in (online or units)]  # If all are offline, use last values.
    line = {  # Build fields that every unit is expected to provide.
        "power": "ON" if any(s["power"] == "ON" for s in states) else "OFF",  # Any ON means ON.
        "set_temp": _common_or_mixed(_values(states, "set_temp")),  # Mixed if setpoints differ.
        "room_temp": _average(_values(states, "room_temp")),  # Average the room temperatures.
        "mode": _common_or_mixed(_values(states, "mode")),  # Mixed if modes differ.
        "error": "OK" if all(s["error"] == "OK" for s in states) else "Error",  # Combine errors.
    }
    for key in ("fan", "swing", "lock"):  # These state values may not exist on every unit.
        values = _values(states, key)  # Collect only units which have the optional field.
        if values:  # Do not add a line field when no unit supports it.
            line[key] = _common_or_mixed(values)  # Report a common or mixed value.
    return line  # Return the combined line summary.


def rebuild_derived(data):
    """Recalculate line summaries and global power from unit state.

    Args:
        data: Main JsonStore dictionary; must contain a `units` dictionary.

    Returns:
        None. Updates `data["line"]` and `data["Globalpower"]` in place.
    """
    by_line = {}  # Group discovered unit entries under their line names.
    for entry in data["units"].values():  # Inspect every stored unit.
        by_line.setdefault(entry["line"], []).append(entry)  # Create group if needed, then add.
    data["line"] = {  # Build one summary per line in sorted line-name order.
        name: build_line_entry(units) for name, units in sorted(by_line.items())
    }
    any_on = any(  # Check whether at least one unit is powered on.
        unit["state"]["power"] == "ON" for unit in data["units"].values()
    )
    data["Globalpower"] = "ON" if any_on else "OFF"  # Store the aggregate power state.
