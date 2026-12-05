"""Load and save device state, and translate settings supplied by the UI."""

import copy  # Makes independent copies so callers do not accidentally share mutable data.
import json  # Converts between Python dictionaries and JSON text.
import os  # Checks files and resolves the folder where the JSON lives.
import tempfile  # Creates a temporary file for safe saving.
import threading  # Protects shared state when multiple threads access it.

DEFAULT_PORT = 10102  # TCP port used by CoolMaster when no port is configured.

# These are the device details and state values kept in config.json.
DEFAULT_DATA = {
    "ip": "",  # IP address of the CoolMaster TCP device.
    "temp_scale": "C",  # Unit label used when displaying temperatures.
    "Globalpower": "OFF",  # Derived value: ON if any discovered unit is on.
    "lines": {},  # Discovered lines and their brand descriptions.
    "line": {},  # Derived summary of units grouped by line.
    "units": {},  # Discovered unit details and current states.
}

# These values come from the host application's configuration UI, not config.json.
DEFAULT_UI_CONFIG = {
    "temperature_unit": 0,  # UI choice: 0 means Celsius; 1 means Fahrenheit.
    "polling_interval": 0,  # UI choice: 0=10s, 1=20s, 2=40s, 3/4=60s.
}

# Human-readable labels and their numeric values for a UI configuration form.
UI_SETTING_CHOICES = {
    "temperature_unit": {"Celsius": 0, "Fahrenheit": 1},  # Temperature display options.
    "polling_interval": {  # Poll period choices shown by the UI.
        "10 seconds": 0,
        "20 seconds": 1,
        "40 seconds": 2,
        "60 seconds": 3,
        "1 minute": 4,
    },
}


