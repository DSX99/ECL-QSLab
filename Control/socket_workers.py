import asyncio, os, time
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
import socket
import pyvisa
from Bus.event import EventBus

class InstrumentStateError(RuntimeError): pass

def _write_atomic(path: Path, data: bytes) -> None:
    """
    Should be an atomic write in POSIX systems, firstly writes *.partial with move to * after fsync()
    """
    tmp = path.with_name(path.name + ".partial")
    with open(tmp, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


class InstrumentBase:
    """
    General class for executor that will work on separate thread
    """

    def __init__(self, machine_id: str, resource_name: str, bus: EventBus, machine_type = "general"):
        self._machine_id = machine_id
        self._resource_name = resource_name
        self._bus = bus
        self._machine_type = machine_type  # can be changed and used later for thread prefixes and maybe other
        self._inst = None

        #should isolate all I/O for this worker in to separate thread so it can happen in parallel
        #to other code, but in one thread with itself, i.e. it will not compete with others task
        #from itself
        self._lock = asyncio.Lock() # technically redundant as control creates one task per worker, but for
                                    # sake of the redundant guarantee of no race it is kept.

    # ---- plumbing -------------------------------------------------------
    async def _guard(self, stage, coro):
        try:
            return await coro
        except Exception as e:          # CancelledError is not an Exception, so it passes through
            self._publish("instrument.error",
                          {"machine_id": self._machine_id, "stage": stage, "msg": repr(e)})
            raise

    def _publish(self, topic: str, payload) -> None:
        #call this out of funtion in _run, to avoid race in queue
        self._bus.publish(topic, payload)

    @property
    def connected(self) -> bool:
        return self._inst is not None

    def check_connection(self, stage: str):
        if (self._inst is None):
                self._publish("instrument.error",
                            {"machine_id": self._machine_id,
                            "stage": f"{stage}", "msg": "no device connected"})
                raise InstrumentStateError("no device connected")


class InstrumentExecutor(InstrumentBase):

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix=f"{self._machine_type}_{self._machine_id}")

    async def _run(self, fn, *args):
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self._executor, fn, *args)

    async def _call(self,stage: str,fn,*args):
        try:
            return await self._run(fn,*args)
        except Exception as e:
            self._publish("instrument.error",
                      {"machine_id": self._machine_id, "stage": stage, "msg": repr(e)})
            raise

    def shutdown_executor(self) -> None:
        # queued-but-not-started calls are dropped; a call already running
        # in the thread finishes on its own (a blocking VISA call can't be interrupted)
        self._executor.shutdown(wait=False, cancel_futures=True)

