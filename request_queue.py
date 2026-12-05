"""Store TCP commands in FIFO order so only one worker sends them at a time."""

import logging  # Logs callback failures without stopping the queue worker.
import threading  # Provides events and locks for communication between threads.
from collections import deque  # Efficient queue where items are added at the end and removed first.

from coolautomation.testing.protocol import ResponseTimeout  # Error raised if a queued caller waits too long.

log = logging.getLogger(__name__)  # Label messages with this module's name.


class Request:
    """One command, its eventual reply/error, and an optional completion callback."""

    def __init__(self, command, on_done=None, tag="poll"):
        """Create a request that has not yet been processed.

        Args:
            command: Text to send to the CoolMaster, such as "ls+".
            on_done: Optional function called with this request after it completes.
            tag: Category used to identify polling, control, or UI requests.

        Returns:
            Nothing. Initializes a Request object.
        """
        self.command = command  # Save the protocol command to send.
        self.on_done = on_done  # Save callback for state updates or UI notification.
        self.tag = tag  # Used by polling logic to identify already queued poll work.
        self.reply = None  # Will hold returned data lines after a successful command.
        self.error = None  # Will hold an exception if the command fails.
        self.meta = {}  # Holds values control callbacks need after the command finishes.
        self._done = threading.Event()  # Lets callers wait until this request finishes.

    def finish(self, reply=None, error=None):
        """Record a request result and wake any caller waiting for it.

        Args:
            reply: Data lines from a successful device reply.
            error: Exception describing a failed command.

        Returns:
            None. Updates this request and calls its callback if present.
        """
        self.reply = reply  # Store the returned data, or None on error.
        self.error = error  # Store the error, or None on success.
        self._done.set()  # Wake threads blocked in wait().
        if self.on_done:  # Callbacks are optional.
            try:  # Keep a bad callback from stopping the queue worker.
                self.on_done(self)  # Pass the completed request to its callback.
            except Exception:  # A callback error should be logged, not hidden.
                log.exception("callback of '%s' failed", self.command)  # Include traceback.

    def wait(self, timeout=None):
        """Wait for finish() to be called.

        Args:
            timeout: Maximum seconds to wait, or None to wait indefinitely.

        Returns:
            True if the request finished; False if the wait timed out.
        """
        return self._done.wait(timeout)  # Delegate waiting to Python's Event object.


class RequestQueue:
    """Thread-safe FIFO queue of Request objects."""

    def __init__(self):
        """Create an empty queue and its thread coordination condition."""
        self._items = deque()  # Holds requests in the order they were added.
        self._changed = threading.Condition()  # Protects the deque and coordinates waiters.

    def add(self, request):
        """Append one request to the end of the queue.

        Args:
            request: Request object to enqueue.

        Returns:
            None.
        """
        with self._changed:  # Lock the queue while changing its contents.
            self._items.append(request)  # Keep FIFO order by adding at the end.
            self._changed.notify()  # Wake a worker waiting for new work.

    def add_many(self, requests):
        """Append multiple requests while preserving their order.

        Args:
            requests: Iterable of Request objects.

        Returns:
            None.
        """
        with self._changed:  # Protect the queue from simultaneous changes.
            self._items.extend(requests)  # Add each request to the end.
            self._changed.notify()  # Notify a waiting worker that work is available.

    def take_first(self, wait=0.0):
        """Remove and return the oldest request.

        Args:
            wait: Maximum seconds to wait when the queue is empty.

        Returns:
            The next Request, or None if the queue remains empty.
        """
        with self._changed:  # Hold the queue lock while checking and removing.
            if not self._items and wait:  # Wait only when requested and no work exists.
                self._changed.wait(wait)  # Release lock while waiting, then reacquire it.
            return self._items.popleft() if self._items else None  # Remove FIFO item or return None.

    def has_tag(self, tag):
        """Check whether any queued request has the supplied tag.

        Args:
            tag: Category string such as "poll".

        Returns:
            True if at least one queued request matches; otherwise False.
        """
        with self._changed:  # Prevent concurrent queue edits during the scan.
            return any(item.tag == tag for item in self._items)  # Stop at first match.

    def fail_all(self, error):
        """Remove queued requests and finish each one with the same error.

        Args:
            error: Exception to assign to each pending request.

        Returns:
            None. Waiting callers are woken by each request's finish().
        """
        with self._changed:  # Lock while copying and emptying the shared queue.
            pending = list(self._items)  # Copy requests before clearing the deque.
            self._items.clear()  # Leave no queued work behind.
        for request in pending:  # Finish outside the queue lock to avoid blocking queue use.
            request.finish(error=error)  # Notify each request's caller of the failure.

    def __len__(self):
        """Return the number of requests currently waiting in the queue."""
        with self._changed:  # Read the deque safely.
            return len(self._items)  # Return its current item count.


class QueuedClient:
    """Provide send() while routing commands through a RequestQueue."""

    def __init__(self, queue, max_wait=120.0):
        """Create a queue-backed client.

        Args:
            queue: RequestQueue used to send each command.
            max_wait: Maximum seconds a caller waits for processing.

        Returns:
            Nothing. Initializes a QueuedClient object.
        """
        self.queue = queue  # Keep the shared queue used by CommunicationManager.
        self.max_wait = max_wait  # Save the caller's maximum wait duration.

    def send(self, command):
        """Queue a command and wait for its response.

        Args:
            command: CoolMaster command text.

        Returns:
            List of response data lines.

        Raises:
            ResponseTimeout: If no worker processes the request before max_wait.
            Exception: The original request error if the device command failed.
        """
        request = Request(command, tag="ui")  # Mark this as a user-initiated request.
        self.queue.add(request)  # Append it behind previously queued work.
        if not request.wait(self.max_wait):  # Wait until the worker calls finish().
            raise ResponseTimeout(f"'{command}' was never processed")  # Report queue wait timeout.
        if request.error:  # A completed request can still contain an error.
            raise request.error  # Give the original failure to the caller.
        return request.reply  # Successful command returns its data lines.
