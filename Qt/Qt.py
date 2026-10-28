"""
Qt front-end.

Runs on the main thread (Qt requires its GUI on the thread that created
QApplication, and on macOS that must be the process's main thread). It
holds no instrument state: every button becomes controller.submit(...),
and everything shown comes from bus events delivered through a Qt signal.
"""
from __future__ import annotations

import html
from datetime import datetime

from PyQt6.QtCore import QObject, Qt, pyqtSignal
from PyQt6.QtWidgets import (
    QCheckBox, QDoubleSpinBox, QFrame, QGridLayout, QGroupBox, QHBoxLayout, QLabel,
    QLineEdit, QMainWindow, QMessageBox, QPushButton, QScrollArea, QSpinBox,
    QTabWidget, QTextEdit, QVBoxLayout, QWidget,
)

try:
    import pyqtgraph as pg
except ImportError:          # live plot is optional
    pg = None

from Control.controller import FRONTEND_TOPICS
from Control.socket_workers import KeithleyConfig
from Control.tasks import RTTask, VNATask

LEVEL_COLORS = {"info": "white", "ok": "lightgreen", "warn": "orange",
                "error": "#ff6b6b", "debug": "gray"}
MACHINE_NAMES = {"vna": "VNA", "keithley": "Keithley", "cryo": "CryoBoss"}


class ControlBridge(QObject):
    """
    Lives in the GUI thread. The controller calls `event.emit` from ITS thread;
    because the receiver lives in another thread, Qt queues the call and runs
    the slot on the GUI thread. That is the whole thread-crossing mechanism.
    """
    event = pyqtSignal(str, object)


def _dspin(lo, hi, decimals, value, suffix="", step=None) -> QDoubleSpinBox:
    s = QDoubleSpinBox()
    s.setRange(lo, hi)
    s.setDecimals(decimals)
    s.setValue(value)
    if suffix:
        s.setSuffix(suffix)
    if step is not None:
        s.setSingleStep(step)
    return s


def _ispin(lo, hi, value) -> QSpinBox:
    s = QSpinBox()
    s.setRange(lo, hi)
    s.setValue(value)
    return s


# ============================================================
# Scheduled task list (rebuilt from control.state snapshots)
# ============================================================

class TaskBox(QFrame):
    def __init__(self, snap: dict, order: int, on_delete):
        super().__init__()
        self.setObjectName("TaskBox")
        self.setFrameShape(QFrame.Shape.StyledPanel)
        running = snap["status"] == "running"

        layout = QHBoxLayout(self)
        label = QLabel(f"[{order:02d}] {snap['machine'].upper()} {'(RUNNING) ' if running else ''}"
                       f"{snap['text']}")
        label.setStyleSheet("font-family: 'Courier New', monospace; font-size: 12px;")
        layout.addWidget(label, stretch=1)

        btn = QPushButton("✕")
        btn.setFixedSize(24, 24)
        btn.setCursor(Qt.CursorShape.PointingHandCursor)
        btn.setEnabled(not running)
        btn.setToolTip("Running tasks are stopped with Abort" if running else "Remove task")
        btn.clicked.connect(lambda: on_delete(snap["id"]))
        layout.addWidget(btn)

        border = "#27ae60" if running else "#34495e"
        self.setStyleSheet(f"""
            #TaskBox {{ background-color: #ffffff; border: 2px solid {border};
                        border-radius: 8px; margin-bottom: 5px; }}
            QPushButton {{ background-color: #e74c3c; color: white; border-radius: 12px;
                           font-weight: bold; }}
            QPushButton:hover {{ background-color: #c0392b; }}
            QPushButton:disabled {{ background-color: #bdc3c7; }}
        """)


class SchedulerDisplay(QScrollArea):
    def __init__(self, on_delete):
        super().__init__()
        self._on_delete = on_delete
        self.setWidgetResizable(True)
        self._container = QWidget()
        self._layout = QVBoxLayout(self._container)
        self._layout.setAlignment(Qt.AlignmentFlag.AlignTop)
        self.setWidget(self._container)

    def set_tasks(self, snaps: list[dict]) -> None:
        while self._layout.count():
            w = self._layout.takeAt(0).widget()
            if w is not None:
                w.deleteLater()
        for i, snap in enumerate(snaps, start=1):
            self._layout.addWidget(TaskBox(snap, i, self._on_delete))


# ============================================================
# Main window
# ============================================================

