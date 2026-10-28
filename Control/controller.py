"""
Controller: the one place that owns state.

It runs its own asyncio event loop on a dedicated thread and owns:
  - the EventBus
  - the instrument services (VNA, Keithley, CryoBoss)
  - the task list and the scheduler that starts tasks on temperature

Front-ends never touch any of that directly. They have exactly two channels:
  - in:  Controller.submit(cmd, **kwargs)    (thread-safe, returns immediately)
  - out: bus events, delivered through attach_frontend(callback, topics)

So the Qt window, a future web UI, or a test script all look the same to
the controller. A web server (aiohttp / FastAPI) can even run inside this
same loop and subscribe to the bus directly.

Data layout under data_root:
  staging/vna, staging/keithley   files as the services produce them
  vna/<folder>/                   finished VNA runs (+ meta.json)
  keithley/<stem>/                finished R(T) runs: <stem>.csv, blocks/, meta.json
Plots go under plots_root/vna and plots_root/keithley.
"""
from __future__ import annotations

import asyncio
import bisect
import csv
import json
import logging
import math
import os
import shutil
import threading
import time
from collections import deque
from contextlib import suppress
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from typing import Callable, Iterable, Optional

from Bus.event import EventBus
import Control.socket_workers as sw
from Control.tasks import RTTask, VNATask, infer_direction

log = logging.getLogger("control")

# Everything a front-end needs to draw the UI.
FRONTEND_TOPICS = (
    "control.log",
    "control.state",
    "control.rt_points",
    "cryo.temperature",
    "cryo.cycle_started",
    "instrument.connected",
    "instrument.disconnected",
    "instrument.error",
    "instrument.progress",
    "instrument.folder_creation",
    "instrument.scan_completed",
    "instrument.configured",
    "instrument.output",
    "instrument.measurement_completed",
)

MACHINES = ("vna", "keithley", "cryo")
CRYO_DEFAULT_PORT = 60770
TEMP_STALE_S = 60.0          # R(T) task aborts if no temperature for this long
DISCARD_FIRST_POINTS = 1     # first reading of each Keithley block is dropped (as before)
OVERFLOW_OHM = 9.0e37

RT_FIELDS = ["pc_time", "elapsed_s", "temperature_mk", "temperature_k",
             "resistance_ohm", "resistance_std_ohm", "readings_per_point",
             "source_current_a", "voltage_limit_v", "nplc", "direction", "status"]


