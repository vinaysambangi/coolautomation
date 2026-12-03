import copy
import json
import os
import tempfile
import threading

DEFAULT_PORT = 10102

DEFAULT_DATA = {
    "ip": "",
    "temp_scale": "C",
    "Globalpower": "OFF",
    "lines": {},
    "line": {},
    "units": {},
}


class JsonStore:
    def __init__(self, path):
        self.path = path
        self.lock = threading.RLock()   # hold it while you change `data`
        self.data = {}
        self._last_saved = None
        self.load()

    def load(self):
        with self.lock:
            loaded = {}
            if os.path.exists(self.path):
                with open(self.path, encoding="utf-8") as handle:
                    loaded = json.load(handle)
            self.data = {**copy.deepcopy(DEFAULT_DATA), **loaded}
            self._last_saved = self._dump()

    def save(self):
        """Write the file only when something changed. Returns True if written."""
        with self.lock:
            text = self._dump()
            if text == self._last_saved:
                return False
            self._write_atomic(text)
            self._last_saved = text
            return True

    def snapshot(self):
        """A deep copy that is safe to hand to the UI."""
        with self.lock:
            return copy.deepcopy(self.data)

    def endpoint(self):
        """(ip, port) from the JSON. Port defaults to 10102."""
        with self.lock:
            return self.data.get("ip", ""), int(self.data.get("port", DEFAULT_PORT))

    def _dump(self):
        return json.dumps(self.data, indent=2)

    def _write_atomic(self, text):
        folder = os.path.dirname(os.path.abspath(self.path))
        handle, temp_path = tempfile.mkstemp(dir=folder, suffix=".tmp")
        with os.fdopen(handle, "w", encoding="utf-8") as temp_file:
            temp_file.write(text)
        os.replace(temp_path, self.path)