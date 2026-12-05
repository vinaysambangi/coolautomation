import logging  # Provides messages about connections and errors.
import os  # Resolves config.json relative to this Python file.
import time  # Provides sleep() so the main program can stay alive.

from coolautomation.testing import configuration  # Contains device discovery functions.
from coolautomation.communication import CommunicationManager  # Runs TCP and polling.
from coolautomation.controls import Controls  # Adds individual-unit control functions.
from coolautomation.json_store import JsonStore  # Loads and saves device state.

config_path = os.path.join(os.path.dirname(__file__), "config.json")  # Keep config beside this file.
store = JsonStore(config_path)  # Create the shared settings/state store.
manager = CommunicationManager(store)  # Create the TCP worker using that store.
controls = Controls(  # Send UI controls through the same worker queue as TCP polling.
    store, manager.queue, connected=lambda: manager.is_connected
)


def configure_from_ui(ui_config: dict) -> None:
    """Apply UI settings to the store.

    Args:
        ui_config: Dictionary with `temperature_unit` and `polling_interval` values.

    Returns:
        None. The store is updated; invalid settings raise an error.
    """
    if not isinstance(ui_config, dict):  # Reject values that do not match the UI contract.
        raise TypeError(f"Expected ui_config to be a dict, got {type(ui_config).__name__}")
    store.set_ui_config(ui_config)  # Validate the values and apply them to the driver.


def on_get_devices_clicked():
    """Handle the UI's Get Devices action.

    Returns:
        A copy of the JSON data after discovering devices.
    """
    return configuration.get_devices(store, manager.get_client())  # Queue discovery commands.


def on_refresh_clicked():
    """Handle the UI refresh button without rediscovering lines or units.

    Returns:
        List of queued live-state poll requests.
    """
    return manager.refresh()  # Queue ls+ and already-known swing/lock state queries.


def start(ui_config=None):
    """Apply UI settings if given, then start the communication thread.

    Args:
        ui_config: Optional dictionary supplied by the host UI.

    Returns:
        None. The manager runs in a background thread.
    """
    if ui_config is not None:  # Keep defaults when the host did not pass settings.
        configure_from_ui(ui_config)  # Apply the UI's temperature and polling choices.
    manager.start()  # Start connecting and polling over TCP.


if __name__ == "__main__":  # Run this block only when this file starts the program.
    logging.basicConfig(  # Configure readable messages for the console.
        level=logging.INFO,  # Show informational messages and more serious ones.
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",  # Add time and source.
    )
    start()  # Start the driver with default UI settings when run directly.
    try:  # Keep the main thread alive while the communication worker runs.
        while True:  # Continue until the user interrupts the program.
            time.sleep(1)  # Avoid consuming CPU in an empty loop.
    except KeyboardInterrupt:  # Handle Ctrl+C as a normal shutdown request.
        manager.stop()  # Stop the worker and close its TCP connection.