class Controller:

    def __init__(self, data_root: Path, plots_root: Optional[Path] = None):
        self.data_root = Path(data_root)
        self.plots_root = Path(plots_root) if plots_root else self.data_root / "plots"
        self.staging = self.data_root / "staging"

        # set up by the control thread
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._thread: Optional[threading.Thread] = None
        self._ready = threading.Event()
        self._start_error: Optional[BaseException] = None
        self.bus: Optional[EventBus] = None
        self._cmd_q: Optional[asyncio.Queue] = None

        # everything below is only touched from the control loop
        self._services: dict[str, object] = {}
        self._connecting: set[str] = set()
        self._jobs: dict[str, asyncio.Task] = {}     # machine -> running job
        self._bg: set[asyncio.Task] = set()          # commands, forwarders, helpers
        self._tasks: list[VNATask | RTTask] = []
        self._scheduler_running = False
        self._closing = False
        self._warned: set[str] = set()

        self._latest_mk: Optional[float] = None
        self._prev_mk: Optional[float] = None
        self._magnet_k: Optional[float] = None
        self._last_temp_monotonic: Optional[float] = None
        self._temp_hist: deque[tuple[float, float]] = deque(maxlen=20_000)  # (wall time, mK)

        self._auto_cycle = False
        self._cycle_done_mk = 150.0
        self._cooling = False
        self._cycle_starting = False

    # ======================================================================
    # Thread-side API (safe to call from any thread)
    # ======================================================================
    def start(self, timeout: float = 10.0) -> None:
        self._thread = threading.Thread(target=self._thread_main, name="control", daemon=False)
        self._thread.start()
        if not self._ready.wait(timeout):
            raise RuntimeError("control loop did not start")
        if self._start_error is not None:
            raise RuntimeError("control loop failed to start") from self._start_error

    def submit(self, cmd: str, **kwargs) -> None:
        """Queue a command for the control loop. Never blocks, never raises on a closed loop."""
        loop = self._loop
        if loop is None or loop.is_closed():
            log.warning("command %s dropped: control loop not running", cmd)
            return
        try:
            loop.call_soon_threadsafe(self._cmd_q.put_nowait, {"cmd": cmd, **kwargs})
        except RuntimeError:            # loop closed between the check and the call
            log.warning("command %s dropped: control loop closed", cmd)

    def attach_frontend(self, callback: Callable[[str, object], None],
                        topics: Iterable[str] = FRONTEND_TOPICS) -> None:
        """
        Deliver bus events to `callback(topic, payload)`.

        The callback runs ON THE CONTROL THREAD, so it must be thread-safe and
        quick: for Qt, pass a signal's .emit (Qt queues it to the GUI thread).
        """
        fut = asyncio.run_coroutine_threadsafe(self._attach(callback, tuple(topics)), self._loop)
        fut.result(timeout=5)

    def stop(self, timeout: float = 60.0) -> None:
        """Graceful shutdown: abort jobs, disconnect instruments (Keithley output off), stop loop."""
        if self._thread is None:
            return
        self.submit("shutdown")
        self._thread.join(timeout)
        if self._thread.is_alive():
            log.error("control thread did not stop within %.0f s", timeout)

    # ======================================================================
    # Loop
    # ======================================================================
    def _thread_main(self) -> None:
        try:
            asyncio.run(self._main())
        except BaseException as e:      # noqa: BLE001 - make sure start() doesn't hang
            self._start_error = e
            self._ready.set()
            log.exception("control loop crashed")

    async def _main(self) -> None:
        self._loop = asyncio.get_running_loop()
        self.bus = EventBus(maxsize=1024)
        self._cmd_q = asyncio.Queue()
        for sub in ("vna", "keithley"):
            (self.staging / sub).mkdir(parents=True, exist_ok=True)

        temps = await self.bus.subscribe("cryo.temperature", "cryo.cycle_started",
                                         "instrument.connected", "instrument.disconnected")
        self._spawn(self._event_loop(temps), "control:events")
        self._ready.set()

        try:
            while True:
                cmd = await self._cmd_q.get()
                if cmd.get("cmd") == "shutdown":
                    break
                self._dispatch(cmd)
        finally:
            await self._shutdown()

    def _dispatch(self, cmd: dict) -> None:
        name = cmd.pop("cmd", None)
        handler = getattr(self, f"_cmd_{name}", None)
        if handler is None:
            self._log(f"unknown command {name!r}", "error")
            return
        try:
            result = handler(**cmd)
        except Exception as e:
            self._log(f"command {name} failed: {e!r}", "error")
            return
        # quick state commands run inline (so they apply in order);
        # anything that does I/O is an async handler and runs as its own task
        if asyncio.iscoroutine(result):
            self._spawn(result, f"cmd:{name}")

    def _spawn(self, coro, name: str) -> asyncio.Task:
        task = asyncio.create_task(coro, name=name)
        self._bg.add(task)
        task.add_done_callback(self._bg_done)
        return task

    def _bg_done(self, task: asyncio.Task) -> None:
        self._bg.discard(task)
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            self._log(f"{task.get_name()} failed: {exc!r}", "error")

    async def _attach(self, callback, topics) -> None:
        q = await self.bus.subscribe(*topics)
        self._spawn(self._forward(q, callback), "frontend")
        self._publish_state()           # so a new front-end starts with the full picture

    async def _forward(self, q: asyncio.Queue, callback) -> None:
        while True:
            ev = await q.get()
            try:
                callback(ev.topic, ev.payload)
            except Exception:
                log.exception("front-end callback failed for %s", ev.topic)

    async def _shutdown(self) -> None:
        self._closing = True
        self._scheduler_running = False
        self._log("shutting down...", "warn")

        jobs = list(self._jobs.values())
        for job in jobs:
            job.cancel()
        await asyncio.gather(*jobs, return_exceptions=True)

        for machine, svc in list(self._services.items()):
            if svc.connected:
                try:
                    await asyncio.wait_for(svc.disconnect(), timeout=30)
                except Exception as e:
                    log.error("disconnecting %s failed: %r", machine, e)
            if isinstance(svc, sw.InstrumentExecutor):
                svc.shutdown_executor()

        others = [t for t in self._bg if t is not asyncio.current_task()]
        for t in others:
            t.cancel()
        await asyncio.gather(*others, return_exceptions=True)

    # ======================================================================
    # Helpers
    # ======================================================================
    def _log(self, msg: str, level: str = "info") -> None:
        getattr(log, {"ok": "info", "warn": "warning"}.get(level, level), log.info)(msg)
        if self.bus is not None:
            self.bus.publish("control.log", {"msg": msg, "level": level, "t": time.time()})

    def _publish_state(self) -> None:
        self.bus.publish("control.state", {
            "tasks": [t.snapshot() for t in self._tasks],
            "scheduler_running": self._scheduler_running,
            "running": sorted(self._jobs),
            "connected": sorted(m for m, s in self._services.items() if s.connected),
            "auto_cycle": self._auto_cycle,
            "cycle_done_mk": self._cycle_done_mk,
            "cooling": self._cooling,
        })

    def _service(self, machine: str):
        svc = self._services.get(machine)
        if svc is None or not svc.connected:
            raise sw.InstrumentStateError(f"{machine} is not connected")
        return svc

    def _make_service(self, machine: str, resource: str, port: Optional[int]):
        if machine == "vna":
            return sw.VNAService("vna", sw.make_resource_name(resource), self.bus,
                                 self.staging / "vna")
        if machine == "keithley":
            return sw.KeithleyService("keithley", sw.make_resource_name(resource), self.bus,
                                      self.staging / "keithley")
        if machine == "cryo":
            return sw.CryoService("cryo", resource.strip(), int(port or CRYO_DEFAULT_PORT), self.bus)
        raise ValueError(f"unknown machine {machine!r}")

    def _temp_age(self) -> float:
        if self._last_temp_monotonic is None:
            return math.inf
        return time.monotonic() - self._last_temp_monotonic

    # ======================================================================
    # Commands  (_cmd_<name>; sync = inline, async = spawned)
    # ======================================================================
    async def _cmd_connect(self, machine: str, resource: str, port: Optional[int] = None):
        if machine not in MACHINES:
            raise ValueError(f"unknown machine {machine!r}")
        if machine in self._connecting:
            self._log(f"{machine}: connection already in progress", "warn")
            return
        self._connecting.add(machine)
        try:
            old = self._services.get(machine)
            if old is not None and old.connected:
                self._log(f"{machine} is already connected, disconnect first", "warn")
                return
            if isinstance(old, sw.InstrumentExecutor):
                old.shutdown_executor()

            svc = self._make_service(machine, resource, port)
            self._services[machine] = svc
            self._log(f"connecting {machine} ({resource})...")
            await svc.connect()
            if machine == "cryo":
                await svc.start_monitoring()
            self._warned.discard(machine)
        finally:
            self._connecting.discard(machine)
            self._publish_state()

    async def _cmd_disconnect(self, machine: str):
        if machine in self._jobs:
            self._log(f"{machine} is running a task, abort it first", "warn")
            return
        svc = self._services.get(machine)
        if svc is None or not svc.connected:
            self._log(f"{machine} is not connected", "warn")
            return
        await svc.disconnect()
        self._publish_state()

    def _cmd_add_task(self, task):
        if not isinstance(task, (VNATask, RTTask)):
            raise TypeError(f"not a task: {task!r}")
        task.status = "pending"
        self._tasks.append(task)
        self._log(f"task {task.id} added ({task.machine})", "ok")
        self._publish_state()
        self._schedule_tick()

    def _cmd_remove_task(self, task_id: str):
        task = next((t for t in self._tasks if t.id == task_id), None)
        if task is None:
            return
        if task.status == "running":
            self._log(f"task {task_id} is running, use Abort to stop it", "warn")
            return
        self._tasks.remove(task)
        self._log(f"task {task_id} removed", "info")
        self._publish_state()

    def _cmd_start_scheduler(self):
        if not self._tasks:
            self._log("no tasks scheduled", "warn")
        self._scheduler_running = True
        self._log("scheduler started, waiting for temperature", "ok")
        self._publish_state()
        self._schedule_tick()

    def _cmd_stop_scheduler(self):
        self._scheduler_running = False
        self._log("scheduler stopped (running tasks continue, use Abort to stop them)", "warn")
        self._publish_state()

    def _cmd_abort(self, machine: Optional[str] = None):
        self._scheduler_running = False
        targets = [machine] if machine else list(self._jobs)
        for m in targets:
            job = self._jobs.get(m)
            if job is not None:
                job.cancel()
                self._log(f"aborting {m} task...", "warn")
        self._publish_state()

    def _cmd_set_auto_cycle(self, enabled: bool, done_below_mk: Optional[float] = None):
        self._auto_cycle = bool(enabled)
        if done_below_mk is not None:
            self._cycle_done_mk = float(done_below_mk)
        self._log(f"auto cooling cycle {'on' if enabled else 'off'} "
                  f"(cooling counts as done below {self._cycle_done_mk:g} mK)")
        self._publish_state()

    async def _cmd_start_cycle(self):
        await self._start_cycle("manual")

    # ======================================================================
    # Events + scheduler
    # ======================================================================
    async def _event_loop(self, q: asyncio.Queue) -> None:
        while True:
            ev = await q.get()
            p = ev.payload
            if ev.topic == "cryo.temperature":
                mk = float(p["mk_temp"]) * 1000.0           # CryoBoss reports K
                self._prev_mk, self._latest_mk = self._latest_mk, mk
                self._magnet_k = p.get("magnet_temp")
                self._last_temp_monotonic = time.monotonic()
                self._temp_hist.append((float(p.get("t", time.time())), mk))
                self._schedule_tick()
            elif ev.topic in ("instrument.connected", "instrument.disconnected"):
                if ev.topic == "instrument.disconnected" and p.get("machine_id") == "cryo":
                    self._latest_mk = None
                self._publish_state()

    def _schedule_tick(self) -> None:
        """Called on every temperature reading and whenever tasks/jobs change."""
        if self._closing:
            return
        mk = self._latest_mk
        if mk is None:
            return

        if self._cooling and mk <= self._cycle_done_mk:
            self._cooling = False
            self._log(f"cooling done ({mk:.1f} mK), tasks may start again", "ok")
            self._publish_state()

        if self._scheduler_running:
            for machine in ("vna", "keithley"):
                if machine in self._jobs:
                    continue
                task = self._pick(machine, mk)
                if task is None:
                    continue
                svc = self._services.get(machine)
                if svc is None or not svc.connected:
                    if machine not in self._warned:
                        self._warned.add(machine)
                        self._log(f"task {task.id} is due but {machine} is not connected", "warn")
                    continue
                self._start_job(task, mk)

        # self._maybe_auto_cycle(mk) #TODO right now script is lobotomized to never turn on magnet cycles, change later after review

    def _pick(self, machine: str, mk: float):
        pending = [t for t in self._tasks if t.machine == machine and t.status == "pending"]
        if not pending:
            return None
        if machine == "vna":
            if self._cooling:
                return None
            return next((t for t in pending if t.in_window(mk)), None)
        # R(T) tasks run strictly in order, like the old app
        return pending[0] if pending[0].should_start(mk) else None

    def _maybe_auto_cycle(self, mk: float) -> None:
        if not self._auto_cycle or self._cooling or self._cycle_starting or self._jobs:
            return
        pending_vna = [t for t in self._tasks if isinstance(t, VNATask) and t.status == "pending"]
        if pending_vna and mk > max(t.high_mk for t in pending_vna):
            self._spawn(self._start_cycle(f"{mk:.1f} mK is above every pending VNA window"),
                        "auto_cycle")

    async def _start_cycle(self, reason: str) -> None:
        if self._cycle_starting:
            self._log("a cooling cycle start is already in progress", "warn")
            return
        cryo = self._services.get("cryo")
        if cryo is None or not cryo.connected:
            self._log("cannot start cooling cycle: CryoBoss not connected", "error")
            return
        self._cycle_starting = True
        self._log(f"starting cooling cycle ({reason})...")
        try:
            await cryo.start_cycle()
            self._cooling = True
            self._log("cooling cycle started", "ok")
        except Exception as e:
            self._log(f"cooling cycle not started: {e}", "error")
        finally:
            self._cycle_starting = False
            self._publish_state()

    def _start_job(self, task, mk: float) -> None:
        task.status = "running"
        coro = self._run_vna(task) if isinstance(task, VNATask) else self._run_rt(task)
        job = asyncio.create_task(coro, name=f"job:{task.machine}:{task.id}")
        self._jobs[task.machine] = job
        job.add_done_callback(lambda t, task=task: self._job_done(task, t))
        self._log(f"starting {task.machine} task {task.id} at {mk:.1f} mK", "ok")
        self._publish_state()

    def _job_done(self, task, job: asyncio.Task) -> None:
        self._jobs.pop(task.machine, None)
        if job.cancelled():
            self._log(f"{task.machine} task {task.id} aborted", "warn")
        elif job.exception() is not None:
            self._log(f"{task.machine} task {task.id} failed: {job.exception()!r}", "error")
        else:
            self._log(f"{task.machine} task {task.id} finished", "ok")
        with suppress(ValueError):
            self._tasks.remove(task)
        self._publish_state()
        self._schedule_tick()           # the next task may already be due

    # ======================================================================
    # Jobs
    # ======================================================================
    async def _run_vna(self, task: VNATask) -> None:
        vna = self._service("vna")
        run_time = time.strftime("%Y-%m-%d-%H-%M-%S")
        start_mk = self._latest_mk

        await vna.folder_creation(run_time)
        if task.kind == "freq_sweep":
            await vna.freq_sweep(task.start_ghz, task.stop_ghz, task.scans, task.if_hz,
                                 task.start_power_db, task.points)
        else:
            await vna.power_sweep(task.start_ghz, task.stop_ghz, task.scans, task.if_hz,
                                  task.start_power_db, task.stop_power_db, task.points)
        if not task.download:
            self._log("download disabled, files stay on the VNA", "warn")
            return

        saved = await vna.download_files()
        stop_mk = self._latest_mk
        dest = self.data_root / "vna" / task.folder_stem(start_mk, stop_mk, run_time)
        names = [s["name"] for s in saved]
        meta = {"task": asdict(task), "run_time": run_time,
                "start_temp_mk": start_mk, "stop_temp_mk": stop_mk, "files": names}
        await asyncio.to_thread(_store_files, [self.staging / "vna" / n for n in names], dest, meta)
        self._log(f"saved {len(names)} files to {dest}", "ok")

        if task.plot and names:
            self._log("generating VNA plots...")
            created = await asyncio.to_thread(_vna_plots, dest, task.sweep_type,
                                              self.plots_root / "vna")
            for f in created:
                self._log(f"created plot: {f}")

    async def _run_rt(self, task: RTTask) -> None:
        k = self._service("keithley")
        stem = task.folder_stem()
        out_dir = self.data_root / "keithley" / stem
        csv_path = out_dir / f"{stem}.csv"
        await asyncio.to_thread(_init_rt_csv, csv_path, task)
        self.bus.publish("control.rt_points", {"task_id": task.id, "reset": True, "points": []})
        self._log(f"R(T) output: {csv_path}")

        t0_wall = time.time()
        n_points = 0
        try:
            await k.configure(task.config, output_on=True)
            while True:
                if self._latest_mk is not None and task.should_stop(self._latest_mk):
                    self._log(f"stop temperature reached ({self._latest_mk:.1f} mK)", "ok")
                    break
                if self._temp_age() > TEMP_STALE_S:
                    raise RuntimeError(f"no temperature for over {TEMP_STALE_S:.0f} s, stopping R(T)")

                info = await k.measure_block(task.block_s, label=task.label,
                                             meta={"task_id": task.id,
                                                   "temp_mk_at_start": self._latest_mk})
                if info["filename"] is None:
                    self._log("Keithley returned an empty block", "warn")
                    continue

                block = self.staging / "keithley" / info["filename"]
                hist = list(self._temp_hist)        # snapshot: the deque is mutated by this loop only
                direction = infer_direction(self._prev_mk, self._latest_mk)
                rows = await asyncio.to_thread(_rt_block_rows, block, info["started_at"], t0_wall,
                                               hist, task, direction, out_dir / "blocks")
                if rows:
                    await asyncio.to_thread(_append_rt_rows, csv_path, rows)
                    n_points += len(rows)
                    self.bus.publish("control.rt_points", {
                        "task_id": task.id, "reset": False,
                        "points": [(r["temperature_mk"], r["resistance_ohm"]) for r in rows
                                   if r["status"] == "ok"],
                    })
                    last = rows[-1]
                    self._log(f"block: {len(rows)} readings | T={last['temperature_mk']:.3f} mK | "
                              f"R={last['resistance_ohm']:.6g} Ohm")
        finally:
            # runs on success, error and abort (cancellation) alike
            with suppress(Exception):
                await k.set_output(False)
            if task.plot and n_points:
                try:
                    created = await asyncio.to_thread(_rt_plots, csv_path,
                                                      self.plots_root / "keithley", stem,
                                                      task.plot_title())
                    for f in created:
                        self._log(f"created plot: {f}")
                except Exception as e:
                    self._log(f"R(T) plot failed: {e!r}", "error")


