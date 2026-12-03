"""Connection handling, request list and polling.

One background thread does everything:
  not connected -> try to connect, retry every 5 s until it works
  connected     -> every 6 s add the polling requests to the list,
                   take the FIRST request from the list, send it, wait up to 8 s for the reply
                   - reply arrives     -> hand it to the request's callback
                   - no reply in 8 s   -> ignore it and take the next request
                   - socket problem    -> close the socket and go back to "not connected"
"""
import logging
import threading
import time
from functools import partial

from coolautomation.device_model import (
    apply_lock,
    apply_ls_row,
    apply_swing,
    mark_offline,
    rebuild_derived,
)
from coolautomation.protocol import (
    CommandError,
    ConnectionLost,
    CoolMasterClient,
    ResponseTimeout,
    parse_first_value,
    parse_ls,
)
from coolautomation.request_queue import QueuedClient, Request, RequestQueue

log = logging.getLogger(__name__)

RECONNECT_SECONDS = 5.0
POLL_SECONDS = 6.0
RESPONSE_TIMEOUT = 8.0
MAX_CONSECUTIVE_TIMEOUTS = 5     # safety net, 0 disables it (see _on_timeout)


class CommunicationManager:
    def __init__(self, store, reconnect_seconds=RECONNECT_SECONDS, poll_seconds=POLL_SECONDS,
                 response_timeout=RESPONSE_TIMEOUT, max_consecutive_timeouts=MAX_CONSECUTIVE_TIMEOUTS,
                 on_state_change=None):
        self.store = store
        self.reconnect_seconds = reconnect_seconds
        self.poll_seconds = poll_seconds
        self.response_timeout = response_timeout
        self.max_consecutive_timeouts = max_consecutive_timeouts
        self.on_state_change = on_state_change   # optional callback(state_string)
        self.state = "stopped"                   # stopped | connecting | connected | disconnected
        self.queue = RequestQueue()
        self.client = None
        self._stop_event = threading.Event()
        self._thread = None
        self._next_poll = 0.0
        self._timeouts_in_a_row = 0
        self._warned_units = set()

    # -------------------------------------------------------------- public
    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._run, name="coolmaster-comm", daemon=True)
        self._thread.start()

    def stop(self):
        self._stop_event.set()
        if self._thread:
            self._thread.join(timeout=self.response_timeout + 2)
        if self.client:
            self.client.close()
        self.queue.fail_all(ConnectionLost("stopped"))
        self._set_state("stopped")

    @property
    def is_connected(self):
        return self.client is not None and self.client.is_connected

    def get_client(self):
        """Client for configuration.get_devices(): its commands go into the request list.
        None if not connected."""
        return QueuedClient(self.queue) if self.is_connected else None

    # ---------------------------------------------------------- main loop
    def _run(self):
        while not self._stop_event.is_set():
            if not self._ensure_connected():
                self._stop_event.wait(self.reconnect_seconds)
                continue
            self._schedule_poll_if_due()
            self._process_next()

    def _ensure_connected(self):
        return self.is_connected or self._try_connect()

    def _try_connect(self):
        ip, port = self.store.endpoint()
        if not ip:
            log.warning("No device IP in the JSON, waiting")
            self._set_state("disconnected")
            return False
        self._set_state("connecting")
        client = CoolMasterClient(ip, port, response_timeout=self.response_timeout)
        try:
            client.connect()
        except ConnectionLost as exc:
            log.warning("Connect failed, retry in %gs: %s", self.reconnect_seconds, exc)
            self._set_state("disconnected")
            return False
        self.client = client
        self._timeouts_in_a_row = 0
        self._next_poll = 0.0                    # poll right after connecting
        self._set_state("connected")
        return True

    def _handle_disconnect(self):
        if self.client:
            self.client.close()
        self.queue.fail_all(ConnectionLost("disconnected"))
        self._set_state("disconnected")
        self._stop_event.wait(self.reconnect_seconds)    # wait before the first reconnect try

    # --------------------------------------------------- request processing
    def _process_next(self):
        """Take the first request in the list and send it."""
        request = self.queue.take_first(wait=0.2)
        if request is not None:
            self._execute(request)

    def _execute(self, request):
        try:
            reply = self.client.send(request.command)        # waits up to the response timer
        except ResponseTimeout as exc:
            self._on_timeout(request, exc)
        except CommandError as exc:
            self._timeouts_in_a_row = 0
            request.finish(error=exc)
        except ConnectionLost as exc:
            log.warning("Connection lost: %s", exc)
            request.finish(error=exc)
            self._handle_disconnect()
        else:
            self._timeouts_in_a_row = 0
            request.finish(reply=reply)

    def _on_timeout(self, request, exc):
        """No reply: ignore this request and carry on with the next one.

        Safety net: after `max_consecutive_timeouts` timeouts in a row without one good reply,
        the link is probably dead (cable pulled, device frozen), so reconnect.
        """
        self._timeouts_in_a_row += 1
        log.warning("No response to '%s' in %gs, ignored (%d in a row)",
                    request.command, self.response_timeout, self._timeouts_in_a_row)
        request.finish(error=exc)
        limit = self.max_consecutive_timeouts
        if limit and self._timeouts_in_a_row >= limit:
            log.warning("%d timeouts in a row, reconnecting", limit)
            self._handle_disconnect()

    # ------------------------------------------------------------ polling
    def _schedule_poll_if_due(self):
        """Every poll_seconds add the polling requests, unless the last batch is still queued."""
        if time.monotonic() < self._next_poll or self.queue.has_tag("poll"):
            return
        self.queue.add_many(self._build_poll_requests())
        self._next_poll = time.monotonic() + self.poll_seconds

    def _build_poll_requests(self):
        """ls+ first, then swing and lock queries for the units that support them."""
        requests = [Request("ls+", on_done=self._on_units_reply)]
        for uid in self._uids_with("swing"):
            requests.append(Request(f"query {uid} s", on_done=partial(self._on_swing_reply, uid)))
        for uid in self._uids_with("lock"):
            requests.append(Request(f"lock {uid}", on_done=partial(self._on_lock_reply, uid)))
        return requests

    def _uids_with(self, control):
        with self.store.lock:
            return [uid for uid, unit in self.store.data["units"].items()
                    if control in unit["controls"]]

    # -------------------------------------------------- reply -> JSON updates
    def _on_units_reply(self, request):
        if request.error:
            return                                  # no reply or error: keep the old state
        rows = parse_ls(request.reply)
        with self.store.lock:
            data = self.store.data
            self._update_units(data["units"], rows)
            self._sync_temp_scale(data, rows)
            self._warn_unknown_units(data["units"], rows)
            self._refresh_json(data)

    def _on_swing_reply(self, uid, request):
        if request.error or not request.reply:
            return
        with self.store.lock:
            entry = self.store.data["units"].get(uid)
            if entry:
                apply_swing(entry, parse_first_value(request.reply))
                self._refresh_json(self.store.data)

    def _on_lock_reply(self, uid, request):
        if request.error or not request.reply:
            return
        with self.store.lock:
            entry = self.store.data["units"].get(uid)
            if entry:
                apply_lock(entry, parse_first_value(request.reply))
                self._refresh_json(self.store.data)

    @staticmethod
    def _update_units(units, rows):
        for uid, entry in units.items():
            row = rows.get(uid)
            if row is None:
                mark_offline(entry)
            else:
                apply_ls_row(entry, row)

    @staticmethod
    def _sync_temp_scale(data, rows):
        """Another controller may switch C/F, so follow the suffix that ls+ prints."""
        for row in rows.values():
            data["temp_scale"] = row["scale"]
            return

    def _warn_unknown_units(self, units, rows):
        unknown = set(rows) - set(units)
        for uid in unknown - self._warned_units:
            log.warning("%s is on the device but not in the JSON, run Get Devices", uid)
        self._warned_units = unknown

    def _refresh_json(self, data):
        rebuild_derived(data)
        self.store.save()

    def _set_state(self, new_state):
        if new_state == self.state:
            return
        self.state = new_state
        log.info("Connection state: %s", new_state)
        if self.on_state_change:
            try:
                self.on_state_change(new_state)
            except Exception:
                log.exception("on_state_change callback failed")