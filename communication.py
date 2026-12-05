"""Maintain the TCP connection, send queued commands, and poll device state."""

from functools import partial  # Stores a UID in callbacks that run after replies arrive.

import logging  # Writes connection, timeout, and callback messages.
import threading  # Runs the network loop separately from the main/UI thread.
import time  # Measures polling intervals and waits between retries.

from coolautomation.device_model import (  # Helpers that apply replies to unit state.
    apply_lock,
    apply_ls_row,
    apply_swing,
    mark_offline,
    rebuild_derived,
)
from coolautomation.testing.protocol import (  # TCP transport, its errors, and reply parsers.
    CommandError,
    ConnectionLost,
    CoolMasterClient,
    ResponseTimeout,
    parse_first_value,
    parse_ls,
)
from coolautomation.request_queue import (  # Queue shared by polling and UI actions.
    QueuedClient,
    Request,
    RequestQueue,
)

log = logging.getLogger(__name__)  # Label log messages with this module's name.

RECONNECT_SECONDS = 5.0  # Wait this long before trying a failed TCP connection again.
RESPONSE_TIMEOUT = 8.0  # Maximum wait for a complete command reply.
REQUEST_INTERVAL = 0.1  # Minimum pause between commands sent from the queue.


class CommunicationManager:
    """Owns one TCP worker thread and the FIFO queue it sends."""

    def __init__(
        self,
        store,
        reconnect_seconds=RECONNECT_SECONDS,
        poll_seconds=None,
        response_timeout=RESPONSE_TIMEOUT,
        on_state_change=None,
        request_interval=REQUEST_INTERVAL,
    ):
        """Create a manager without starting its worker thread.

        Args:
            store: JsonStore containing the IP, port, UI settings, and device states.
            reconnect_seconds: Delay between unsuccessful connection attempts.
            poll_seconds: Optional fixed interval for tests; None uses the UI setting.
            response_timeout: Maximum seconds to wait for each command reply.
            on_state_change: Optional function called with a connection-state string.
            request_interval: Pause between sending queued commands, in seconds.

        Returns:
            Nothing. Initializes this manager object.
        """
        self.store = store  # Share device data/settings with the rest of the driver.
        self.reconnect_seconds = reconnect_seconds  # Save retry delay for the worker loop.
        if poll_seconds is None:  # Normal operation follows the user's UI choice.
            self.poll_seconds = store.polling_interval()  # Convert that choice to seconds.
            self.use_configured_poll_interval = True  # Refresh the choice during each poll check.
        else:  # Tests may request a short interval to finish quickly.
            self.poll_seconds = poll_seconds  # Use the caller-supplied test interval.
            self.use_configured_poll_interval = False  # Do not replace the test interval.
        self.response_timeout = response_timeout  # Apply the same timeout to TCP commands.
        self.request_interval = request_interval  # Keep a short gap between wire commands.
        self.on_state_change = on_state_change  # Save optional UI notification callback.
        self.state = "stopped"  # Track stopped, connecting, connected, or disconnected.
        self.queue = RequestQueue()  # Store commands until the worker sends them.
        self.client = None  # Holds the active CoolMasterClient after connecting.
        self._stop_event = threading.Event()  # Lets stop() ask the worker to exit.
        self._thread = None  # Holds the worker thread after start().
        self._next_poll = 0.0  # A zero value makes the first poll immediately due.
        self._warned_units = set()  # Avoid repeating warnings for unchanged unknown units.

    def start(self):
        """Start the background worker if it is not already running.

        Returns:
            None. The worker starts asynchronously.
        """
        if self._thread and self._thread.is_alive():  # Do not start a duplicate worker.
            return  # The existing thread is already doing the work.
        self._stop_event.clear()  # Allow a previously stopped manager to run again.
        self._thread = threading.Thread(  # Create a separate thread for blocking network calls.
            target=self._run,  # Run the communication loop in this thread.
            name="coolmaster-comm",  # Give it a readable name for debugging.
            daemon=True,  # Let the process exit if only this worker remains.
        )
        self._thread.start()  # Begin executing _run().

    def stop(self):
        """Stop the worker, close TCP, and fail any requests still queued.

        Returns:
            None. The manager ends in the "stopped" state.
        """
        self._stop_event.set()  # Tell _run() to finish its next loop iteration.
        if self._thread:  # A thread object exists if start() was called.
            self._thread.join(timeout=self.response_timeout + 2)  # Wait for current I/O to finish.
        if self.client:  # Close the TCP connection if one was opened.
            self.client.close()  # Release the socket and its buffered data.
            self.client = None  # Mark this manager as having no active client.
        self.queue.fail_all(ConnectionLost("stopped"))  # Wake callers waiting for queued commands.
        self._set_state("stopped")  # Notify logs/UI that shutdown is complete.

    @property
    def is_connected(self):
        """Return whether a TCP client currently has an open socket."""
        return self.client is not None and self.client.is_connected  # False before connect().

    def get_client(self):
        """Return a client that routes commands through this manager's queue.

        Returns:
            QueuedClient when connected; otherwise None.
        """
        return QueuedClient(self.queue) if self.is_connected else None  # Prevent direct socket use.

    def refresh(self):
        """Queue an immediate live-state poll without rediscovering devices.

        Returns:
            List of queued requests: ls+ and supported swing/lock state queries.

        Raises:
            ConnectionLost: If the manager has not started yet or has been stopped.
        """
        if self._thread is None or not self._thread.is_alive():  # No worker can process commands.
            raise ConnectionLost("communication manager is not running")
        if self.use_configured_poll_interval:  # UI may have changed since manager was created.
            self.poll_seconds = self.store.polling_interval()  # Read the latest interval.
        requests = self._build_poll_requests()  # Use known units/capabilities only.
        self.queue.add_many(requests)  # Append behind already waiting requests.
        self._next_poll = time.monotonic() + self.poll_seconds  # Avoid an immediate duplicate poll.
        return requests  # Return handles for callers that want to observe completion.

    def _run(self):
        """Main worker loop: connect, schedule polling, then send one queued command."""
        while not self._stop_event.is_set():  # Continue until stop() asks this loop to end.
            if not self._ensure_connected():  # Try the connection when currently disconnected.
                self._stop_event.wait(self.reconnect_seconds)  # Pause before another attempt.
                continue  # Restart the loop without sending while disconnected.
            self._schedule_poll_if_due()  # Add a new poll batch if its interval has elapsed.
            self._process_next()  # Send one request; this may wait for its response.

    def _ensure_connected(self):
        """Return True if connected or if a new TCP connection succeeds."""
        return self.is_connected or self._try_connect()  # Avoid reconnecting an open socket.

    def _try_connect(self):
        """Open a TCP connection using the IP and port in JsonStore.

        Returns:
            True when connected; False when the connection attempt fails.
        """
        ip, port = self.store.endpoint()  # Read the configured TCP endpoint.
        if not ip:  # An empty IP means no connection can be attempted.
            log.warning("No device IP in the JSON, waiting")  # Explain why it is waiting.
            self._set_state("disconnected")  # Expose the unavailable state.
            return False  # The main loop will wait and retry.
        self._set_state("connecting")  # Announce the attempt before opening the socket.
        client = CoolMasterClient(  # Construct the TCP protocol client.
            ip, port, response_timeout=self.response_timeout
        )
        try:  # The operating system may refuse or time out the connection.
            client.connect()  # Open its TCP socket.
        except ConnectionLost as exc:  # Convert expected connection failures into retry behavior.
            log.warning(  # Keep the error visible but let the worker retry later.
                "Connect failed, retry in %gs: %s", self.reconnect_seconds, exc
            )
            self._set_state("disconnected")  # Report that the device is still unreachable.
            return False  # The worker waits and tries again.
        self.client = client  # Save the successfully connected client.
        self._next_poll = 0.0  # Schedule a poll immediately after connection.
        self._set_state("connected")  # Tell logs/UI that communication is available.
        return True  # Let the worker begin processing commands.

    def _handle_disconnect(self):
        """Close TCP, fail queued commands, and wait before reconnecting.

        Returns:
            None. The queue is empty before the worker tries another connection.
        """
        if self.client:  # Only close a client if one currently exists.
            self.client.close()  # Close the TCP socket and clear its buffers.
            self.client = None  # Make _ensure_connected() try a new connection.
        self.queue.fail_all(ConnectionLost("connection lost; queued commands were cleared"))
        log.warning("Connection closed; cleared queued requests before reconnecting")
        self._set_state("disconnected")  # Publish the connection state change.
        self._stop_event.wait(self.reconnect_seconds)  # Pause unless shutdown was requested.

    def _process_next(self):
        """Remove and execute the oldest queued request.

        Returns:
            None. Does nothing when the queue has no request.
        """
        request = self.queue.take_first(wait=0.2)  # Wait briefly for work, then take FIFO item.
        if request is not None:  # Empty queue returns None.
            self._execute(request)  # Send the selected command and handle its outcome.
            self._stop_event.wait(self.request_interval)  # Pace commands like the reference driver.

    def _execute(self, request):
        """Send one request and finish it with either data or an exception."""
        try:  # All transport errors are handled in separate branches below.
            reply = self.client.send(request.command)  # Send command and wait for its response.
        except ResponseTimeout as exc:  # No complete response arrived before the timer expired.
            self._on_timeout(request, exc)  # Fail this request and reconnect the TCP client.
        except CommandError as exc:  # The device responded but rejected this command.
            request.finish(error=exc)  # Notify the requester; connection itself remains usable.
        except ConnectionLost as exc:  # The socket closed or another network error occurred.
            log.warning("Connection lost: %s", exc)  # Record the connection failure.
            request.finish(error=exc)  # Wake the caller waiting for this particular request.
            self._handle_disconnect()  # Close the client and arrange a later reconnect.
        else:  # This branch runs only when send() returned normally.
            request.finish(reply=reply)  # Give response lines to the request's callback.

    def _on_timeout(self, request, exc):
        """Fail the timed-out request, clear pending work, and reconnect."""
        log.warning(  # Include the command and configured response limit in the log.
            "No response to '%s' in %gs; closing connection",
            request.command,
            self.response_timeout,
        )
        request.finish(error=exc)  # Notify the caller that this command timed out.
        self._handle_disconnect()  # Close TCP; later queued requests wait for reconnect.

    def _schedule_poll_if_due(self):
        """Append a polling batch when the selected interval has passed.

        Returns:
            None. Adds requests to the queue only when a poll is due.
        """
        if self.use_configured_poll_interval:  # Normal mode uses the latest UI selection.
            self.poll_seconds = self.store.polling_interval()  # Read its duration in seconds.
        if time.monotonic() < self._next_poll:  # The next poll time has not arrived yet.
            return  # Leave the queue untouched until the interval expires.
        if self.queue.has_tag("poll"):  # Avoid adding another batch behind an unfinished poll.
            return  # Existing polling requests will refresh the state.
        self.queue.add_many(self._build_poll_requests())  # Add ls+ and supported feature queries.
        self._next_poll = time.monotonic() + self.poll_seconds  # Schedule the next poll.

    def _build_poll_requests(self):
        """Create the ordered commands for one polling cycle.

        Returns:
            List of Request objects tagged as polling work.
        """
        requests = [Request("ls+", on_done=self._on_units_reply)]  # Main unit-state query first.
        for uid in self._uids_with("swing"):  # Find units with a discovered swing capability.
            requests.append(  # Add one query and remember its UID for the reply callback.
                Request(f"query {uid} s", on_done=partial(self._on_swing_reply, uid))
            )
        for uid in self._uids_with("lock"):  # Find units with a discovered lock capability.
            requests.append(  # Add one lock query and remember its UID for the callback.
                Request(f"lock {uid}", on_done=partial(self._on_lock_reply, uid))
            )
        return requests  # Give the complete ordered batch to the caller.

    def _uids_with(self, control):
        """Find discovered unit IDs that support a named control.

        Args:
            control: Capability name, for example "swing" or "lock".

        Returns:
            List of matching unit identifiers.
        """
        with self.store.lock:  # Protect the unit dictionary during iteration.
            return [  # Build a list of IDs whose control list contains the requested name.
                uid
                for uid, unit in self.store.data["units"].items()
                if control in unit["controls"]
            ]

    def _on_units_reply(self, request):
        """Update all known unit state after a successful ls+ response."""
        if request.error:  # A failed poll must not overwrite previously good state.
            return  # Keep the saved state until a later poll succeeds.
        rows = parse_ls(request.reply)  # Convert reply text to rows keyed by unit ID.
        with self.store.lock:  # Protect updates from other threads.
            data = self.store.data  # Use the shared state dictionary.
            self._update_units(data["units"], rows)  # Apply rows or mark absent units offline.
            self._sync_temp_scale(data, rows)  # Keep the saved scale aligned with UI selection.
            self._warn_unknown_units(data["units"], rows)  # Tell operator if discovery is needed.
            self._refresh_json(data)  # Recompute summaries and persist the updated state.

    def _on_swing_reply(self, uid, request):
        """Update one unit's swing state from a successful query."""
        if request.error or not request.reply:  # Ignore failed or empty replies.
            return  # No new swing state is available to apply.
        with self.store.lock:  # Protect the shared unit data.
            entry = self.store.data["units"].get(uid)  # Find the unit in the saved model.
            if entry:  # It may have been removed since the request was queued.
                apply_swing(entry, parse_first_value(request.reply))  # Save first reply value.
                self._refresh_json(self.store.data)  # Recompute summaries and write JSON.

    def _on_lock_reply(self, uid, request):
        """Update one unit's lock state from a successful query."""
        if request.error or not request.reply:  # Ignore failed or empty replies.
            return  # No lock state is available to apply.
        with self.store.lock:  # Protect the shared unit data.
            entry = self.store.data["units"].get(uid)  # Find the unit in the saved model.
            if entry:  # Ignore replies for units no longer in the model.
                apply_lock(entry, parse_first_value(request.reply))  # Apply raw lock flags.
                self._refresh_json(self.store.data)  # Recompute summaries and write JSON.

    @staticmethod
    def _update_units(units, rows):
        """Apply parsed rows and mark previously known but missing units offline."""
        for uid, entry in units.items():  # Visit every unit the driver already knows about.
            row = rows.get(uid)  # Look for that unit in this poll's reply.
            if row is None:  # No row means the unit did not report in this poll.
                mark_offline(entry)  # Preserve its old state but mark it offline.
            else:  # A row exists, so the unit is responding.
                apply_ls_row(entry, row)  # Copy fresh state fields into the saved entry.

    def _sync_temp_scale(self, data, rows):
        """Copy the UI-selected unit into the shared data dictionary."""
        data["temp_scale"] = self.store.temperature_scale()  # UI is authoritative for display.

    def _warn_unknown_units(self, units, rows):
        """Warn once for each unit seen on the device but missing from saved discovery."""
        unknown = set(rows) - set(units)  # IDs present in this reply but absent from our model.
        for uid in unknown - self._warned_units:  # Select IDs not warned about in the last poll.
            log.warning("%s is on the device but not in the JSON, run Get Devices", uid)
        self._warned_units = unknown  # Remember this poll's set to avoid repeated warnings.

    def _refresh_json(self, data):
        """Rebuild calculated values and ask JsonStore to save changed state."""
        rebuild_derived(data)  # Recompute line summaries and Globalpower from unit state.
        self.store.save()  # Save only if the resulting JSON differs from the last saved copy.

    def _set_state(self, new_state):
        """Update the connection state and notify logs and the optional UI callback."""
        if new_state == self.state:  # Avoid duplicate notifications for unchanged state.
            return  # Nothing needs to be updated.
        self.state = new_state  # Save the new state before notifying the caller.
        log.info("Connection state: %s", new_state)  # Record the transition.
        if self.on_state_change:  # UI callback is optional.
            try:  # A UI callback failure must not kill the communication thread.
                self.on_state_change(new_state)  # Send the new state string to the UI.
            except Exception:  # Catch callback errors only, not errors in network work.
                log.exception("on_state_change callback failed")  # Keep the full traceback.
