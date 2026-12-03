"""Changes to the JSON that follow a successful control command."""
from coolautomation.brand_rules import temp_limits
from coolautomation.device_model import apply_lock, apply_swing, rebuild_derived


def _change(store, uids, change):
    """Run change(entry) for each unit, then recompute the line objects and save."""
    with store.lock:
        units = store.data["units"]
        for uid in uids:
            entry = units.get(uid)
            if entry is not None:
                change(entry)
        rebuild_derived(store.data)
        store.save()


def set_power(store, uids, value):
    def change(entry):
        entry["state"]["power"] = value
    _change(store, uids, change)


def set_mode(store, uids, value):
    def change(entry):
        entry["state"]["mode"] = value
    _change(store, uids, change)


def set_fan(store, uids, value):
    def change(entry):
        if "fan" in entry["state"]:
            entry["state"]["fan"] = value
    _change(store, uids, change)


def set_temp(store, uids, value):
    def change(entry):
        entry["state"]["set_temp"] = value
    _change(store, uids, change)


def shift_temp(store, uids, delta):
    def change(entry):
        low, high = temp_limits(store.data.get("temp_scale", "C"))
        state = entry["state"]
        state["set_temp"] = max(low, min(high, state["set_temp"] + delta))
    _change(store, uids, change)


def set_swing(store, uids, value):
    def change(entry):
        apply_swing(entry, value)
    _change(store, uids, change)


def set_lock(store, uid, raw):
    def change(entry):
        apply_lock(entry, raw)
    _change(store, [uid], change)