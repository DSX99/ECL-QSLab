"""
Scheduled measurement tasks, shared by the controller and every front-end.

A front-end builds one of these and hands it to Controller.submit("add_task", task=...).
From then on the controller owns it: it sets `status` and nobody else touches it.
Front-ends only ever see `snapshot()` dicts published on "control.state".
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime
from typing import ClassVar, Optional

from Control.socket_workers import KeithleyConfig


# ============================================================
# Name formatting (ported from the old scripts)
# ============================================================

def format_number(value) -> str:
    """6.0 -> '6', 6.5 -> '6.5'"""
    value = float(value)
    if value.is_integer():
        return str(int(value))
    return f"{value:.3f}".rstrip("0").rstrip(".")


def format_temp_mk(value) -> str:
    """133.36 -> '133.4mK'"""
    return f"{float(value):.1f}mK"


def format_float_for_name(value: float, digits: int = 3) -> str:
    text = f"{float(value):.{digits}f}".rstrip("0").rstrip(".")
    return text.replace("-", "minus").replace(".", "p")


def infer_direction(previous_mk: Optional[float], current_mk: Optional[float]) -> str:
    if previous_mk is None or current_mk is None:
        return "unknown"
    delta = current_mk - previous_mk
    if abs(delta) < 1e-6:
        return "stable"
    return "heating" if delta > 0 else "cooling"


def _new_id() -> str:
    return uuid.uuid4().hex[:8]


# ============================================================
# VNA sweep task
# ============================================================

@dataclass
class VNATask:
    """A frequency or power sweep, run while the stage temperature is inside [from_mk, to_mk]."""
    kind: str                     # "freq_sweep" | "power_sweep"
    start_ghz: float
    stop_ghz: float
    scans: int                    # freq sweep: number of sub-bands; power sweep: number of power steps
    if_hz: float
    start_power_db: float         # THE power for a freq sweep
    stop_power_db: float          # only used by power sweeps
    points: int
    from_mk: float
    to_mk: float
    download: bool = True
    plot: bool = True
    folder_name: str = ""         # local folder; empty = built from parameters + temperatures
    id: str = field(default_factory=_new_id)
    status: str = "pending"       # pending | running   (finished tasks leave the list)

    machine: ClassVar[str] = "vna"

    def __post_init__(self):
        if self.kind not in ("freq_sweep", "power_sweep"):
            raise ValueError(f"unknown sweep kind {self.kind!r}")
        if self.scans < 1:
            raise ValueError("number of scans must be at least 1")
        if self.points < 2:
            raise ValueError("points per scan must be at least 2")
        if self.stop_ghz <= self.start_ghz:
            raise ValueError("stop frequency must be above start frequency")

    @property
    def sweep_type(self) -> str:
        """Name vna_plot_tools expects."""
        return "frequency" if self.kind == "freq_sweep" else "power"

    @property
    def high_mk(self) -> float:
        return max(self.from_mk, self.to_mk)

    def in_window(self, temp_mk: float) -> bool:
        lo, hi = sorted((self.from_mk, self.to_mk))
        return lo <= temp_mk <= hi

    def folder_stem(self, start_mk: Optional[float], stop_mk: Optional[float], run_time: str) -> str:
        if self.folder_name.strip():
            return self.folder_name.strip()
        temps = (f"{format_temp_mk(start_mk)}-{format_temp_mk(stop_mk)}"
                 if start_mk is not None and stop_mk is not None else "unknownT")
        if self.kind == "freq_sweep":
            power = f"power{format_number(self.start_power_db)}dB"
        else:
            power = (f"power{format_number(self.start_power_db)}"
                     f"to{format_number(self.stop_power_db)}dB")
        return (f"{run_time}_{temps}_"
                f"{format_number(self.start_ghz)}-{format_number(self.stop_ghz)}GHz_"
                f"IF{format_number(self.if_hz)}Hz_{power}_"
                f"{format_number(self.points)}points_{self.kind}")

    def describe(self) -> str:
        power = (f"POWER: {self.start_power_db:g} dB" if self.kind == "freq_sweep"
                 else f"POWER: {self.start_power_db:g} -> {self.stop_power_db:g} dB")
        return (f"TYPE: {self.kind.upper()}\n"
                f"     FREQ : {self.start_ghz:g} GHz -> {self.stop_ghz:g} GHz (IF: {self.if_hz:g} Hz)\n"
                f"     {power}\n"
                f"     SCAN : {self.scans} | POINTS: {self.points} per scan\n"
                f"     TEMP : {self.from_mk:g} mK -> {self.to_mk:g} mK")

    def snapshot(self) -> dict:
        return {"id": self.id, "machine": self.machine, "status": self.status,
                "text": self.describe()}


# ============================================================
# Keithley R(T) task
# ============================================================

@dataclass
class RTTask:
    """Resistance vs temperature, measured in continuous blocks from start_mk until stop_mk."""
    config: KeithleyConfig
    start_mk: float
    stop_mk: float
    block_s: float = 10.0
    name: str = ""
    plot: bool = True
    id: str = field(default_factory=_new_id)
    status: str = "pending"

    machine: ClassVar[str] = "keithley"

    def __post_init__(self):
        if self.start_mk == self.stop_mk:
            raise ValueError("start and stop temperatures must differ")
        if self.block_s <= 0:
            raise ValueError("block duration must be positive")

    @property
    def direction(self) -> str:
        return "heating" if self.stop_mk > self.start_mk else "cooling"

    @property
    def label(self) -> str:
        return self.name.strip() or "R_vs_T"

    def should_start(self, temp_mk: float) -> bool:
        """Start once the temperature reaches/passes start_mk in the task's direction."""
        if self.direction == "heating":
            return temp_mk >= self.start_mk
        return temp_mk <= self.start_mk

    def should_stop(self, temp_mk: float) -> bool:
        """Stop only at the final target, not on fluctuations around the start boundary."""
        if self.direction == "heating":
            return temp_mk >= self.stop_mk
        return temp_mk <= self.stop_mk

    def folder_stem(self) -> str:
        start = format_float_for_name(self.start_mk, 1)
        stop = format_float_for_name(self.stop_mk, 1)
        current = format_float_for_name(self.config.source_current_a, 9)
        now = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
        return f"{now}_{self.label}_{start}mK_to_{stop}mK_{self.direction}_I{current}A"

    def plot_title(self) -> str:
        return (f"{self.name.strip() or 'R(T)'} | {self.start_mk:g} mK to {self.stop_mk:g} mK | "
                f"{self.direction}")

    def describe(self) -> str:
        c = self.config
        return (f"TYPE: R(T) {self.name.strip() or ''}\n"
                f"     TEMP : {self.start_mk:g} mK -> {self.stop_mk:g} mK ({self.direction})\n"
                f"     SMU  : I={c.source_current_a:g} A, Vlim={c.voltage_limit_v:g} V, NPLC={c.nplc:g}\n"
                f"     READ : block {self.block_s:g} s, {'4-wire' if c.four_wire else '2-wire'}")

    def snapshot(self) -> dict:
        return {"id": self.id, "machine": self.machine, "status": self.status,
                "text": self.describe()}


Task = VNATask | RTTask
