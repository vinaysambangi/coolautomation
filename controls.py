"""Validate control actions and queue their TCP commands."""

import logging  # Records failed actions.
from functools import partial  # Binds unit IDs into callbacks for later replies.

from coolautomation import commands  # Builds CoolMaster command text.
from coolautomation.brand_rules import temp_limits  # Provides allowed temperature ranges.
from coolautomation.commands import ControlError, Target  # Shared validation and target types.
from coolautomation.device_model import (  # Applies status rows and rebuilds saved summaries.
    apply_lock,
    apply_ls_row,
    apply_swing,
    mark_offline,
    rebuild_derived,
)
from coolautomation.testing.protocol import parse_first_value, parse_ls  # Parses device readback replies.
from coolautomation.request_queue import Request  # Queue item class for control commands.

log = logging.getLogger(__name__)  # Label log messages with this module.


class Controls:
    """Provide high-level power, mode, temperature, fan, swing, and lock actions."""

    def __init__(self, store, queue, connected=lambda: True):
        """Create control methods connected to the shared store and request queue.

        Args:
            store: JsonStore containing discovered unit state.
            queue: RequestQueue used to send commands.
            connected: Function that returns whether TCP is connected.

        Returns:
            Nothing. Initializes this Controls object.
        """
        self.store = store  # State is needed to find units and update displayed values.
        self.queue = queue  # All control commands use the same FIFO queue as polling.
        self.connected = connected  # Check connectivity before accepting a request.

    def power_on(self, target):
        """Queue a command to power on the selected units."""
        return self._power(target, "ON")  # Reuse shared validation and request logic.

    def power_off(self, target):
        """Queue a command to power off the selected units."""
        return self._power(target, "OFF")  # Reuse shared validation and request logic.

    def power_toggle(self, target):
        """Toggle selected units based on the currently stored state."""
        return self._power(target, None)  # None asks _power() to decide ON or OFF.

    def _power(self, text, value):
        """Validate a power target and enqueue its power command."""
        target = self._target(text)  # Convert user input to a validated Target.
        uids = self._units(target)  # Find all stored units covered by that target.
        if value is None:  # Toggle means choose the opposite of current group state.
            value = "OFF" if self._any_on(uids) else "ON"  # Any ON unit makes toggle turn off.
        command = commands.power_command(value == "ON", target)  # Build CoolMaster command text.
        request = self._request(  # Make callback update stored power after success.
            command, uids, self._apply_power, value=value
        )
        return self._send([request])  # Put it on the queue and return the Request list.

    def _any_on(self, uids):
        """Return whether any selected unit is currently stored as powered on."""
        with self.store.lock:  # Read a consistent view of the shared state.
            units = self.store.data["units"]  # Short reference to the unit dictionary.
            return any(  # True if at least one requested unit has power ON.
                units[uid]["state"]["power"] == "ON" for uid in uids if uid in units
            )

    def _apply_power(self, uids, request):
        """Read back the unit's actual power after the device accepts the command."""
        self._queue_state_read(uids)  # The command ACK does not contain the new unit state.

    def set_mode(self, text, mode):
        """Set mode to cool, heat, fan, dry, or auto and queue it."""
        mode = str(mode).lower()  # Normalize UI input.
        if mode not in commands.MODE_CHOICES:  # Reject unsupported spelling/options.
            raise ControlError(f"mode must be one of {list(commands.MODE_CHOICES)}")
        target = self._target(text)  # Validate the selected destination.
        uids = self._units(target)  # Resolve the units affected by this target.
        request = self._request(  # Build a request with a callback and displayed mode value.
            commands.mode_command(mode, target),
            uids,
            self._apply_mode,
            value=commands.MODE_CHOICES[mode],
        )
        return self._send([request])  # Enqueue it and return the request.

    def _apply_mode(self, uids, request):
        """Read back the unit's actual mode after the device accepts the command."""
        self._queue_state_read(uids)  # Save values reported by ls+, not the requested value.

    def set_fan_speed(self, text, speed):
        """Set fan speed to very_low, low, medium, high, top, or auto."""
        speed = str(speed).lower()  # Normalize UI input.
        if speed not in commands.FAN_CHOICES:  # Reject unknown fan choices.
            raise ControlError(f"fan speed must be one of {list(commands.FAN_CHOICES)}")
        letter, shown = commands.FAN_CHOICES[speed]  # Get wire value and displayed value.
        target = self._target(text)  # Validate the target.
        uids = self._units(target, needs="fan")  # Keep only units with fan support.
        request = self._request(  # Build command and successful-update callback.
            commands.fan_command(letter, target), uids, self._apply_fan, value=shown
        )
        return self._send([request])  # Enqueue the fan command.

    def _apply_fan(self, uids, request):
        """Read back the unit's actual fan speed after the command succeeds."""
        self._queue_state_read(uids)  # Save the value reported by ls+.

    def temp_increase(self, text):
        """Increase selected units' set temperature by one degree."""
        return self._temp_step(text, +1)  # Use shared temperature-step logic.

    def temp_decrease(self, text):
        """Decrease selected units' set temperature by one degree."""
        return self._temp_step(text, -1)  # Use shared temperature-step logic.

    def _temp_step(self, text, delta):
        """Create a one-degree increase/decrease request."""
        target = self._target(text)  # Validate selected units/line/all.
        uids = self._units(target)  # Resolve all units covered by the target.
        argument = "+1" if delta > 0 else "-1"  # Convert number to protocol step text.
        request = self._request(  # Save delta so callback can update displayed state.
            commands.temp_command(argument, target), uids, self._apply_temp_step, delta=delta
        )
        return self._send([request])  # Add request to FIFO queue.

    def set_temperature(self, text, value):
        """Set an exact temperature after rounding and clamping to valid limits."""
        try:  # UI sliders may provide a string or a decimal number.
            number = int(round(float(value)))  # Convert to the whole number expected by device.
        except (TypeError, ValueError):  # A non-number cannot be sent.
            raise ControlError(f"temperature '{value}' is not a number") from None
        low, high = temp_limits(self._scale())  # Get range for selected C/F display unit.
        number = max(low, min(high, number))  # Keep requested temperature inside that range.
        target = self._target(text)  # Validate selected destination.
        uids = self._units(target)  # Resolve which discovered units will be affected.
        request = self._request(  # Save the clamped value for the successful callback.
            commands.temp_command(str(number), target), uids, self._apply_temp_set, value=number
        )
        return self._send([request])  # Queue the exact-temperature command.

    def _apply_temp_step(self, uids, request):
        """Read back the actual set temperature after a step command."""
        self._queue_state_read(uids)  # The device may clamp or reject the requested step.

    def _apply_temp_set(self, uids, request):
        """Read back the actual set temperature after an exact-temperature command."""
        self._queue_state_read(uids)  # Do not assume the device used the requested value.

    def _scale(self):
        """Return configured temperature scale from the stored state."""
        with self.store.lock:  # Protect shared data during the read.
            return self.store.data.get("temp_scale", "C")  # Default to Celsius if missing.

    def set_swing(self, text, choice):
        """Set swing to horizontal, vertical, auto, 30, 45, 60, or stop."""
        choice = str(choice).lower()  # Normalize UI input.
        if choice not in commands.SWING_CHOICES:  # Reject unknown swing choices.
            raise ControlError(f"swing must be one of {list(commands.SWING_CHOICES)}")
        letter = commands.SWING_CHOICES[choice]  # Convert UI name to protocol letter.
        target = self._target(text)  # Validate target.
        uids = self._units(target, needs="swing")  # Keep only swing-capable units.
        request = self._request(  # Build one command for the selected unit.
            commands.swing_command(letter, target), uids, self._apply_swing, value=letter
        )
        return self._send([request])  # Queue that unit's swing command.

    def _apply_swing(self, uids, request):
        """Query the unit's actual swing state after the command succeeds."""
        uid = uids[0]  # Controls only accepts one unit per request.
        read_request = Request(  # Ask the device to report its current swing value.
            f"query {uid} s",
            on_done=partial(self._on_swing_read, uid),
            tag="control",
        )
        self.queue.add(read_request)  # Readback uses the same FIFO worker.

    def set_lock(self, text, choice):
        """Set a supported lock option on the selected target."""
        choice = str(choice).lower()  # Normalize UI input.
        if choice not in commands.LOCK_CHOICES:  # Reject unsupported choice names.
            raise ControlError(f"lock must be one of {list(commands.LOCK_CHOICES)}")
        lock_text, option = commands.LOCK_CHOICES[choice]  # Get wire text and needed capability.
        target = self._target(text)  # Validate target.
        uids = self._with_lock_option(self._units(target, needs="lock"), option)  # Filter options.
        if not uids:  # No target units support this particular lock option.
            raise ControlError(f"No unit in {target.label()} supports '{choice}'")
        request = self._request(  # The callback queues a readback for this individual unit.
            commands.lock_command(lock_text, target), uids, self._apply_lock
        )
        return self._send([request])  # Queue one unit's lock command.

    def _with_lock_option(self, uids, option):
        """Keep only units whose discovered lock_options contain option."""
        with self.store.lock:  # Protect unit capability dictionaries.
            units = self.store.data["units"]  # Short reference to all units.
            return [uid for uid in uids if option in units[uid].get("lock_options", [])]

    def _apply_lock(self, uids, request):
        """Queue per-unit lock reads after changing lock state."""
        reads = [  # Read state back because the reply format differs by brand.
            Request(  # Each read callback retains its own UID.
                f"lock {uid}", on_done=partial(self._on_lock_read, uid), tag="control"
            )
            for uid in uids
        ]
        self.queue.add_many(reads)  # Append confirmation reads behind existing requests.

    def _on_lock_read(self, uid, request):
        """Apply a successful lock readback to one unit."""
        if not request.error and request.reply:  # Only use a successful non-empty response.
            with self.store.lock:  # Protect this unit while replacing its reported lock state.
                entry = self.store.data["units"].get(uid)  # The unit may have been removed.
                if entry is not None:  # Ignore stale responses for missing units.
                    apply_lock(entry, request.reply[0])  # Save the raw and readable lock values.
                    rebuild_derived(self.store.data)  # Refresh line and global summaries.
                    self.store.save()  # Persist the device-reported values to JSON.
        elif request.error:  # Keep a failed readback visible to the operator.
            log.warning("Could not read lock state for %s: %s", uid, request.error)

    def _on_swing_read(self, uid, request):
        """Apply the swing value reported by the device."""
        if not request.error and request.reply:  # A successful query contains the actual value.
            with self.store.lock:  # Protect this unit while replacing its reported swing state.
                entry = self.store.data["units"].get(uid)  # The unit may have been removed.
                if entry is not None:  # Ignore stale responses for missing units.
                    apply_swing(entry, parse_first_value(request.reply))  # Save actual device value.
                    rebuild_derived(self.store.data)  # Refresh line and global summaries.
                    self.store.save()  # Persist the device-reported value to JSON.
        elif request.error:  # Do not silently hide a failed status read.
            log.warning("Could not read swing state for %s: %s", uid, request.error)

    def _queue_state_read(self, uids):
        """Queue ls+ so the JSON is updated from the device's reported state."""
        request = Request(  # ls+ includes power, mode, fan, and temperature values.
            "ls+",
            on_done=partial(self._on_unit_state_read, list(uids)),
            tag="control",
        )
        self.queue.add(request)  # Process the readback after the control command.

    def _on_unit_state_read(self, uids, request):
        """Copy the selected unit's values from a successful ls+ response into JSON."""
        if request.error:  # A readback failure must not invent a successful state update.
            log.warning("Could not read state for %s: %s", ", ".join(uids), request.error)
            return
        rows = parse_ls(request.reply or [])  # Parse device-reported unit values.
        with self.store.lock:  # Protect the shared JSON data from concurrent polling.
            units = self.store.data["units"]  # Short reference to discovered unit entries.
            for uid in uids:  # Only update the individual unit requested by the UI.
                entry = units.get(uid)  # It may have been removed since the request was queued.
                if entry is None:  # Ignore stale control requests for removed units.
                    continue
                row = rows.get(uid)  # Find that unit's actual state in the response.
                if row is None:  # The unit did not appear in the device's status reply.
                    mark_offline(entry)  # Preserve its last values and mark it offline.
                else:
                    apply_ls_row(entry, row)  # Replace values with those reported by the device.
            rebuild_derived(self.store.data)  # Recompute line summaries and global power.
            self.store.save()  # Persist the verified state to JSON.

    @staticmethod
    def _target(text):
        """Parse UI target text into a Target object."""
        return Target.parse(text)  # Share validation with the command-building module.

    def _units(self, target, needs=None):
        """Return the one selected unit ID, optionally requiring a capability.

        Args:
            target: Validated individual-unit Target object.
            needs: Optional state key required on returned units.

        Returns:
            List of unit IDs.

        Raises:
            ControlError: If no discovered unit matches.
        """
        with self.store.lock:  # Protect stored unit data while selecting IDs.
            units = self.store.data["units"]  # Short reference to discovered units.
            entry = units.get(target.name)  # Look up the exact requested unit.
            uids = [target.name] if entry is not None else []  # Never expand to a line or all units.
            if needs and entry is not None and needs not in entry["state"]:  # Check support.
                uids = []  # Reject a control that this individual unit does not expose.
        if not uids:  # Missing targets/features are reported to the caller.
            what = f" that supports {needs}" if needs else ""  # Explain capability requirement.
            raise ControlError(f"No unit found in {target.label()}{what}")
        return uids  # Return the selected UID list.

    def _request(self, command, uids, apply, **meta):
        """Create a control Request with callback data.

        Args:
            command: Protocol command text.
            uids: Units whose state should change after success.
            apply: Callback that applies the state change.
            **meta: Extra values the callback needs, such as temperature or mode.

        Returns:
            Request ready to be added to the shared queue.
        """
        request = Request(  # Bind callback and affected unit IDs to this request.
            command, on_done=partial(self._finished, apply, uids), tag="control"
        )
        request.meta = meta  # Keep callback-specific values with the request.
        return request  # Return it without sending; _send() queues it.

    @staticmethod
    def _finished(apply, uids, request):
        """Run the state-update callback only after a successful command."""
        if request.error:  # Device errors and timeouts must not update state optimistically.
            log.warning("'%s' not applied: %s", request.command, request.error)
            return  # Polling will later read the actual device state.
        apply(uids, request)  # Update local state after command success.

    def _send(self, requests):
        """Check connection, queue control requests, and return them to the caller."""
        if not self.connected():  # Avoid queuing user actions while offline.
            raise ControlError("Not connected to the CoolMaster")
        self.queue.add_many(requests)  # Add them to the FIFO worker queue.
        return requests  # Let the UI inspect/wait on the created requests.