class VNAService(InstrumentExecutor):
    """
    Worker to talk with VNA
    TODO expand this
    """

    def __init__(self, machine_id: str, resource_name: str,
                 bus: EventBus, staging_dir: Path):
        super().__init__(machine_id, resource_name, bus, "VNA")
        self._staging = Path(staging_dir)
        self._staging.mkdir(parents=True, exist_ok=True)

        self._inst = None
        self._file_meta: dict[str, dict] = {}

    # ---- lifecycle ------------------------------------------------------
    async def connect(self) -> None:
        async with self._lock:
            if self._inst is not None:
                self._publish("instrument.error",
                            {"machine_id": self._machine_id,
                            "stage": "connect", "msg": "device already connected"})
                raise InstrumentStateError("device already connected")

            def _open(): #a function to move to separate thread
                rm = pyvisa.ResourceManager()
                inst = rm.open_resource(self._resource_name,
                                        read_termination='\n')
                inst.timeout = 30_000
                idn = inst.query('*IDN?')
                inst.write(":MMEMory:STORe:SNP:FORMat 'RI'") 
                inst.write(":CALCulate1:PARameter1:DEFine 'S21'")
                #NOTE add here other commands that are needed every run
                return inst, idn

            self._inst, idn = await self._call("connect",_open)

        self._publish("instrument.connected",
                      {"machine_id": self._machine_id, "idn": idn.strip()})

    async def disconnect(self) -> None:
        async with self._lock:
            self.check_connection("disconnect")

            with suppress(Exception): #TODO technically we should not suppress exceptions here,
                                      #  but pyvisa docs should be consulted to see even
                                      #  what kind of exceptions are possible here
                await self._call("disconnect",self._inst.close)
            self._inst = None
            self._publish("instrument.disconnected",
                          {"machine_id": self._machine_id})
        # executor persists with object to allow reconection

    # ---- commands ------------------------------------------------------
    async def freq_sweep(self, start_freq, stop_freq, scan_amount,
                         if_freq, power, points, name=None) -> list[dict]:
        start_freq, stop_freq = float(start_freq), float(stop_freq)
        scan_amount = int(scan_amount)
        step = (stop_freq - start_freq) / scan_amount
        results = []
        for i in range(scan_amount):
            self._publish("instrument.progress",
                          {"machine_id": self._machine_id,
                           "msg": f"scan {i + 1}/{scan_amount}"})
            result = await self._do_scan(
                start_freq + i * step, start_freq + (i + 1) * step,
                float(if_freq), float(power), int(points), name)
            results.append(result)
        return results

    async def power_sweep(self, start_freq, stop_freq, scan_amount,
                          if_freq, start_power, stop_power, points,
                          name=None) -> list[dict]:
        start_power, stop_power = float(start_power), float(stop_power)
        scan_amount = int(scan_amount)
        step = (stop_power - start_power) / scan_amount
        results = []
        for i in range(scan_amount):
            self._publish("instrument.progress",
                          {"machine_id": self._machine_id,
                           "msg": f"power scan {i + 1}/{scan_amount}"})
            result = await self._do_scan(
                float(start_freq), float(stop_freq), float(if_freq),
                start_power + i * step, int(points), name)
            results.append(result)
        return results

    async def folder_creation(self, name):
        async with self._lock:
            self.check_connection("folder_creation")

            inst = self._inst

            def _create_fold():
                check = inst.query(':MMEMory:CATalog:DIR? "/local/auto"')
                if not (name in check):
                    inst.write(f':MMEM:MDIR "/local/auto/{name}"')

                inst.write(f':MMEMory:CDIRectory "/local/auto/{name}"')
                path = inst.query(':MMEM:CDIR?').replace('"', '')
                return path

            resp = await self._call("folder_creation",_create_fold)   # inside the lock
            self._folder = name                                       # download_files deletes this one

        self._publish("instrument.folder_creation",
                          {"machine_id": self._machine_id,
                           "path": resp})
        return resp

    async def download_files(self) -> list[dict]:
        """Pull .s2p files into staging and publish file_produced per file."""
        async with self._lock:
            self.check_connection("download_files")

            inst = self._inst
            staging = self._staging
            folder = getattr(self, "_folder", None)
            if folder is None:
                self._publish("instrument.error",
                              {"machine_id": self._machine_id, "stage": "download_files",
                               "msg": "no working folder, call folder_creation first"})
                raise InstrumentStateError("download_files called before folder_creation")

            def _dl():
                try:
                    inst.chunk_size = 20 * 1024 * 1024
                    inst.timeout = 100_000
                    names = [f.strip('"\x00 \n\r')
                            for f in inst.query(':MMEMory:CATalog?').split(",")]
                    saved = []
                    for raw in names:
                        safe = Path(raw).name                  # path-traversal guard
                        if not safe.lower().endswith(".s2p"):
                            continue
                        data = inst.query_binary_values(
                            f':MMEMory:TRANsfer? "{raw}"',
                            datatype='B', container=bytes)
                        _write_atomic(staging / safe, data)
                        saved.append((safe, len(data)))
                    # step out of the folder before removing it
                    inst.write(':MMEMory:CDIRectory "/local/auto"')
                    inst.write(f':MMEMory:RDIRectory "/local/auto/{folder}"')
                finally:
                    inst.timeout = 30_000
                return saved

            self._publish("instrument.progress",
                          {"machine_id": self._machine_id,
                           "msg": "downloading..."})
            saved = await self._call("download",_dl)
            self._folder = None


        for name, size in saved:
            meta = self._file_meta.pop(name, {})
            self._publish("instrument.file_produced", {
                "machine_id": self._machine_id,
                "kind": "vna_s2p",
                "path": str(self._staging / name),
                "original_name": name,
                "size_bytes": size,
                "captured_at": time.time(),
                "meta": meta,
            })
        self._publish("instrument.progress",
                      {"machine_id": self._machine_id,
                       "msg": f"queued {len(saved)} files for storage"})
        return [{"name": n, "size": s} for n, s in saved]

    # ---- internal -------------------------------------------------------
    async def _do_scan(self, start_freq, finish_freq, if_freq, power, point, name) -> dict:
        async with self._lock:
            self.check_connection("do_scan")
            
            inst = self._inst

            # technically this makes only scan atomic,
            # i.e. in between of scans we can drop connection,
            # which is okay as it will make no connection hanging
            # and only control should worry about what to request where,
            # but exact semantics of this are up to disscussion right now

            def _scan():
                try:
                    t0 = time.perf_counter()
                    inst.write(f":SENSe1:SWEep:POINts {point}")
                    points = inst.query(":SENSe1:SWEep:POINts?")
                    inst.write(f":SOURce1:POWer {power}")
                    pwr = inst.query(":SOURce1:POWer?")
                    inst.write(f':SENSe1:FREQuency:STARt {start_freq * 1e9}')
                    inst.write(f':SENSe1:FREQuency:STOP {finish_freq * 1e9}')
                    inst.write(f':SENSe1:BANDwidth {if_freq}')
                    inst.write("TRIG:SOUR BUS")
                    inst.write("TRIG:SING")
                    inst.timeout = 200_000
                    inst.query("*OPC?")
                    fname = (f"{start_freq}GHz-{finish_freq}GHz-{power}dB.s2p"
                            if name is None else f"{name}.s2p")
                    inst.write(f':MMEMory:STORe:SNP "{fname}"')
                finally:
                    inst.timeout = 30_000
                return {"filename": fname,
                               "elapsed": time.perf_counter() - t0,
                               "points": points, "power": pwr}

            file_info = await self._call("do_scan",_scan)

        # Metadata is keyed by filename so download_files can attach it.
        self._file_meta[file_info["filename"]] = {
            "start_ghz": start_freq, "stop_ghz": finish_freq,
            "if_freq_hz": if_freq, "power_db": power,
            "points": point,
        }
        self._publish("instrument.scan_completed",
                      {"machine_id": self._machine_id,
                       "filename": file_info["filename"],
                       "elapsed_s": file_info["elapsed"]})
        return file_info



