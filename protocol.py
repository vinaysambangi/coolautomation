"""TCP client and reply parsers for the CoolMaster ASCII I/F."""
import logging
import re
import socket
import threading
import time

log = logging.getLogger(__name__)

DEFAULT_PORT = 10102
DEFAULT_RESPONSE_TIMEOUT = 8.0     # seconds to wait for one complete reply


class CoolMasterError(Exception):
    """Base class for driver errors."""


class ConnectionLost(CoolMasterError):
    """Cannot connect, timeout, or the device closed the socket."""


class ResponseTimeout(CoolMasterError):
    """No complete reply within the response timer. The connection stays open."""


class CommandError(CoolMasterError):
    """The device answered with an error exit code (the connection is still fine)."""

    def __init__(self, command, reply):
        super().__init__(f"'{command}' failed: {reply}")
        self.command = command
        self.reply = reply


# ---------------------------------------------------------------- exit codes
_NUMERIC_ERROR = re.compile(r"^ERROR:\d+$", re.IGNORECASE)

# Verbose exit codes from the PRM (compared in lower case).
_VERBOSE_ERRORS = {
    "no uid", "not strict uid", "bad format", "failed", "line unused",
    "unknown command", "bad hvac line", "bad function", "bad line type",
    "bad parameter", "bad gpio", "sddp disabled", "virtual address in use",
    "bad property", "number of lines exceeded",
    "warning! dip switch state incorrect", "sddp not initialized",
    "collision", "unsupported feature", "incorrect indoor type",
    "incorrect indoor type chosen", "no ack from indoor",
    "time out on receive", "cs error in received message",
    "line init in progress...", "line error", "feed disabled",
    "hdl not initialized", "hdl db overflow", "hdl eth disabled",
    "uid not found", "strict uid not found", "indoor removed", "db overflow",
    "group db overflow", "va db overflow", "fdb5 overflow", "link db overflow",
    "no coolhub line", "auto visibility failed", "link already exists",
    "knx db overflow", "knx not connected", "knx line not started",
}


def classify_reply_line(line):
    """Return 'ok', 'error' or 'data' for one reply line."""
    lowered = line.lower()
    if lowered == "ok" or lowered.startswith("ok,"):
        return "ok"
    if (_NUMERIC_ERROR.match(line) or lowered in _VERBOSE_ERRORS
            or lowered.startswith("modbus error")):
        return "error"
    return "data"


