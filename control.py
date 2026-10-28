"""
Entry point.

Threads:
  main thread     Qt (QApplication + MainWindow). Qt must own the main thread.
  "control"       asyncio loop: controller, bus, scheduler, CryoBoss socket
  "VNA_vna_0" ... one worker thread per pyvisa instrument (blocking VISA calls)
  short-lived     asyncio.to_thread for file moves, CSV parsing, plotting

Run from the project root:  python control.py
"""
import logging
import sys
from pathlib import Path

from PyQt6.QtWidgets import QApplication

from Control.controller import Controller
import Qt.Qt as qt


def main() -> int:
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(threadName)s %(name)s: %(message)s")
    root = Path(__file__).resolve().parent

    controller = Controller(data_root=root / "data", plots_root=root / "plots")
    controller.start()                       # control loop is up before any window exists

    app = QApplication(sys.argv)
    window = qt.MainWindow(controller)
    window.show()
    try:
        return app.exec()
    finally:
        # graceful: abort jobs, Keithley output off, disconnect, stop the loop
        controller.stop()


if __name__ == "__main__":
    sys.exit(main())