class CryoService(InstrumentBase):
    """
    Worker to talk with CryoBoss
    """

    def __init__(self, machine_id: str, resource_name: str, port: int,
                 bus: EventBus):
        super().__init__(machine_id, resource_name, bus, "CryoBoss")
        self._inst = None
        self._interval = 2.0
        self._mk_temp = self._magnet_temp = None
        self._reader: asyncio.StreamReader | None = None
        self._monitor_task: asyncio.Task | None = None
        self._port = port

    # ---- lifecycle ------------------------------------------------------
    async def connect(self):
        async with self._lock:
            if self._inst is not None:
                self._publish("instrument.error",
                              {"machine_id": self._machine_id,
                               "stage": "connect", "msg": "device already connected"})
                raise InstrumentStateError("device already connected")

            self._reader, self._inst = await self._guard("connect", asyncio.wait_for(
                asyncio.open_connection(self._resource_name, self._port), timeout=10))
            # "Abuse of notation." - Akhtar
            # 
            #  technically _inst here containts writer as asyncio creates a direct stream
            #  with separate writer and reader, but for sake of keeping check_connection it is 
            #  kept as it is  
        self._publish("instrument.connected", {"machine_id": self._machine_id})

    async def disconnect(self):
        await self.stop_monitoring()
        async with self._lock:
            self.check_connection("disconnect")
            if self._inst is not None:
                self._inst.close()
                with suppress(OSError, ConnectionError):
                    await self._inst.wait_closed()
            self._reader = self._inst = None
        self._publish("instrument.disconnected", {"machine_id": self._machine_id})

    async def _query(self, cmd: str) -> str:    # caller holds the lock
        self._inst.write(cmd.encode())
        await self._inst.drain()
        data = await asyncio.wait_for(self._reader.read(4096), timeout=10)
        if not data:
            raise ConnectionError("CryoBoss closed the connection")
        return data.decode().strip()

    async def start_monitoring(self):
        async with self._lock:
            self.check_connection("start_monitoring")
        if self._monitor_task is None or self._monitor_task.done():
            self._monitor_task = asyncio.create_task(
                self._monitor_loop(), name=f"cryo_monitor_{self._machine_id}")

    async def stop_monitoring(self):
        task, self._monitor_task = self._monitor_task, None
        if task is not None:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task

    @property
    def mk_temp(self):
        """Mixing-stage (FAA) temperature in K, as CryoBoss reports it."""
        return self._mk_temp

    @property
    def magnet_temp(self):
        return self._magnet_temp

    @property
    def monitoring(self) -> bool:
        return self._monitor_task is not None and not self._monitor_task.done()

    async def _monitor_loop(self):
        try:
            while True:
                async with self._lock:
                    mk = float((await self._query("Temps.FAA_Display = ?")).split("=")[-1])
                    mag = float((await self._query("Temps.Magnet_T = ?")).split("=")[-1])
                self._mk_temp, self._magnet_temp = mk, mag
                self._publish("cryo.temperature",
                              {"machine_id": self._machine_id,
                               "mk_temp": mk, "magnet_temp": mag, "t": time.time()})
                await asyncio.sleep(self._interval)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            self._publish("instrument.error",
                          {"machine_id": self._machine_id, "stage": "monitor", "msg": repr(e)})
            # the stream may hold half a reply now, so it can't be reused: drop it
            async with self._lock:
                if self._inst is not None:
                    self._inst.close()
                    with suppress(OSError, ConnectionError):
                        await self._inst.wait_closed()
                self._reader = self._inst = None
            self._publish("instrument.disconnected",
                          {"machine_id": self._machine_id, "reason": repr(e)})

    async def start_cycle(self, magnet_limit_k: float = 5.0) -> None:
        """Start the mixing-chamber cycle. Same safety checks as the old Qt worker."""
        def _fail(msg):
            self._publish("instrument.error",
                          {"machine_id": self._machine_id, "stage": "start_cycle", "msg": msg})
            raise InstrumentStateError(msg)

        if not self.monitoring:
            _fail("temperature monitoring is not running, magnet temperature unknown")
        if self._magnet_temp is None or self._magnet_temp >= magnet_limit_k:
            _fail(f"magnet temperature {self._magnet_temp} K too high (limit {magnet_limit_k} K)")

        # wait for at least one fresh reading, then check again
        await asyncio.sleep(self._interval * 1.5)
        if self._magnet_temp is None or self._magnet_temp >= magnet_limit_k:
            _fail(f"magnet temperature rose to {self._magnet_temp} K during verification")

        async with self._lock:
            self.check_connection("start_cycle")
            reply = await self._guard("start_cycle", self._query("Start MC = True"))
        if reply.strip().lower() != "ack start mc = true":
            _fail(f"CryoBoss rejected start: {reply!r}")
        self._publish("cryo.cycle_started", {"machine_id": self._machine_id})


