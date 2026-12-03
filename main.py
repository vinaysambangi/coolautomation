"""Example wiring: start the communication thread, handle the 'Get Devices' button."""
import logging
import time

import configuration
from communication import CommunicationManager
from json_store import JsonStore

store = JsonStore("config.json")
manager = CommunicationManager(store)        # reconnect every 5 s, poll every 6 s, 8 s response timer

def on_get_devices_clicked():
    return configuration.get_devices(store, manager.get_client())

if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    manager.start()
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        manager.stop()