class JsonStore:
    """Owns the shared device data and the two runtime settings supplied by the UI."""

    def __init__(self, path, ui_config=None):
        """Create a store.

        Args:
            path: File path for the persistent device-state JSON.
            ui_config: Optional dictionary of values received from the UI.

        Returns:
            Nothing. The new object is initialized in place.
        """
        self.path = path  # Remember which JSON file should be loaded and saved.
        self.lock = threading.RLock()  # Allows safe nested access from multiple threads.
        self.data = {}  # Will contain device settings and state loaded from JSON.
        self.ui_config = copy.deepcopy(DEFAULT_UI_CONFIG)  # Keep a separate copy of UI values.
        self._last_saved = None  # Stores last written JSON text to avoid unnecessary writes.
        self.load()  # Read existing state or initialize from defaults.
        if ui_config is not None:  # Use UI values if the caller supplied them.
            self.set_ui_config(ui_config)
        else:  # Otherwise use the default UI temperature unit.
            self._apply_temperature_scale()

    def load(self):
        """Read JSON from disk and merge it with defaults.

        Returns:
            None. Replaces this object's `data` dictionary.
        """
        with self.lock:  # Keep other threads from reading while data is replaced.
            loaded = {}  # Start empty when no JSON file exists yet.
            if os.path.exists(self.path):  # Only try to open a file that exists.
                with open(self.path, encoding="utf-8") as handle:  # Open JSON as Unicode text.
                    loaded = json.load(handle)  # Parse file text into Python values.
            self.data = {**copy.deepcopy(DEFAULT_DATA), **loaded}  # Saved values override defaults.
            self._last_saved = self._dump()  # Record current contents as the saved baseline.
            
    def save(self):
        """Write changed device data to JSON.

        Returns:
            True if the file was written; False if the contents were unchanged.
        """
        with self.lock:  # Make the comparison and write one protected operation.
            text = self._dump()  # Convert the current data dictionary into JSON text.
            if text == self._last_saved:  # Do not rewrite an unchanged file.
                return False  # Tell the caller that no file update was needed.
            self._write_atomic(text)  # Replace the JSON file safely.
            self._last_saved = text  # Remember the version that was just written.
            return True  # Tell the caller that the file changed.

    def snapshot(self):
        """Return a deep copy of the current data for safe use by a UI.

        Returns:
            An independent dictionary containing the current device data.
        """
        with self.lock:  # Prevent a simultaneous state update during copying.
            return copy.deepcopy(self.data)  # Nested dictionaries are copied too.

    def endpoint(self):
        """Get the TCP host and port.

        Returns:
            A pair `(ip_address, port_number)`.
        """
        with self.lock:  # Read both related values consistently.
            return self.data.get("ip", ""), int(self.data.get("port", DEFAULT_PORT))

    def temperature_scale(self):
        """Translate the UI temperature choice into the display suffix.

        Returns:
            "C" for Celsius or "F" for Fahrenheit.
        """
        with self.lock:  # Protect the UI settings dictionary while reading.
            return "F" if int(self.ui_config["temperature_unit"]) == 1 else "C"

    def polling_interval(self):
        """Convert the UI polling choice into a duration in seconds.

        Returns:
            10, 20, 40, or 60 depending on the selected UI value.
        """
        with self.lock:  # Copy the choice while holding the lock.
            choice = self.ui_config["polling_interval"]
        return self._polling_seconds(choice)  # Convert numeric or text choice to seconds.

    @staticmethod
    def _polling_seconds(choice):
        """Translate a UI polling choice into seconds.

        Args:
            choice: Numeric option 0-4, or a supported text label.

        Returns:
            The selected polling duration in seconds.

        Raises:
            ValueError: If the UI supplied an unknown choice.
        """
        if isinstance(choice, str):  # UI frameworks sometimes return choices as strings.
            choice = choice.strip().lower()  # Ignore surrounding spaces and letter case.
            if choice in ("1 min", "1min", "1 minute", "60 sec", "60sec", "60 seconds"):
                return 60  # Accept common labels for the one-minute option.
            try:  # A string such as "2" may still represent numeric option 2.
                choice = int(choice)  # Convert that string to an integer.
            except ValueError as exc:  # Report invalid input instead of silently choosing a value.
                raise ValueError(f"Invalid polling interval choice: {choice!r}") from exc
        intervals = {0: 10, 1: 20, 2: 40, 3: 60, 4: 60}  # UI option to seconds mapping.
        try:  # Validate the option and return the matching duration.
            return intervals[int(choice)]  # `int` also accepts numeric values like 2.0.
        except (KeyError, TypeError, ValueError) as exc:  # Handle unknown or malformed choices.
            raise ValueError(f"Invalid polling interval choice: {choice!r}") from exc

    def set_ui_config(self, ui_config):
        """Validate and apply settings passed from the UI.

        Args:
            ui_config: Dictionary containing `temperature_unit` and/or `polling_interval`.

        Returns:
            None. Updates this object's runtime settings and saved temperature label.

        Raises:
            TypeError: If `ui_config` is not a dictionary.
            ValueError: If a selected value is invalid.
        """
        if not isinstance(ui_config, dict):  # The UI handoff is defined as a dictionary.
            raise TypeError("UI configuration must be a dictionary")
        with self.lock:  # Keep setting changes together.
            updated = {**self.ui_config, **ui_config}  # Preserve defaults for omitted values.
            updated["temperature_unit"] = int(updated["temperature_unit"])  # Normalize UI value.
            if updated["temperature_unit"] not in (0, 1):  # Only these two UI choices are valid.
                raise ValueError("temperature_unit must be 0 (Celsius) or 1 (Fahrenheit)")
            self._polling_seconds(updated["polling_interval"])  # Validate the interval choice.
            self.ui_config = updated  # Replace runtime UI settings after validation succeeds.
            self._apply_temperature_scale()  # Reflect the chosen unit in device-state JSON.

    def _apply_temperature_scale(self):
        """Copy the UI-selected temperature unit into persistent device state.

        Returns:
            None. Saves the data if the temperature label changed.
        """
        with self.lock:  # This is safe when called from another locked method (RLock).
            self.data["temp_scale"] = self.temperature_scale()  # Store "C" or "F" for display.
            self.save()  # Persist the new label only if it differs from the saved data.

    def _dump(self):
        """Convert the current device data to formatted JSON text.

        Returns:
            A JSON string with two-space indentation.
        """
        return json.dumps(self.data, indent=2)  # Serialize Python values as readable JSON.

    def _write_atomic(self, text):
        """Write JSON through a temporary file, then replace the old file.

        Args:
            text: Complete JSON text to write.

        Returns:
            None. Replaces the file at `self.path`.
        """
        folder = os.path.dirname(os.path.abspath(self.path))  # Find the destination folder.
        handle, temp_path = tempfile.mkstemp(dir=folder, suffix=".tmp")  # Create temp file there.
        with os.fdopen(handle, "w", encoding="utf-8") as temp_file:  # Turn its handle into a file.
            temp_file.write(text)  # Write the complete new JSON before replacing the old one.
        os.replace(temp_path, self.path)  # Atomically move the complete temp file into place.