"""
Keithley 2450 (TSP mode) service for the async event-bus architecture.

Same model as VNAService: all pyvisa I/O runs on the single worker thread
provided by ExecutorInstrument, errors propagate as exceptions (published by
_call), and every produced data file goes to this service's own staging dir
and is announced with "instrument.file_produced".

Topics published:
    instrument.connected            {machine_id, idn}
    instrument.configured           {machine_id, config, output_on}
    instrument.output               {machine_id, on}
    instrument.progress             {machine_id, msg}
    instrument.measurement_completed{machine_id, filename, n, mean_ohm, std_ohm,
                                     overflow_count, elapsed_s}
    instrument.file_produced        {machine_id, kind, path, original_name,
                                     size_bytes, captured_at, meta}
    instrument.disconnected         {machine_id}
    instrument.error                {machine_id, stage, msg}   (via _call)
"""

import re
import statistics
import time
from contextlib import suppress
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import Optional

import pyvisa

# ============================================================
# Config
# ============================================================

@dataclass(frozen=True)
class KeithleyConfig:
    """Instrument settings only. Temperature ranges / scheduling belong to control."""
    source_current_a: float
    voltage_limit_v: float
    nplc: float
    four_wire: bool = True
    offset_compensation: bool = False
    source_readback: bool = True
    rear_terminals: bool = True