# ==========================================================================
# Blocking helpers: run with asyncio.to_thread, never directly on the loop
# ==========================================================================

def _store_files(paths: list[Path], dest: Path, meta: dict) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    for p in paths:
        shutil.move(str(p), str(dest / p.name))
    (dest / "meta.json").write_text(json.dumps(meta, indent=2, default=str))


def _vna_plots(folder: Path, sweep_type: str, output_root: Path) -> list:
    try:
        from vna_plot_tools import make_both_plots
    except ImportError:
        return []
    created = []
    for parameter in ("S21", "S11"):
        created.extend(make_both_plots(input_folder=folder, sweep_type=sweep_type,
                                       parameter=parameter, output_root=output_root, show=False))
    return created


def _init_rt_csv(path: Path, task: RTTask) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", newline="", encoding="utf-8") as f:
        csv.DictWriter(f, fieldnames=RT_FIELDS).writeheader()
    (path.parent / "meta.json").write_text(json.dumps({"task": asdict(task)}, indent=2, default=str))


def _interp(times: list[float], hist: list[tuple[float, float]], t: float) -> float:
    if not hist:
        return float("nan")
    i = bisect.bisect_left(times, t)
    if i <= 0:
        return hist[0][1]
    if i >= len(hist):
        return hist[-1][1]
    (t0, y0), (t1, y1) = hist[i - 1], hist[i]
    if t1 == t0:
        return y1
    return y0 + (t - t0) / (t1 - t0) * (y1 - y0)


