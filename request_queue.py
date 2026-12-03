"""Request list: requests are appended and processed one by one, first in first out."""
import logging
import threading
from collections import deque

from coolautomation.protocol import ResponseTimeout

log = logging.getLogger(__name__)


class Request:
    """One command waiting to be sent. `on_done(request)` is called when it finishes."""

    def __init__(self, command, on_done=None, tag="poll"):
        self.command = command
        self.on_done = on_done
        self.tag = tag               # "poll" for the auto polling, "ui" for button actions
        self.reply = None            # data lines of the reply
        self.error = None            # exception if it failed or got no response
        self._done = threading.Event()

    def finish(self, reply=None, error=None):
        self.reply = reply
        self.error = error
        self._done.set()
        if self.on_done:
            try:
                self.on_done(self)
            except Exception:
                log.exception("callback of '%s' failed", self.command)

    def wait(self, timeout=None):
        return self._done.wait(timeout)


class RequestQueue:
    """Thread safe list. add() appends at the end, take_first() removes the first one."""

    def __init__(self):
        self._items = deque()
        self._changed = threading.Condition()

    def add(self, request):
        with self._changed:
            self._items.append(request)
            self._changed.notify()

    def add_many(self, requests):
        with self._changed:
            self._items.extend(requests)
            self._changed.notify()

    def take_first(self, wait=0.0):
        """Remove and return the first request, waiting up to `wait` s if the list is empty."""
        with self._changed:
            if not self._items and wait:
                self._changed.wait(wait)
            return self._items.popleft() if self._items else None

    def has_tag(self, tag):
        with self._changed:
            return any(item.tag == tag for item in self._items)

    def fail_all(self, error):
        """Empty the list and finish every waiting request with `error`."""
        with self._changed:
            pending = list(self._items)
            self._items.clear()
        for request in pending:
            request.finish(error=error)

    def __len__(self):
        with self._changed:
            return len(self._items)


class QueuedClient:
    """Has the same send() as CoolMasterClient but goes through the request list.

    Used by configuration.get_devices so its commands wait their turn behind the polling.
    """

    def __init__(self, queue, max_wait=120.0):
        self.queue = queue
        self.max_wait = max_wait

    def send(self, command):
        request = Request(command, tag="ui")
        self.queue.add(request)
        if not request.wait(self.max_wait):
            raise ResponseTimeout(f"'{command}' was never processed")
        if request.error:
            raise request.error
        return request.reply