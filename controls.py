"""Control functions for the UI.

Each function checks the request, adds Request objects to the request list and returns them.
The worker sends them one by one (100 ms apart). When a command is answered OK, its callback
updates the JSON. No reply or an error leaves the JSON alone; the next poll shows the truth.

Targets: "all", a line ("L1") or a unit ("L1.101").
Raises ControlError for bad input, a unit that lacks the feature, or no connection.
"""
import logging
from functools import partial

import state_updates

import coolautomation.commands as commands
from coolautomation.brand_rules import temp_limits
from coolautomation.commands import ControlError, Target
from coolautomation.request_queue import Request

log = logging.getLogger(__name__)


class Controls:
    def __init__(self, store, queue, connected=lambda: True):
        self.store = store
        self.queue = queue
        self.connected = connected        # callable: True while the TCP link is up

    # ------------------------------------------------------------- power
    def power_on(self, target):
        return self._power(target, "ON")

    def power_off(self, target):
        return self._power(target, "OFF")

    def power_toggle(self, target):
        """Decided at the moment the command is sent: OFF if any covered unit is ON, else ON."""
        return self._power(target, None)

    def _power(self, text, value):
        target = self._target(text)
        uids = self._units(target)
        prepare = None
        command = None
        if value is None:
            prepare = self._toggle_prepare(target, uids)
        else:
            command = commands.power_command(value == "ON", target)
        request = self._request(command, uids, self._apply_power, prepare, value=value)
        return self._send([request])

    def _toggle_prepare(self, target, uids):
        def prepare(request):
            value = "OFF" if self._any_on(uids) else "ON"
            request.meta["value"] = value
            return commands.power_command(value == "ON", target)
        return prepare

    def _any_on(self, uids):
        with self.store.lock:
            units = self.store.data["units"]
            return any(units[uid]["state"]["power"] == "ON" for uid in uids if uid in units)

    def _apply_power(self, uids, request):
        state_updates.set_power(self.store, uids, request.meta["value"])

    # -------------------------------------------------------------- mode
    def set_mode(self, text, mode):
        """mode: cool, heat, fan, dry or auto"""
        mode = str(mode).lower()
        if mode not in commands.MODE_CHOICES:
            raise ControlError(f"mode must be one of {list(commands.MODE_CHOICES)}")
        target = self._target(text)
        uids = self._units(target)
        request = self._request(commands.mode_command(mode, target), uids, self._apply_mode,
                                value=commands.MODE_CHOICES[mode])
        return self._send([request])

    def _apply_mode(self, uids, request):
        state_updates.set_mode(self.store, uids, request.meta["value"])

    # --------------------------------------------------------- fan speed
    def set_fan_speed(self, text, speed):
        """speed: very_low, low, medium, high, top or auto"""
        speed = str(speed).lower()
        if speed not in commands.FAN_CHOICES:
            raise ControlError(f"fan speed must be one of {list(commands.FAN_CHOICES)}")
        letter, shown = commands.FAN_CHOICES[speed]
        target = self._target(text)
        uids = self._units(target, needs="fan")
        request = self._request(commands.fan_command(letter, target), uids, self._apply_fan,
                                value=shown)
        return self._send([request])

    def _apply_fan(self, uids, request):
        state_updates.set_fan(self.store, uids, request.meta["value"])

    # ------------------------------------------------------- temperature
    def temp_increase(self, text):
        return self._temp_step(text, +1)

    def temp_decrease(self, text):
        return self._temp_step(text, -1)

    def _temp_step(self, text, delta):
        target = self._target(text)
        uids = self._units(target)
        argument = "+1" if delta > 0 else "-1"
        request = self._request(commands.temp_command(argument, target), uids,
                                self._apply_temp_step, delta=delta)
        return self._send([request])

    def set_temperature(self, text, value):
        """Slider: send an exact whole-number temperature (kept inside the temperature limits)."""
        try:
            number = int(round(float(value)))
        except (TypeError, ValueError):
            raise ControlError(f"temperature '{value}' is not a number") from None
        low, high = temp_limits(self._scale())
        number = max(low, min(high, number))
        target = self._target(text)
        uids = self._units(target)
        request = self._request(commands.temp_command(str(number), target), uids,
                                self._apply_temp_set, value=number)
        return self._send([request])

    def _apply_temp_step(self, uids, request):
        state_updates.shift_temp(self.store, uids, request.meta["delta"])

    def _apply_temp_set(self, uids, request):
        state_updates.set_temp(self.store, uids, request.meta["value"])

    def _scale(self):
        with self.store.lock:
            return self.store.data.get("temp_scale", "C")

    # ------------------------------------------------------------- swing
    def set_swing(self, text, choice):
        """choice: horizontal, vertical, auto, 30, 45, 60 or stop"""
        choice = str(choice).lower()
        if choice not in commands.SWING_CHOICES:
            raise ControlError(f"swing must be one of {list(commands.SWING_CHOICES)}")
        letter = commands.SWING_CHOICES[choice]
        target = self._target(text)
        uids = self._units(target, needs="swing")
        requests = [self._request(commands.swing_command(letter, group_target), group_uids,
                                  self._apply_swing, value=letter)
                    for group_target, group_uids in self._groups(target, uids)]
        return self._send(requests)

    def _apply_swing(self, uids, request):
        state_updates.set_swing(self.store, uids, request.meta["value"])

    # -------------------------------------------------------------- lock
    def set_lock(self, text, choice):
        """choice: full_lock, full_unlock, lock_onoff, unlock_onoff, lock_mode, unlock_mode,
        lock_temp, unlock_temp, lock_on, unlock_on (only units whose brand supports it)"""
        choice = str(choice).lower()
        if choice not in commands.LOCK_CHOICES:
            raise ControlError(f"lock must be one of {list(commands.LOCK_CHOICES)}")
        lock_text, option = commands.LOCK_CHOICES[choice]
        target = self._target(text)
        uids = self._with_lock_option(self._units(target, needs="lock"), option)
        if not uids:
            raise ControlError(f"No unit in {target.label()} supports '{choice}'")
        requests = [self._request(commands.lock_command(lock_text, group_target), group_uids,
                                  self._apply_lock)
                    for group_target, group_uids in self._groups(target, uids)]
        return self._send(requests)

    def _with_lock_option(self, uids, option):
        with self.store.lock:
            units = self.store.data["units"]
            return [uid for uid in uids if option in units[uid].get("lock_options", [])]

    def _apply_lock(self, uids, request):
        """The lock reply format differs per brand, so read the real state back."""
        reads = [Request(f"lock {uid}", on_done=partial(self._on_lock_read, uid), tag="control")
                 for uid in uids]
        self.queue.add_many(reads)

    def _on_lock_read(self, uid, request):
        if not request.error and request.reply:
            state_updates.set_lock(self.store, uid, request.reply[0])

    # ----------------------------------------------------------- helpers
    @staticmethod
    def _target(text):
        return Target.parse(text)

    def _units(self, target, needs=None):
        """UIDs covered by the target, only units that have the `needs` state key."""
        with self.store.lock:
            units = self.store.data["units"]
            if target.kind == "unit":
                uids = [target.name] if target.name in units else []
            elif target.kind == "line":
                uids = [uid for uid, entry in units.items() if entry["line"] == target.name]
            else:
                uids = list(units)
            if needs:
                uids = [uid for uid in uids if needs in units[uid]["state"]]
        if not uids:
            what = f" that supports {needs}" if needs else ""
            raise ControlError(f"No unit found in {target.label()}{what}")
        return uids

    @staticmethod
    def _groups(target, uids):
        """Swing and lock are never sent to unsupported lines: 'all' becomes one command per line."""
        if target.kind != "all":
            return [(target, uids)]
        by_line = {}
        for uid in uids:
            by_line.setdefault(uid.split(".")[0], []).append(uid)
        return [(Target("line", line), line_uids) for line, line_uids in by_line.items()]

    def _request(self, command, uids, apply, prepare=None, **meta):
        request = Request(command, on_done=partial(self._finished, apply, uids),
                          tag="control", prepare=prepare)
        request.meta = meta
        return request

    @staticmethod
    def _finished(apply, uids, request):
        if request.error:
            log.warning("'%s' not applied: %s", request.command, request.error)
            return
        apply(uids, request)

    def _send(self, requests):
        if not self.connected():
            raise ControlError("Not connected to the CoolMaster")
        self.queue.add_many(requests)
        return requests