def _rt_block_rows(block: Path, started_at: float, t0_wall: float,
                   hist: list[tuple[float, float]], task: RTTask, direction: str,
                   blocks_dir: Path) -> list[dict]:
    """Attach an interpolated temperature to every reading of one Keithley block."""
    with open(block, newline="", encoding="utf-8") as f:
        pts = [(float(r["relative_time_s"]), float(r["resistance_ohm"]))
               for r in csv.DictReader(f)]
    blocks_dir.mkdir(parents=True, exist_ok=True)
    shutil.move(str(block), str(blocks_dir / block.name))     # keep the raw block with the run

    if len(pts) > DISCARD_FIRST_POINTS:
        pts = pts[DISCARD_FIRST_POINTS:]

    times = [h[0] for h in hist]
    c = task.config
    rows = []
    for rel_t, r in pts:
        t = started_at + rel_t
        temp_mk = _interp(times, hist, t)
        rows.append({
            "pc_time": datetime.fromtimestamp(t).isoformat(timespec="milliseconds"),
            "elapsed_s": round(t - t0_wall, 6),
            "temperature_mk": temp_mk,
            "temperature_k": temp_mk / 1000.0,
            "resistance_ohm": r,
            "resistance_std_ohm": 0.0,
            "readings_per_point": 1,
            "source_current_a": c.source_current_a,
            "voltage_limit_v": c.voltage_limit_v,
            "nplc": c.nplc,
            "direction": direction,
            "status": "overflow" if abs(r) >= OVERFLOW_OHM else "ok",
        })
    return rows