# -------------------------------------------------------------------- client
class CoolMasterClient:
    """One TCP connection. send() is thread safe: one command at a time."""

    def __init__(self, host, port=DEFAULT_PORT, connect_timeout=5.0,
                 response_timeout=DEFAULT_RESPONSE_TIMEOUT):
        self.host = host
        self.port = port
        self.connect_timeout = connect_timeout
        self.response_timeout = response_timeout
        self._sock = None
        self._buffer = ""
        self._io_lock = threading.RLock()

    @property
    def is_connected(self):
        return self._sock is not None

    def connect(self):
        self.close()
        try:
            sock = socket.create_connection((self.host, self.port), timeout=self.connect_timeout)
        except OSError as exc:
            raise ConnectionLost(f"cannot connect to {self.host}:{self.port}: {exc}") from exc
        sock.settimeout(self.response_timeout)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        self._sock = sock
        self._buffer = ""

    def close(self):
        with self._io_lock:
            if self._sock is not None:
                try:
                    self._sock.close()
                except OSError:
                    pass
            self._sock = None
            self._buffer = ""

    def send(self, command):
        """Send one command, return the data lines that came before the exit code.

        Raises CommandError if the exit code is an error, ResponseTimeout if no complete
        reply arrives within the response timer, ConnectionLost on socket problems.
        """
        with self._io_lock:
            if self._sock is None:
                raise ConnectionLost("not connected")
            try:
                self._discard_pending()
                self._write(command)
                return self._read_reply(command)
            except ConnectionLost:
                self.close()
                raise

    # ---- internals
    def _write(self, command):
        try:
            self._sock.sendall((command + "\r\n").encode("ascii"))
        except OSError as exc:
            raise ConnectionLost(f"send failed: {exc}") from exc

    def _discard_pending(self):
        """Throw away stale bytes (late replies, a trailing '>' prompt)."""
        self._buffer = ""
        self._sock.settimeout(0.0)
        try:
            while True:
                if not self._sock.recv(4096):
                    raise ConnectionLost("connection closed by device")
        except BlockingIOError:
            pass
        except OSError as exc:
            raise ConnectionLost(f"receive failed: {exc}") from exc
        finally:
            if self._sock is not None:
                self._sock.settimeout(self.response_timeout)

    def _read_reply(self, command):
        deadline = time.monotonic() + self.response_timeout     # one timer for the whole reply
        data = []
        while True:
            line = self._read_line(deadline)
            if not line or line == command:       # blank line or echo
                continue
            kind = classify_reply_line(line)
            if kind == "ok":
                return data
            if kind == "error":
                raise CommandError(command, line)
            data.append(line)

    def _read_line(self, deadline):
        while "\n" not in self._buffer:
            self._buffer += self._receive_chunk(deadline)
        raw, self._buffer = self._buffer.split("\n", 1)
        return raw.strip().lstrip(">").strip()    # '>' prompt may prefix a line

    def _receive_chunk(self, deadline):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ResponseTimeout("no reply within the response timer")
        self._sock.settimeout(remaining)
        try:
            chunk = self._sock.recv(4096)
        except socket.timeout as exc:
            raise ResponseTimeout("no reply within the response timer") from exc
        except OSError as exc:
            raise ConnectionLost(f"receive failed: {exc}") from exc
        if not chunk:
            raise ConnectionLost("connection closed by device")
        return chunk.decode("ascii", errors="replace")


# ------------------------------------------------------------------- parsers
_UID = re.compile(r"^L\d\.\w+$")
_TEMP = re.compile(r"^-?\d+(?:\.\d+)?[CF]$", re.IGNORECASE)
_DEG = re.compile(r"^deg\s*C/F\s*:?\s*([CcFf])$")
_LINE_TYPE = re.compile(r"^L(\d)\s*:\s*(\S+)")


def parse_deg(lines):
    """`set` reply -> 'C' or 'F' (None if the line is missing)."""
    for line in lines:
        match = _DEG.match(line)
        if match:
            return match.group(1).upper()
    return None


def parse_line_types(lines):
    """`line` reply -> {'L1': 'SA', 'L2': 'DK', 'L3': 'Unused', ...}"""
    types = {}
    for line in lines:
        match = _LINE_TYPE.match(line)
        if match:
            types["L" + match.group(1)] = match.group(2)
    return types


def _to_number(token):
    value = float(token[:-1])                 # drop the C / F suffix
    return int(value) if value.is_integer() else value


def parse_ls_line(line):
    """One `ls+` line -> dict, or None if it is not a unit line.

    Format: UID ON|OFF SET ROOM FAN MODE ERROR FILTER DEMAND
    """
    tokens = line.split()
    if len(tokens) < 9 or not _UID.match(tokens[0]) or tokens[1] not in ("ON", "OFF"):
        return None
    if not (_TEMP.match(tokens[2]) and _TEMP.match(tokens[3])):
        return None
    return {
        "uid": tokens[0],
        "power": tokens[1],
        "set_temp": _to_number(tokens[2]),
        "room_temp": _to_number(tokens[3]),
        "scale": tokens[2][-1].upper(),
        "fan": tokens[4],
        "mode": tokens[5],
        "error": tokens[6],
        "filter": tokens[7] == "#",
        "demand": tokens[8] == "1",
    }


def parse_ls(lines):
    """`ls+` reply -> {uid: row}"""
    rows = {}
    for line in lines:
        row = parse_ls_line(line)
        if row:
            rows[row["uid"]] = row
    return rows


def parse_first_value(lines):
    """First data line of a reply (used for `query` and `lock`), or None."""
    return lines[0] if lines else None