class TSPError(RuntimeError):
    """Error reported by the instrument's own error queue."""


# Keithley reports overflow / out-of-range readings as ~9.9e37
_OVERFLOW = 9.0e37
_NUM_SPLIT = re.compile(r"[,\s]+")


def make_resource_name(user_text: str) -> str:
    """
    Accept either a full VISA resource string or just an IP address.
        192.168.1.50                         -> TCPIP0::192.168.1.50::5025::SOCKET
        TCPIP0::192.168.1.50::5025::SOCKET   -> unchanged
        USB0::0x05e6::0x2450::...::INSTR     -> unchanged
    """
    text = user_text.strip()
    if "::" in text:
        return text
    return f"TCPIP0::{text}::5025::SOCKET"


# ============================================================
# TSP scripts
# ============================================================

def _tsp_bool(value: bool) -> str:
    return "smu.ON" if value else "smu.OFF"


# Measures continuously for duration_s into defbuffer1, returns reading count.
# The guard deletes an old copy without queuing a TSP error when none exists
# (a bare script.delete on a missing script queues an error instead of raising).
_HELPER_SCRIPT = [
    "if cryo_helpers ~= nil then script.delete('cryo_helpers') end",
    "loadscript cryo_helpers",
    "function cryo_measure_block(duration_s)",
    "    defbuffer1.clear()",
    "    smu.measure.count = 1",
    "    timer.cleartime()",
    "    while timer.gettime() < duration_s do",
    "        smu.measure.read(defbuffer1)",
    "    end",
    "    return defbuffer1.n",
    "end",
    "endscript",
    "cryo_helpers.run()",
]


def _config_script(cfg: KeithleyConfig) -> list[str]:
    return [
        "reset()",
        f"smu.terminals = {'smu.TERMINALS_REAR' if cfg.rear_terminals else 'smu.TERMINALS_FRONT'}",
        "defbuffer1.clear()",
        "smu.measure.func = smu.FUNC_DC_VOLTAGE",
        "smu.measure.unit = smu.UNIT_OHM",
        f"smu.measure.nplc = {cfg.nplc}",
        f"smu.measure.sense = {'smu.SENSE_4WIRE' if cfg.four_wire else 'smu.SENSE_2WIRE'}",
        f"smu.measure.offsetcompensation = {_tsp_bool(cfg.offset_compensation)}",
        "smu.source.func = smu.FUNC_DC_CURRENT",
        f"smu.source.level = {cfg.source_current_a}",
        f"smu.source.vlimit.level = {cfg.voltage_limit_v}",
        f"smu.source.readback = {_tsp_bool(cfg.source_readback)}",
        "smu.source.output = smu.OFF",
    ]


# ============================================================
# Blocking helpers (run on the worker thread only)
# ============================================================

def _raise_on_tsp_errors(inst, stage: str) -> None:
    """
    TSP writes never raise in Python: a bad command just lands in the
    instrument's error queue. Drain it and turn it into an exception.
    """
    count = int(float(inst.query("print(errorqueue.count)")))
    if count <= 0:
        return
    errors = [inst.query("print(errorqueue.next())").strip() for _ in range(count)]
    raise TSPError(f"{stage}: " + " | ".join(errors))


