"""'Get Devices' flow: set -> line -> ls+ -> swing / lock probes -> JSON.

Call get_devices(store) from the button handler.
"""
import logging

from coolautomation.brand_rules import supports_lock, supports_swing
from coolautomation.device_model import build_unit_entry, line_of, rebuild_derived
from coolautomation.protocol import (
    CommandError,
    CoolMasterClient,
    parse_deg,
    parse_first_value,
    parse_line_types,
    parse_ls,
)

log = logging.getLogger(__name__)


# --------------------------------------------------------- the three commands
def read_temp_scale(client):
    """Send `set`, return 'C' or 'F' (None if the device did not print it)."""
    return parse_deg(client.send("set"))


def read_line_brands(client):
    """Send `line`, return {'L1': 'SA', 'L3': 'Unused', ...}"""
    return parse_line_types(client.send("line"))


def read_unit_rows(client):
    """Send `ls+` (includes hidden units), return {uid: row}"""
    return parse_ls(client.send("ls+"))


# ------------------------------------------------------------ capability probes
def probe_swing(client, uid, brand):
    """Return the swing status (e.g. 'h') if the unit has louver control, else None."""
    if not supports_swing(brand):
        return None
    try:
        value = parse_first_value(client.send(f"query {uid} s"))
    except CommandError as exc:
        log.info("%s: swing not supported (%s)", uid, exc.reply)
        return None
    return None if value in (None, "0") else value      # 0 = no louver control


def probe_lock(client, uid, brand):
    """Return the raw lock status (e.g. '-o -m -t') if the unit supports lock, else None."""
    if not supports_lock(brand):
        return None
    try:
        return parse_first_value(client.send(f"lock {uid}"))
    except CommandError as exc:
        log.info("%s: lock not supported (%s)", uid, exc.reply)
        return None


# ------------------------------------------------------------------- assembly
def build_units(client, rows, brands):
    """Create the unit object for every row returned by ls+."""
    units = {}
    for uid, row in rows.items():
        brand = brands.get(line_of(uid), "")
        units[uid] = build_unit_entry(
            row, brand,
            swing_value=probe_swing(client, uid, brand),
            lock_raw=probe_lock(client, uid, brand),
        )
    return units


def resolve_scale(scale, rows, fallback):
    """Prefer the `set` value, then the C/F suffix of ls+, then the old value."""
    if scale:
        return scale
    for row in rows.values():
        return row["scale"]
    return fallback


def save_devices(store, scale, brands, units, rows):
    with store.lock:
        data = store.data
        data["temp_scale"] = resolve_scale(scale, rows, data.get("temp_scale", "C"))
        data["lines"] = brands
        data["units"] = units
        rebuild_derived(data)
        store.save()


def open_temporary_client(store):
    ip, port = store.endpoint()
    if not ip:
        raise ValueError("Set the device IP in the JSON ('ip') first")
    client = CoolMasterClient(ip, port)
    client.connect()
    return client


def get_devices(store, client=None):
    """Run the full discovery and update the JSON. Returns a copy of the new JSON.

    Pass manager.get_client() to send the commands through the request list (they wait
    behind the polling); without one a temporary connection is opened and closed.
    Raises ConnectionLost if the device cannot be reached and ResponseTimeout if any command
    gets no reply in 8 s. In both cases the JSON is left untouched, so click the button again.
    """
    owns_client = client is None
    if owns_client:
        client = open_temporary_client(store)
    try:
        scale = read_temp_scale(client)
        brands = read_line_brands(client)
        rows = read_unit_rows(client)
        units = build_units(client, rows, brands)
    finally:
        if owns_client:
            client.close()
    save_devices(store, scale, brands, units, rows)
    log.info("get_devices: %d unit(s) on %d line(s)", len(units), len(brands))
    return store.snapshot()