class MainWindow(QMainWindow):

    def __init__(self, controller):
        super().__init__()
        self.controller = controller
        self._running: list[str] = []
        self._rt_x: list[float] = []
        self._rt_y: list[float] = []

        self.setWindowTitle("Cryo Measurement Control")
        self.resize(1600, 950)

        root = QWidget()
        layout = QHBoxLayout(root)
        layout.addWidget(self._build_left(), stretch=0)
        layout.addWidget(self._build_center(), stretch=1)
        layout.addWidget(self._build_right(), stretch=0)
        self.setCentralWidget(root)

        self.bridge = ControlBridge()
        self.bridge.event.connect(self.on_event)
        controller.attach_frontend(self.bridge.event.emit, FRONTEND_TOPICS)

    # ---------------- layout ----------------
    def _build_left(self) -> QWidget:
        panel = QWidget()
        panel.setFixedWidth(360)
        layout = QVBoxLayout(panel)

        conn = QGroupBox("Connections")
        grid = QGridLayout(conn)
        self.in_vna = QLineEdit("10.1.199.8")
        self.in_cryo = QLineEdit("10.1.197.100")
        self.in_cryo_port = _ispin(1, 65535, 60770)
        self.in_keithley = QLineEdit("10.1.197.65")
        self.status_labels: dict[str, QLabel] = {}

        row = 0
        for machine, field in (("vna", self.in_vna), ("cryo", self.in_cryo),
                               ("keithley", self.in_keithley)):
            status = QLabel("● disconnected")
            status.setStyleSheet("color: gray;")
            self.status_labels[machine] = status
            grid.addWidget(QLabel(f"<b>{MACHINE_NAMES[machine]}</b>"), row, 0)
            grid.addWidget(status, row, 1, 1, 2)
            row += 1
            grid.addWidget(field, row, 0, 1, 3)
            row += 1
            if machine == "cryo":
                grid.addWidget(QLabel("port"), row, 0)
                grid.addWidget(self.in_cryo_port, row, 1, 1, 2)
                row += 1
            b_con, b_dis = QPushButton("Connect"), QPushButton("Disconnect")
            b_con.clicked.connect(lambda _=False, m=machine: self.connect_machine(m))
            b_dis.clicked.connect(lambda _=False, m=machine:
                                  self.controller.submit("disconnect", machine=m))
            grid.addWidget(b_con, row, 0, 1, 2)
            grid.addWidget(b_dis, row, 2)
            row += 1
        layout.addWidget(conn)

        sched = QGroupBox("Scheduler")
        v = QVBoxLayout(sched)
        b_start = QPushButton("Start scheduler")
        b_start.clicked.connect(lambda: self.controller.submit("start_scheduler"))
        b_stop = QPushButton("Stop scheduler")
        b_stop.clicked.connect(lambda: self.controller.submit("stop_scheduler"))
        b_abort = QPushButton("Abort running tasks")
        b_abort.setStyleSheet("background-color: #c0392b; color: white; font-weight: bold;")
        b_abort.clicked.connect(lambda: self.controller.submit("abort"))
        for b in (b_start, b_stop, b_abort):
            v.addWidget(b)
        self.lbl_scheduler = QLabel("Scheduler: stopped")
        v.addWidget(self.lbl_scheduler)
        layout.addWidget(sched)

        cycle = QGroupBox("Cooling cycle")
        g = QGridLayout(cycle)
        self.chk_auto_cycle = QCheckBox("Auto-start when above all VNA windows")
        self.spin_cycle_done = _dspin(0, 1e6, 1, 150.0, " mK")
        self.chk_auto_cycle.toggled.connect(self._send_auto_cycle)
        self.spin_cycle_done.editingFinished.connect(self._send_auto_cycle)
        b_cycle = QPushButton("Start cooling cycle now")
        b_cycle.clicked.connect(self._confirm_cycle)
        self.lbl_cooling = QLabel("")
        g.addWidget(self.chk_auto_cycle, 0, 0, 1, 2)
        g.addWidget(QLabel("Cooling done below"), 1, 0)
        g.addWidget(self.spin_cycle_done, 1, 1)
        g.addWidget(b_cycle, 2, 0, 1, 2)
        g.addWidget(self.lbl_cooling, 3, 0, 1, 2)
        layout.addWidget(cycle)

        layout.addStretch()
        return panel

    def _build_center(self) -> QWidget:
        panel = QWidget()
        layout = QVBoxLayout(panel)

        status = QGridLayout()
        self.lbl_temp = QLabel("Stage: --- mK")
        self.lbl_temp.setStyleSheet("font-size: 18px; font-weight: bold;")
        self.lbl_magnet = QLabel("Magnet: --- K")
        self.lbl_magnet.setStyleSheet("font-size: 15px;")
        self.lbl_res = QLabel("Resistance: --- Ω")
        self.lbl_res.setStyleSheet("font-size: 18px; font-weight: bold;")
        status.addWidget(self.lbl_temp, 0, 0)
        status.addWidget(self.lbl_res, 0, 1)
        status.addWidget(self.lbl_magnet, 1, 0)
        layout.addLayout(status)

        if pg is not None:
            self.plot = pg.PlotWidget()
            self.plot.setLabel("bottom", "Temperature", units="mK")
            self.plot.setLabel("left", "Resistance", units="Ω")
            self.plot.showGrid(x=True, y=True)
            self.rt_curve = self.plot.plot([], [], symbol="o", symbolSize=5, pen=pg.mkPen(width=2))
            layout.addWidget(self.plot, stretch=1)
        else:
            self.rt_curve = None
            layout.addWidget(QLabel("(install pyqtgraph for the live R(T) plot)"))

        layout.addWidget(QLabel("<b>Console</b>"))
        self.console = QTextEdit()
        self.console.setReadOnly(True)
        self.console.setStyleSheet("background-color: #1e1e1e; font-family: monospace;")
        layout.addWidget(self.console, stretch=1)
        return panel

    def _build_right(self) -> QWidget:
        panel = QWidget()
        panel.setFixedWidth(440)
        layout = QVBoxLayout(panel)

        tabs = QTabWidget()
        tabs.addTab(self._build_vna_form(), "VNA sweep")
        tabs.addTab(self._build_rt_form(), "R(T) Keithley")
        layout.addWidget(tabs)

        layout.addWidget(QLabel("<b>Scheduled tasks</b>"))
        self.scheduler_ui = SchedulerDisplay(
            lambda task_id: self.controller.submit("remove_task", task_id=task_id))
        layout.addWidget(self.scheduler_ui, stretch=1)
        return panel

    def _build_vna_form(self) -> QWidget:
        w = QWidget()
        g = QGridLayout(w)
        self.v_start = _dspin(0, 1000, 4, 1.0, " GHz")
        self.v_stop = _dspin(0, 1000, 4, 8.0, " GHz")
        self.v_scans = _ispin(1, 10_000, 30)
        self.v_if = _dspin(1, 1e7, 1, 500.0, " Hz")
        self.v_pstart = _dspin(-200, 50, 2, -45.0, " dB")
        self.v_pstop = _dspin(-200, 50, 2, -15.0, " dB")
        self.v_points = _ispin(2, 1_000_001, 20001)
        self.v_from = _dspin(0, 1e9, 1, 150.0, " mK")
        self.v_to = _dspin(0, 1e9, 1, 200.0, " mK")
        self.v_folder = QLineEdit("")
        self.v_folder.setPlaceholderText("empty = built from parameters + temperatures")
        self.v_download = QCheckBox("Download data from VNA")
        self.v_download.setChecked(True)
        self.v_plot = QCheckBox("Generate plots")
        self.v_plot.setChecked(True)

        rows = [("Frequency start", self.v_start), ("Frequency stop", self.v_stop),
                ("Scans (sub-bands / power steps)", self.v_scans), ("IF bandwidth", self.v_if),
                ("Power (freq sweep) / start power", self.v_pstart),
                ("Stop power (power sweep only)", self.v_pstop), ("Points per scan", self.v_points),
                ("Run from temperature", self.v_from), ("Run to temperature", self.v_to),
                ("Local folder name", self.v_folder)]
        for i, (text, widget) in enumerate(rows):
            g.addWidget(QLabel(text), i, 0)
            g.addWidget(widget, i, 1)
        n = len(rows)
        g.addWidget(self.v_download, n, 0, 1, 2)
        g.addWidget(self.v_plot, n + 1, 0, 1, 2)
        b_freq = QPushButton("Schedule a freq sweep")
        b_freq.clicked.connect(lambda: self.add_vna_task("freq_sweep"))
        b_pow = QPushButton("Schedule a power sweep")
        b_pow.clicked.connect(lambda: self.add_vna_task("power_sweep"))
        g.addWidget(b_freq, n + 2, 0, 1, 2)
        g.addWidget(b_pow, n + 3, 0, 1, 2)
        return w

    def _build_rt_form(self) -> QWidget:
        w = QWidget()
        g = QGridLayout(w)
        self.r_name = QLineEdit("sample_RT")
        self.r_start = _dspin(-1e9, 1e9, 3, 100.0, " mK")
        self.r_stop = _dspin(-1e9, 1e9, 3, 300.0, " mK")
        self.r_current = _dspin(-1.0, 1.0, 12, 1e-6, " A", step=1e-6)
        self.r_vlim = _dspin(0.001, 200.0, 6, 1.0, " V")
        self.r_nplc = _dspin(0.0005, 15, 4, 1.0)
        self.r_block = _dspin(0.1, 3600.0, 2, 10.0, " s")
        self.r_4w = QCheckBox("4-wire sensing")
        self.r_4w.setChecked(True)
        self.r_ocomp = QCheckBox("Offset compensation")
        self.r_ocomp.setChecked(True)
        self.r_readback = QCheckBox("Source readback")
        self.r_rear = QCheckBox("Rear terminals")
        self.r_rear.setChecked(True)
        self.r_plot = QCheckBox("Generate plots")
        self.r_plot.setChecked(True)

        rows = [("Task name", self.r_name), ("Start temperature", self.r_start),
                ("Stop temperature", self.r_stop), ("Source current", self.r_current),
                ("Voltage limit", self.r_vlim), ("NPLC", self.r_nplc),
                ("Block duration", self.r_block)]
        for i, (text, widget) in enumerate(rows):
            g.addWidget(QLabel(text), i, 0)
            g.addWidget(widget, i, 1)
        n = len(rows)
        for j, chk in enumerate((self.r_4w, self.r_ocomp, self.r_readback, self.r_rear, self.r_plot)):
            g.addWidget(chk, n + j, 0, 1, 2)
        b_add = QPushButton("Add R(T) task")
        b_add.clicked.connect(self.add_rt_task)
        g.addWidget(b_add, n + 5, 0, 1, 2)
        return w

    # ---------------- user actions ----------------
    def connect_machine(self, machine: str) -> None:
        if machine == "vna":
            self.controller.submit("connect", machine="vna", resource=self.in_vna.text())
        elif machine == "keithley":
            self.controller.submit("connect", machine="keithley", resource=self.in_keithley.text())
        else:
            self.controller.submit("connect", machine="cryo", resource=self.in_cryo.text(),
                                   port=self.in_cryo_port.value())

    def add_vna_task(self, kind: str) -> None:
        try:
            task = VNATask(
                kind=kind, start_ghz=self.v_start.value(), stop_ghz=self.v_stop.value(),
                scans=self.v_scans.value(), if_hz=self.v_if.value(),
                start_power_db=self.v_pstart.value(), stop_power_db=self.v_pstop.value(),
                points=self.v_points.value(), from_mk=self.v_from.value(), to_mk=self.v_to.value(),
                download=self.v_download.isChecked(), plot=self.v_plot.isChecked(),
                folder_name=self.v_folder.text().strip())
        except ValueError as e:
            QMessageBox.warning(self, "Invalid task", str(e))
            return
        self.controller.submit("add_task", task=task)

    def add_rt_task(self) -> None:
        try:
            cfg = KeithleyConfig(
                source_current_a=self.r_current.value(), voltage_limit_v=self.r_vlim.value(),
                nplc=self.r_nplc.value(), four_wire=self.r_4w.isChecked(),
                offset_compensation=self.r_ocomp.isChecked(),
                source_readback=self.r_readback.isChecked(), rear_terminals=self.r_rear.isChecked())
            task = RTTask(config=cfg, start_mk=self.r_start.value(), stop_mk=self.r_stop.value(),
                          block_s=self.r_block.value(), name=self.r_name.text().strip(),
                          plot=self.r_plot.isChecked())
        except ValueError as e:
            QMessageBox.warning(self, "Invalid task", str(e))
            return
        self.controller.submit("add_task", task=task)

    def _send_auto_cycle(self) -> None:
        self.controller.submit("set_auto_cycle", enabled=self.chk_auto_cycle.isChecked(),
                               done_below_mk=self.spin_cycle_done.value())

    def _confirm_cycle(self) -> None:
        r = QMessageBox.question(self, "Start cooling cycle",
                                 "Send 'Start MC' to CryoBoss now?")
        if r == QMessageBox.StandardButton.Yes:
            self.controller.submit("start_cycle")

    # ---------------- events from the controller ----------------
    def log(self, text: str, level: str = "info") -> None:
        color = LEVEL_COLORS.get(level, "white")
        stamp = datetime.now().strftime("%H:%M:%S")
        self.console.append(f'<span style="color:{color};">{stamp} | {html.escape(text)}</span>')

    def on_event(self, topic: str, p: object) -> None:
        handler = getattr(self, "_on_" + topic.replace(".", "_"), None)
        if handler is not None:
            handler(p)

    def _on_control_log(self, p):
        self.log(p["msg"], p.get("level", "info"))

    def _on_control_state(self, p):
        self._running = p["running"]
        self.scheduler_ui.set_tasks(p["tasks"])
        running = ", ".join(MACHINE_NAMES[m] for m in p["running"]) or "nothing"
        self.lbl_scheduler.setText(
            f"Scheduler: {'running' if p['scheduler_running'] else 'stopped'} | busy: {running}")
        self.lbl_cooling.setText("cooling in progress..." if p["cooling"] else "")
        for machine, label in self.status_labels.items():
            on = machine in p["connected"]
            label.setText("● connected" if on else "● disconnected")
            label.setStyleSheet(f"color: {'#27ae60' if on else 'gray'};")
        # keep the checkbox in sync without echoing a command back
        self.chk_auto_cycle.blockSignals(True)
        self.chk_auto_cycle.setChecked(p["auto_cycle"])
        self.chk_auto_cycle.blockSignals(False)

    def _on_control_rt_points(self, p):
        if p["reset"]:
            self._rt_x.clear()
            self._rt_y.clear()
        for t, r in p["points"]:
            self._rt_x.append(t)
            self._rt_y.append(r)
        if self._rt_y:
            self.lbl_res.setText(f"Resistance: {self._rt_y[-1]:.6g} Ω")
        if self.rt_curve is not None:
            self.rt_curve.setData(self._rt_x, self._rt_y)

    def _on_cryo_temperature(self, p):
        self.lbl_temp.setText(f"Stage: {p['mk_temp'] * 1000:.1f} mK")
        self.lbl_magnet.setText(f"Magnet: {p['magnet_temp']:.3f} K")

    def _on_cryo_cycle_started(self, p):
        self.log("CryoBoss acknowledged cycle start", "ok")

    def _on_instrument_connected(self, p):
        idn = p.get("idn")
        self.log(f"{MACHINE_NAMES.get(p['machine_id'], p['machine_id'])} connected"
                 + (f": {idn}" if idn else ""), "ok")

    def _on_instrument_disconnected(self, p):
        reason = p.get("reason")
        self.log(f"{MACHINE_NAMES.get(p['machine_id'], p['machine_id'])} disconnected"
                 + (f" ({reason})" if reason else ""), "warn" if reason else "info")

    def _on_instrument_error(self, p):
        self.log(f"{p['machine_id']} [{p['stage']}]: {p['msg']}", "error")

    def _on_instrument_progress(self, p):
        self.log(f"{p['machine_id']}: {p['msg']}")

    def _on_instrument_folder_creation(self, p):
        self.log(f"VNA working dir: {p['path']}")

    def _on_instrument_scan_completed(self, p):
        self.log(f"scan saved: {p['filename']} ({p['elapsed_s']:.1f} s)")

    def _on_instrument_configured(self, p):
        c = p["config"]
        self.log(f"Keithley configured: I={c['source_current_a']:g} A, "
                 f"Vlim={c['voltage_limit_v']:g} V, NPLC={c['nplc']:g}, "
                 f"output {'ON' if p['output_on'] else 'OFF'}")

    def _on_instrument_output(self, p):
        self.log(f"Keithley output {'ON' if p['on'] else 'OFF'}")

    def _on_instrument_measurement_completed(self, p):
        if p.get("overflow_count"):
            self.log(f"block had {p['overflow_count']} overflow readings", "warn")

    # ---------------- closing ----------------
    def closeEvent(self, event):
        if self._running:
            r = QMessageBox.question(
                self, "Measurement running",
                "A measurement is running. Closing aborts it, turns the Keithley output off "
                "and disconnects all instruments. Close anyway?")
            if r != QMessageBox.StandardButton.Yes:
                event.ignore()
                return
        event.accept()