def _parse_pairs(raw: str, expected: int) -> list[tuple[float, float]]:
    """printbuffer with two buffers returns t1, r1, t2, r2, ..."""
    values = [float(tok) for tok in _NUM_SPLIT.split(raw.strip()) if tok]
    if len(values) != 2 * expected:
        raise ValueError(
            f"printbuffer returned {len(values)} values, expected {2 * expected}. "
            f"Start of response: {raw[:200]!r}"
        )
    return list(zip(values[0::2], values[1::2]))


# ============================================================
# Service
# ============================================================

class KeithleyService(InstrumentExecutor):
    """Worker to talk with a Keithley 2450 in TSP mode."""

    DEFAULT_TIMEOUT_MS = 30_000

    def __init__(self, machine_id: str, resource_name: str,
                 bus: EventBus, staging_dir: Path):
        super().__init__(machine_id, resource_name, bus, "visa")
        self._staging = Path(staging_dir)
        self._staging.mkdir(parents=True, exist_ok=True)

        self._inst = None
        self._rm = None
        self._config: Optional[KeithleyConfig] = None
        self._block_seq = 0

    @property
    def config(self) -> Optional[KeithleyConfig]:
        return self._config

    # ---- lifecycle ------------------------------------------------------
    async def connect(self) -> str:
        async with self._lock:
            if self._inst is not None:
                self._publish("instrument.error",
                              {"machine_id": self._machine_id,
                               "stage": "connect", "msg": "device already connected"})
                raise InstrumentStateError("device already connected")

            resource_name = self._resource_name
            timeout = self.DEFAULT_TIMEOUT_MS

            def _open():
                rm = pyvisa.ResourceManager()
                inst = None
                try:
                    inst = rm.open_resource(resource_name,
                                            read_termination="\n",
                                            write_termination="\n")
                    inst.timeout = timeout
                    inst.chunk_size = 1024 * 1024
                    idn = inst.query("*IDN?").strip()
                    inst.write("errorqueue.clear()")
                    for line in _HELPER_SCRIPT:
                        inst.write(line)
                    _raise_on_tsp_errors(inst, "load helpers")
                    return rm, inst, idn
                except Exception:
                    # don't leak a half-open session
                    if inst is not None:
                        with suppress(Exception):
                            inst.close()
                    with suppress(Exception):
                        rm.close()
                    raise

            self._rm, self._inst, idn = await self._call("connect", _open)
            self._config = None

        self._publish("instrument.connected",
                      {"machine_id": self._machine_id, "idn": idn})
        return idn

    async def disconnect(self) -> None:
        async with self._lock:
            self.check_connection("disconnect")
            inst, rm = self._inst, self._rm

            def _close():
                # output off first; always try to close even if that fails
                try:
                    inst.write("smu.source.output = smu.OFF")
                finally:
                    try:
                        inst.close()
                    finally:
                        if rm is not None:
                            rm.close()

            try:
                await self._call("disconnect", _close)
            finally:
                self._inst = self._rm = None
                self._config = None

        self._publish("instrument.disconnected",
                      {"machine_id": self._machine_id})

    # ---- commands ------------------------------------------------------
    async def configure(self, cfg: KeithleyConfig, output_on: bool = True) -> None:
        async with self._lock:
            self.check_connection("configure")
            inst = self._inst

            def _configure():
                for line in _config_script(cfg):
                    inst.write(line)
                _raise_on_tsp_errors(inst, "configure")
                if output_on:
                    inst.write("smu.source.output = smu.ON")
                    _raise_on_tsp_errors(inst, "output on")

            await self._call("configure", _configure)
            self._config = cfg

        self._publish("instrument.configured",
                      {"machine_id": self._machine_id,
                       "config": asdict(cfg), "output_on": output_on})

    async def set_output(self, on: bool) -> None:
        async with self._lock:
            self.check_connection("set_output")
            inst = self._inst

            def _set():
                inst.write(f"smu.source.output = {_tsp_bool(on)}")
                _raise_on_tsp_errors(inst, "set_output")

            await self._call("set_output", _set)

        self._publish("instrument.output",
                      {"machine_id": self._machine_id, "on": on})

    async def measure_block(self, duration_s: float = 10.0,
                            label: str = "R_vs_T",
                            meta: Optional[dict] = None) -> dict:
        """
        Let the Keithley measure continuously for duration_s, fetch the whole
        buffer, write it as CSV to staging and publish file_produced.

        `meta` is merged into the file metadata, so control can attach context
        the instrument doesn't know about (e.g. temperature at start/end, task id).
        """
        duration = max(0.1, float(duration_s))

        async with self._lock:
            self.check_connection("measure_block")
            if self._config is None:
                self._publish("instrument.error",
                              {"machine_id": self._machine_id,
                               "stage": "measure_block", "msg": "not configured"})
                raise InstrumentStateError("measure_block called before configure()")

            inst = self._inst
            cfg = self._config
            self._block_seq += 1
            seq = self._block_seq
            fname = f"{datetime.now():%Y-%m-%d_%H-%M-%S}_{label}_block{seq:05d}.csv"
            path = self._staging / fname
            default_timeout = self.DEFAULT_TIMEOUT_MS

            def _measure():
                t0 = time.perf_counter()
                started_at = time.time()

                # the query blocks for the whole block, so timeout must cover it
                inst.timeout = int((duration + 30) * 1000)
                try:
                    n = int(float(inst.query(f"print(cryo_measure_block({duration}))")))
                    points = []
                    if n > 0:
                        raw = inst.query(
                            f"printbuffer(1, {n}, defbuffer1.relativetimestamps, "
                            f"defbuffer1.readings)")
                        points = _parse_pairs(raw, n)
                finally:
                    inst.timeout = default_timeout
                _raise_on_tsp_errors(inst, "measure_block")

                valid = [r for _, r in points if abs(r) < _OVERFLOW]
                info = {
                    "filename": fname if points else None,
                    "n": len(points),
                    "overflow_count": len(points) - len(valid),
                    "mean_ohm": statistics.fmean(valid) if valid else None,
                    "std_ohm": statistics.stdev(valid) if len(valid) > 1 else 0.0,
                    "started_at": started_at,
                    "size_bytes": 0,
                }

                if points:
                    body = "relative_time_s,resistance_ohm\n" + "".join(
                        f"{t:.6f},{r:.10g}\n" for t, r in points)
                    data = body.encode()
                    _write_atomic(path, data)
                    info["size_bytes"] = len(data)

                info["elapsed"] = time.perf_counter() - t0
                return info

            self._publish("instrument.progress",
                          {"machine_id": self._machine_id,
                           "msg": f"measuring block {seq} ({duration:g} s)"})
            info = await self._call("measure_block", _measure)

        self._publish("instrument.measurement_completed", {
            "machine_id": self._machine_id,
            "filename": info["filename"],
            "n": info["n"],
            "mean_ohm": info["mean_ohm"],
            "std_ohm": info["std_ohm"],
            "overflow_count": info["overflow_count"],
            "elapsed_s": info["elapsed"],
        })

        if info["filename"] is not None:
            file_meta = {
                **asdict(cfg),
                "duration_s": duration,
                "block_seq": seq,
                "n_readings": info["n"],
                "overflow_count": info["overflow_count"],
                "mean_ohm": info["mean_ohm"],
                "std_ohm": info["std_ohm"],
                "started_at": info["started_at"],
                **(meta or {}),
            }
            self._publish("instrument.file_produced", {
                "machine_id": self._machine_id,
                "kind": "keithley_block_csv",
                "path": str(path),
                "original_name": fname,
                "size_bytes": info["size_bytes"],
                "captured_at": time.time(),
                "meta": file_meta,
            })

        return info