def _append_rt_rows(path: Path, rows: list[dict]) -> None:
    with open(path, "a", newline="", encoding="utf-8") as f:
        csv.DictWriter(f, fieldnames=RT_FIELDS).writerows(rows)
        f.flush()
        os.fsync(f.fileno())


def _rt_plots(csv_path: Path, out_dir: Path, stem: str, title: str) -> list[Path]:
    # Figure + Agg canvas, not pyplot: pyplot keeps global state and isn't thread-safe
    from matplotlib.backends.backend_agg import FigureCanvasAgg
    from matplotlib.figure import Figure

    xs, ys = [], []
    with open(csv_path, newline="", encoding="utf-8") as f:
        for r in csv.DictReader(f):
            if r["status"] != "ok":
                continue
            x, y = float(r["temperature_mk"]), float(r["resistance_ohm"])
            if math.isfinite(x) and math.isfinite(y):
                xs.append(x)
                ys.append(y)
    if not xs:
        return []

    out_dir.mkdir(parents=True, exist_ok=True)
    created = []
    fig = Figure(figsize=(8, 5))
    FigureCanvasAgg(fig)
    ax = fig.add_subplot()
    ax.plot(xs, ys, marker="o", markersize=3, linewidth=1)
    ax.set_xlabel("Temperature (mK)")
    ax.set_ylabel("Resistance (Ohm)")
    ax.set_title(title)
    ax.grid(True)
    fig.tight_layout()
    png = out_dir / f"{stem}.png"
    fig.savefig(png, dpi=200)
    created.append(png)

    try:
        import plotly.graph_objects as go
        fig_html = go.Figure(go.Scatter(x=xs, y=ys, mode="lines+markers", name="R(T)"))
        fig_html.update_layout(title=title, xaxis_title="Temperature (mK)",
                               yaxis_title="Resistance (Ohm)", template="plotly_white")
        html = out_dir / f"{stem}.html"
        fig_html.write_html(html)
        created.append(html)
    except ImportError:
        pass
    return created
