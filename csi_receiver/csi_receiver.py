"""
CSI receiver for the lab PC: saves the CSI blocks that the ESP32-S3 mesh sink uploads over Wi-Fi.
Every ~75 s the sink pauses the measurement, sends one ~60 s block here (TCP port 5005) and goes
on measuring. Each block is on disk as soon as it arrives. One file, needs only Python 3 + numpy.
Recording hours: RECORD_HOURS below (default 00:00-08:00 every night, --hours to change, "always" =
all day). Outside them the blocks are answered at once (the sink goes on measuring) but not saved.

Commands (python3 csi_receiver.py <command>):
    network-setup     once: join the sink's Wi-Fi (NU_Devices) with this PC's Wi-Fi adapter. Firewall
                      on that adapter: only the receiver's port, only from the sink's MAC, comes in.
                      Prints the IP for the sink. (--allow-any: any device, for send-test)
    start             receive in the background; keeps running after logout, restarts after errors
    status            running? last block, links, blocks today, disk space
    log               show the log and follow it
    stop              stop it
    autostart on|off  as a system service that also starts after every reboot (instead of start)
    run               receive in this terminal (also: no command at all)
    send-test HOST    from another computer on the sink's Wi-Fi: is the receiver at HOST reachable?
    network-undo      leave the Wi-Fi and remove the firewall rules: the PC is as before

Saved in data/<room>/ next to this script:
    csi/2026-12/2026-12-22/         one folder per day (a normal session folder):
        rx_sink.bin.gz              all CSI records of that day (binary, gzip)
        blocks.csv                  one row per block: start, end, records, links, gap
        session.json                what is in the folder (links, rates, sink stats)
    csi/2026-12/2026-12-22_part2/   the same day after an interruption (receiver or sink restarted)
    summary/2026-12-22.csv.gz       every 10 s per link: RSSI, motion, mean amplitude (small)
    logs/health.csv                 one row per block: links, slowest link, missing blocks, disk
    logs/events.log                 start/stop, new folders, warnings
    logs/receiver.log               everything the receiver prints (start / autostart)

Disk: ~4-5 GB per day. Below 2 GB free, old days are thinned to every 6th hour, then the oldest
are deleted. Summaries are always kept. Read the data with the project's analysis code
(analysis/session.py: load_session(day_folder, start="14:00", end="16:00")).
"""

import argparse
import getpass
import collections
import gzip
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import zlib
from datetime import datetime
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent

# ---- settings (change here, or per run: --room / --port) ------------------------------------
ROOM = "ecl_conf_room"      # data goes to data/<ROOM>/
PORT = 5005                 # TCP port the sink uploads to (CONFIG_CSI_UPLOAD_PORT)
WIFI_SSID = "NU_Devices"    # the sink's Wi-Fi; network-setup joins it (asks for the password)
EXPECT_LINKS = 12           # 4 boards: every board receives from the 3 others
SINK_MAC = "1a:00:00:00:00:07"  # the S3 (fixed in its firmware): the only device let in over the Wi-Fi
RECORD_HOURS = "00:00-08:00"    # save only between these times every day ("" = always). Outside them the
                                # sink's blocks are answered (so it goes on at once) but not saved.
# ----------------------------------------------------------------------------------------------
N_SC = 52
# a record as the sink sends it (blk_rec_t in firmware/csi_node/main/main.c), little endian
REC_IN = np.dtype([("t_us", "<u4"), ("tx", "u1"), ("rx", "u1"), ("seq", "<u4"), ("rssi", "i1"),
                   ("noise", "i1"), ("rx_us", "<u4"), ("csi", "i1", (2 * N_SC,))])
# a record as stored in rx_sink.bin.gz: the sink's clock replaced by Unix time (read by analysis/csi_io.py)
REC_OUT = np.dtype([("t", "<f8"), ("tx", "u1"), ("rx", "u1"), ("seq", "<u4"), ("rssi", "i1"),
                    ("noise", "i1"), ("rx_us", "<u4"), ("csi", "i1", (2 * N_SC,))])
assert REC_IN.itemsize == 120 and REC_OUT.itemsize == 124
MOTION_WIN_S = 2.0          # as the kNN features


def free_gb(path) -> float:
    return shutil.disk_usage(path).free / 1e9


def clock_ok() -> bool:
    """False while the clock is obviously unset (a BeagleBone without network or RTC boots in the past)."""
    return datetime.now().year >= 2026


def load_room(name):
    if not name:
        return None
    for p in (Path(name), ROOT / "rooms" / f"{name}.json"):
        if p.suffix == ".json" and p.exists():
            try:
                return json.loads(p.read_text())
            except ValueError:
                return None
    return None


def parse_hours(spec):
    """"00:00-08:00" -> (0, 480) minutes after midnight; "" / "always" -> None."""
    if not spec or spec.strip().lower() in ("always", "-", "none"):
        return None
    a, b = (x.strip() for x in spec.split("-"))
    m = [int(x.split(":")[0]) * 60 + int((x.split(":") + ["0"])[1]) for x in (a, b)]
    return None if m[0] == m[1] else (m[0], m[1])


def in_hours(t, hours) -> np.ndarray:
    """True where the Unix times t are inside the daily window (local time; may pass midnight)."""
    t = np.atleast_1d(np.asarray(t, float))
    if hours is None:
        return np.ones(len(t), bool)
    off = time.localtime(float(t[0]) if len(t) else time.time()).tm_gmtoff
    m = ((t + off) % 86400) / 60
    s, e = hours
    return (m >= s) & (m < e) if s < e else (m >= s) | (m < e)


def next_change(hours, now=None):
    """(recording now?, Unix time of the next start or stop)."""
    now = time.time() if now is None else now
    inside = bool(in_hours([now], hours)[0])
    t = (now // 60 + 1) * 60
    while bool(in_hours([t], hours)[0]) == inside:
        t += 60
    return inside, t


def amplitudes(rec) -> np.ndarray:
    """(n, 52) |CSI| scaled to unit length per record (as the kNN's norm_amp)."""
    c = rec["csi"].astype(np.float32)
    a = np.hypot(c[:, 0::2], c[:, 1::2])                       # pairs are (imag, real)
    return a / (np.linalg.norm(a, axis=1, keepdims=True) + 1e-12)


# --------------------------------------------------------------------------- #
# Summary rows                                                                 #
# --------------------------------------------------------------------------- #

SUMMARY_COLS = ["unix_s", "local_time", "tx", "rx", "frames", "rate_hz", "rssi", "noise", "motion"] + \
               [f"a{k}" for k in list(range(-26, 0)) + list(range(1, 27))]


def summarise(rec, t0, t1, period=10.0, min_frames=20) -> list:
    """One row per link and `period` s between t0 and t1 (Unix s)."""
    rows = []
    links = np.unique(rec["tx"].astype(int) * 256 + rec["rx"])
    edges = np.linspace(t0, t1, max(1, int(round((t1 - t0) / period))) + 1)   # equal windows of ~period s
    for w0, w1 in zip(edges[:-1], edges[1:]):
        win = rec[(rec["t"] >= w0) & (rec["t"] < w1)]
        for code in links:
            r = win[(win["tx"].astype(int) * 256 + win["rx"]) == code]
            if len(r) < min_frames:
                continue
            r = r[np.argsort(r["t"])]
            a = amplitudes(r)
            mots = []
            for m0 in np.arange(w0, w1 - MOTION_WIN_S + 1e-9, MOTION_WIN_S):
                sel = (r["t"] >= m0) & (r["t"] < m0 + MOTION_WIN_S)
                if sel.sum() >= 10:
                    s = a[sel]
                    mots.append(np.mean(np.std(s, axis=0)) / (np.mean(s) + 1e-12))
            mid = (w0 + w1) / 2
            rows.append([f"{mid:.1f}", datetime.fromtimestamp(mid).strftime("%Y-%m-%d %H:%M:%S"),
                         code // 256, code % 256, len(r), f"{len(r) / (w1 - w0):.1f}",
                         f"{r['rssi'].mean():.1f}", f"{r['noise'].mean():.1f}",
                         f"{np.mean(mots):.5f}" if mots else "nan"] + [f"{x:.5f}" for x in a.mean(0)])
    return rows


# --------------------------------------------------------------------------- #
# Day folders                                                                  #
# --------------------------------------------------------------------------- #

class DayFolder:
    def __init__(self, csi_dir, stamp, room_name, boot):
        month = Path(csi_dir) / stamp[:7]                    # csi/2026-12/2026-12-22
        path = month / stamp
        k = 2
        while path.exists():                 # recording interrupted and restarted the same day
            path = month / f"{stamp}_part{k}"
            k += 1
        path.mkdir(parents=True)
        self.path, self.stamp, self.room_name, self.boot = path, stamp, room_name, boot
        self.link_n = collections.Counter()
        self.n = 0
        self.blocks = 0
        self.t_first = self.t_last = None
        self.probe_rate = 50
        self.stats = []
        self.seconds_measured = 0.0

    def add(self, rec, head, t0, t1, gap_s, stats_lines):
        with gzip.open(self.path / "rx_sink.bin.gz", "ab", compresslevel=1) as f:   # one gzip member per block
            f.write(rec.tobytes())
        self.n += len(rec)
        self.blocks += 1
        self.seconds_measured += t1 - t0
        codes, counts = np.unique(rec["tx"].astype(int) * 256 + rec["rx"], return_counts=True)
        for c, n in zip(codes, counts):
            self.link_n[(int(c) // 256, int(c) % 256)] += int(n)
        self.t_first = t0 if self.t_first is None else self.t_first
        self.t_last = t1
        self.probe_rate = head.get("rate", self.probe_rate)
        self.stats = stats_lines[-20:]
        p = self.path / "blocks.csv"
        new = not p.exists()
        with open(p, "a") as f:
            if new:
                f.write("block,boot,unix_start,unix_end,local_start,records,links,gap_before_s\n")
            f.write(f"{head['block']},{head.get('boot', 0)},{t0:.3f},{t1:.3f},"
                    f"{datetime.fromtimestamp(t0):%H:%M:%S},{len(rec)},{len(codes)},"
                    f"{'' if gap_s is None else f'{gap_s:.2f}'}\n")
        self.write_meta()

    def write_meta(self):
        dur = self.seconds_measured
        meta = {
            "name": f"{self.room_name}_{self.path.name}",
            "notes": "CSI blocks uploaded over Wi-Fi (csi_receiver.py); gaps between blocks, see blocks.csv",
            "start": datetime.fromtimestamp(self.t_first).isoformat(timespec="seconds") if self.t_first else None,
            "end": datetime.fromtimestamp(self.t_last).isoformat(timespec="seconds") if self.t_last else None,
            "clock": {"t_host": "Unix time, s (the sink's clock, set from the receiver's clock at each upload)",
                      "monotonic_at_start_s": self.t_first, "unix_at_start_s": self.t_first,
                      "clock_ok": clock_ok()},
            "duration_s": round((self.t_last or 0) - (self.t_first or 0), 1),
            "measured_s": round(dur, 1),
            "mesh": True,
            "blocks": self.blocks,
            "probe_rate": self.probe_rate,
            "ports": [{"port": "wifi", "role": "SINK", "file": "rx_sink.bin.gz", "n_frames": self.n,
                       "link_frames": {f"tx{a}-rx{b}": n for (a, b), n in sorted(self.link_n.items())},
                       "link_rate_hz": {f"tx{a}-rx{b}": round(n / max(dur, 1e-9), 2)
                                        for (a, b), n in sorted(self.link_n.items())},
                       "stats": self.stats}],
            "links": sorted([list(k) for k in self.link_n]),
            "sink_boot": self.boot,
            "room_name": self.room_name,
            "room": load_room(self.room_name),
        }
        tmp = self.path / "session.json.tmp"
        tmp.write_text(json.dumps(meta, indent=1))
        os.replace(tmp, self.path / "session.json")


def _members(path):
    """The blocks (gzip members) of a day file as record arrays; stops at a cut."""
    with open(path, "rb") as f:
        buf = f.read(1 << 20)
        while buf:
            d, out = zlib.decompressobj(31), []
            try:
                while True:
                    out.append(d.decompress(buf))
                    if d.eof:
                        buf = d.unused_data or f.read(1 << 20)
                        break
                    buf = f.read(1 << 20)
                    if not buf:
                        break
            except zlib.error:
                pass
            data = b"".join(out)
            if not d.eof:
                return
            yield np.frombuffer(data[: len(data) - len(data) % REC_OUT.itemsize], dtype=REC_OUT)


def thin_day(folder: Path, keep_every) -> None:
    """Keep only the blocks that start in every keep_every'th hour of the day (rewrites the file)."""
    f = folder / "rx_sink.bin.gz"
    if f.exists():
        tmp = f.with_suffix(".tmp")
        with open(tmp, "wb") as out:
            for r in _members(f):
                if len(r) and datetime.fromtimestamp(r["t"][0]).hour % keep_every == 0:
                    out.write(gzip.compress(r.tobytes(), compresslevel=1))
        os.replace(tmp, f)
    b = folder / "blocks.csv"
    if b.exists():
        lines = b.read_text().splitlines()
        keep = [l for l in lines[1:] if datetime.fromtimestamp(float(l.split(",")[2])).hour % keep_every == 0]
        b.write_text("\n".join(lines[:1] + keep) + "\n")
    (folder / "THINNED").write_text(f"only every {keep_every}th hour kept, {datetime.now():%Y-%m-%d %H:%M}\n")


def day_folders(csi_dir) -> list:
    """All day folders (csi/YYYY-MM/YYYY-MM-DD[_partN]), oldest first."""
    return sorted((p for p in Path(csi_dir).glob("????-??/????-??-??*") if p.is_dir()), key=lambda p: p.name)


def thin(days_dir, reserve_gb, keep_every, protect, log, headroom_gb=1.0) -> int:
    """Free space below reserve: thin old days (oldest first, never the newest day), then delete
    the oldest days. Returns how many days were thinned or deleted."""
    if free_gb(days_dir) >= reserve_gb:
        return 0
    folders = [p for p in day_folders(days_dir) if p != protect]
    newest_day = max((p.name[:10] for p in folders), default=None)
    old = [p for p in folders if p.name[:10] != newest_day]
    n = 0
    for p in old:
        if free_gb(days_dir) >= reserve_gb + headroom_gb:
            return n
        if not (p / "THINNED").exists():
            thin_day(p, keep_every)
            n += 1
            log(f"disk: thinned {p.name} to every {keep_every}th hour (free {free_gb(days_dir):.1f} GB)")
    while free_gb(days_dir) < reserve_gb + headroom_gb and old:
        pick = old.pop(0)
        shutil.rmtree(pick, ignore_errors=True)
        if not any(pick.parent.iterdir()):
            pick.parent.rmdir()                              # empty month folder
        n += 1
        log(f"disk: deleted {pick.name} (free {free_gb(days_dir):.1f} GB)")
    return n


# --------------------------------------------------------------------------- #
# Receiver                                                                     #
# --------------------------------------------------------------------------- #

class Receiver:
    HEALTH_COLS = ["unix_s", "local_time", "clock_ok", "block", "boot", "missing_blocks", "records", "measured_s",
                   "upload_s", "links", "slowest_link", "slowest_hz", "free_gb", "deleted", "folder", "sink_stats"]

    def __init__(self, a):
        self.a = a
        self.base = Path(a.out) / a.room
        self.days_dir = self.base / "csi"
        self.days_dir.mkdir(parents=True, exist_ok=True)
        (self.base / "logs").mkdir(exist_ok=True)
        (self.base / "summary").mkdir(exist_ok=True)
        self.folder = None
        self.last = None                 # (boot, block, t1) of the last stored block
        self.deleted = 0
        self.blocks = 0
        self.last_block_wall = time.time()
        self.stop = False
        self.hours = parse_hours(getattr(a, "hours", ""))
        self.skipping = None                 # outside the recording hours (None: not known yet)

    def log(self, msg):
        line = f"{datetime.now():%Y-%m-%d %H:%M:%S}  {msg}"
        print(line, flush=True)
        with open(self.base / "logs" / "events.log", "a") as f:
            f.write(line + "\n")

    def _health(self, t_recv, block, boot, missing, rec, t0, t1, stats_lines, folder):
        codes, counts = np.unique(rec["tx"].astype(int) * 256 + rec["rx"], return_counts=True)
        dur = max(t1 - t0, 1e-9)
        slow = (int(codes[np.argmin(counts)]), counts.min() / dur) if len(codes) else (0, 0.0)
        sink_stats = next((s for s in stats_lines if s.startswith("MESH_STATS")), "")
        p = self.base / "logs" / "health.csv"
        new = not p.exists()
        with open(p, "a") as f:
            if new:
                f.write(",".join(self.HEALTH_COLS) + "\n")
            f.write(",".join(map(str, [f"{t_recv:.0f}", f"{datetime.now():%Y-%m-%d %H:%M:%S}", int(clock_ok()),
                                       block, boot, missing, len(rec), f"{dur:.1f}", f"{t_recv - t1:.1f}",
                                       len(codes), f"tx{slow[0] // 256}-rx{slow[0] % 256}", f"{slow[1]:.1f}",
                                       f"{free_gb(self.days_dir):.2f}", self.deleted, folder,
                                       '"' + sink_stats.replace('"', "'") + '"'])) + "\n")
        if len(codes) < self.a.expect_links:
            self.log(f"warning: block {block} has only {len(codes)} links (expected {self.a.expect_links})")

    # -- one block --
    def store(self, head, stats_text, data, t_recv):
        boot, block = head.get("boot", 0), int(head["block"])
        if self.last and self.last[0] == boot and self.last[1] == block:
            return "repeat"                                     # the sink did not get our OK: sent again
        rec_in = np.frombuffer(data, dtype=REC_IN)
        # the sink's clock -> Unix time: "now_us" was read just before sending (network delay: ms)
        now_lo = int(head["now_us"]) & 0xFFFFFFFF
        age_s = ((now_lo - rec_in["t_us"].astype(np.int64)) % (1 << 32)) / 1e6
        rec = np.empty(len(rec_in), REC_OUT)
        for k in ("tx", "rx", "seq", "rssi", "noise", "rx_us", "csi"):
            rec[k] = rec_in[k]
        rec["t"] = t_recv - age_s
        t0 = t_recv - (int(head["now_us"]) - int(head["t0_us"])) / 1e6
        t1 = t_recv - (int(head["now_us"]) - int(head["t1_us"])) / 1e6
        stats_lines = [s for s in stats_text.splitlines() if s]

        missing, gap = 0, None
        if self.last and self.last[0] == boot:
            missing = max(block - self.last[1] - 1, 0)
            gap = t0 - self.last[2]
            if missing:
                self.log(f"warning: {missing} block(s) missing before block {block} (upload failed on the sink)")
        elif self.last:
            self.log(f"sink restarted (boot id {self.last[0]} -> {boot})")

        (self.base / "logs" / "last_contact.txt").write_text(f"{t_recv:.0f} block {block} from the sink\n")
        if self.hours:
            keep = in_hours(rec["t"], self.hours) if len(rec) else in_hours([t0], self.hours)
            if not keep.any():                                 # daytime: answered, not saved
                self.last = (boot, block, t1)
                self.blocks += 1
                self.last_block_wall = time.time()
                if self.skipping is not True:
                    self.log(f"outside the recording hours ({self.a.hours}): blocks are not saved until "
                             f"{datetime.fromtimestamp(next_change(self.hours, t1)[1]):%Y-%m-%d %H:%M}")
                    self.skipping = True
                return "outside hours"
            if len(rec) and not keep.all():                    # a block across the start or the stop
                rec = rec[keep]
                t0, t1 = max(t0, float(rec["t"].min())), min(t1, float(rec["t"].max()))
            if self.skipping is not False:
                self.log(f"recording hours ({self.a.hours}): saving until "
                         f"{datetime.fromtimestamp(next_change(self.hours, t1)[1]):%Y-%m-%d %H:%M}")
                self.skipping = False

        if not len(rec):                                       # nothing measured (nodes off): health row only
            self._health(t_recv, block, boot, missing, rec, t0, t1, stats_lines, "-")
            self.last = (boot, block, t1)
            self.blocks += 1
            self.last_block_wall = time.time()
            return "empty"
        stamp = datetime.fromtimestamp(t0).strftime("%Y-%m-%d")
        if self.folder is None or self.folder.stamp != stamp or self.folder.boot != boot:
            self.deleted += thin(self.days_dir, self.a.reserve_gb, self.a.keep_every, None, self.log)
            self.folder = DayFolder(self.days_dir, stamp, self.a.room, boot)
            self.log(f"folder {self.folder.path.relative_to(self.base)}, free {free_gb(self.days_dir):.1f} GB")
        self.folder.add(rec, head, t0, t1, gap, stats_lines)

        rows = summarise(rec, t0, t1, self.a.summary_s)
        if rows:
            p = self.base / "summary" / f"{datetime.fromtimestamp(t0):%Y-%m-%d}.csv.gz"
            new = not p.exists()
            with gzip.open(p, "at", compresslevel=6) as f:
                if new:
                    f.write(",".join(SUMMARY_COLS) + "\n")
                f.write("".join(",".join(map(str, r)) + "\n" for r in rows))

        self._health(t_recv, block, boot, missing, rec, t0, t1, stats_lines, self.folder.path.name)
        self.last = (boot, block, t1)
        self.blocks += 1
        self.last_block_wall = time.time()
        return "ok"

    def handle(self, conn, addr):
        conn.settimeout(30)
        f = conn.makefile("rb")
        line = f.readline(4096)
        t_recv = time.time()
        head = json.loads(line)
        if head.get("magic") != "CSIBLK" or int(head.get("rec", 0)) != REC_IN.itemsize:
            raise ValueError(f"not a CSI block: {line[:80]!r}")
        if head.get("test"):                                      # --send-test: check the path, store nothing
            f.read(int(head.get("stats_len", 0)) + int(head["count"]) * REC_IN.itemsize)
            conn.sendall(f"OK {head['block']}\n".encode())
            self.log(f"test block from {addr[0]} OK (network path works; not saved)")
            return
        stats = f.read(int(head.get("stats_len", 0))).decode("ascii", "ignore")
        n = int(head["count"]) * REC_IN.itemsize
        data = f.read(n)
        if len(data) != n:
            raise ValueError(f"block {head.get('block')}: {len(data)} of {n} bytes")
        result = self.store(head, stats, data, t_recv)
        conn.sendall(f"OK {head['block']}\n".encode())          # only after it is on the card
        if result == "outside hours":
            return
        print(f"{datetime.now():%H:%M:%S}  block {head['block']} from {addr[0]}: {head['count']} records "
              f"({n / 1e6:.1f} MB) {result}", flush=True)

    def run(self):
        a = self.a
        self.log(f"start: room {a.room}, listening on port {a.port}, out {self.base}, clock_ok={clock_ok()}, "
                 f"free {free_gb(self.days_dir):.1f} GB")
        if not clock_ok():
            self.log("warning: the clock is not set (no network/RTC) - times and folder names will be wrong")
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("", a.port))
        srv.listen(2)
        srv.settimeout(1.0)
        if a.announce_port:
            threading.Thread(target=announce, args=(a.port, a.announce_port, lambda: self.stop),
                             daemon=True, name="announce").start()
        warned = False
        t_end = time.time() + a.duration if a.duration else None
        while not self.stop and (t_end is None or time.time() < t_end) and \
                (a.max_blocks == 0 or self.blocks < a.max_blocks):
            try:
                conn, addr = srv.accept()
            except socket.timeout:
                quiet = time.time() - self.last_block_wall
                if quiet > a.quiet_s and not warned:
                    self.log(f"warning: no block for {quiet:.0f} s (sink off, or not on the network?)")
                    warned = True
                continue
            warned = False
            try:
                with conn:
                    self.handle(conn, addr)
            except Exception as e:  # noqa: BLE001 - a broken upload: the sink retries
                self.log(f"upload from {addr[0]} failed: {type(e).__name__}: {e}")
        srv.close()
        self.log(f"stop: {self.blocks} blocks received")
        return self.base


def announce(tcp_port, udp_port, stop, period=1.0):
    """Broadcast "CSIRX <tcp port>" every second on every network of this computer, so the sink
    (CONFIG_CSI_UPLOAD_HOST="auto") finds the receiver even when its IP changes."""
    msg = f"CSIRX {tcp_port}".encode()
    while not stop():
        for ip in local_ips() or ["0.0.0.0"]:
            try:
                with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as u:
                    u.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
                    u.bind((ip, 0))                       # leave through this network's interface
                    u.sendto(msg, ("255.255.255.255", udp_port))
            except OSError:
                pass
        time.sleep(period)


def local_ips() -> list:
    """This computer's IPv4 addresses (the one on the sink's Wi-Fi goes into CONFIG_CSI_UPLOAD_HOST)."""
    ips = set()
    try:
        ips.update(subprocess.run(["hostname", "-I"], capture_output=True, text=True, timeout=5).stdout.split())
    except (OSError, subprocess.SubprocessError):
        pass
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))
        ips.add(s.getsockname()[0])
        s.close()
    except OSError:
        pass
    try:
        ips.update(i[4][0] for i in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET))
    except OSError:
        pass
    return sorted(i for i in ips if "." in i and not i.startswith("127."))


# --------------------------------------------------------------------------- #
# Commands                                                                     #
# --------------------------------------------------------------------------- #

SERVICE = "csi-receiver"
LINUX = sys.platform.startswith("linux")


def sh(cmd, check=False, quiet=False, sudo=False):
    """Run a command; returns (ok, output)."""
    if sudo and os.geteuid() != 0:
        cmd = ["sudo"] + cmd
    r = subprocess.run(cmd, capture_output=quiet, text=True)
    if check and r.returncode:
        raise SystemExit(f"failed: {' '.join(cmd)}")
    return r.returncode == 0, (r.stdout or "") if quiet else ""


def need_linux(what):
    if not LINUX:
        raise SystemExit(f"'{what}' works on Linux only (the lab PC). Here, run the receiver in this window:"
                         f"  python {Path(__file__).name} run")


def room_dir(a) -> Path:
    return Path(a.out) / a.room


def pid_file(a) -> Path:
    return room_dir(a) / "logs" / "receiver.pid"


def log_file(a) -> Path:
    return room_dir(a) / "logs" / "receiver.log"


def running_pid(a):
    """PID of a receiver started with 'start', or None."""
    try:
        pid = int(pid_file(a).read_text())
        os.kill(pid, 0)
        return pid
    except (OSError, ValueError):
        return None


def service_active() -> bool:
    return LINUX and shutil.which("systemctl") is not None and \
        subprocess.run(["systemctl", "is-active", "--quiet", SERVICE]).returncode == 0


def run_args(a) -> list:
    return ["--room", a.room, "--out", str(Path(a.out).resolve()), "--port", str(a.port), "--hours", a.hours,
            "run", "--forever"]


def cmd_run(a):
    """Receive in this terminal. --forever: start again after an error (used by start / autostart)."""
    state = {"stop": False, "rx": None}

    def _stop(*_):
        state["stop"] = True
        if state["rx"]:
            state["rx"].stop = True
    signal.signal(signal.SIGINT, _stop)
    signal.signal(signal.SIGTERM, _stop)
    print(f"CSI receiver: room {a.room}, port {a.port}, saving to {room_dir(a)}")
    print(f"recording hours: {schedule_text(a)}")
    print(f"this computer: {', '.join(local_ips()) or '?'}  (the sink must be flashed with the one on its Wi-Fi)")
    while not state["stop"]:
        try:
            state["rx"] = Receiver(a)
            state["rx"].run()
        except Exception as e:  # noqa: BLE001 - e.g. the port is still in use, a full disk
            print(f"{datetime.now():%Y-%m-%d %H:%M:%S}  receiver error: {type(e).__name__}: {e}", flush=True)
            if not a.forever:
                raise
        if not a.forever or state["stop"]:
            break
        print("restarting in 10 s", flush=True)
        for _ in range(10):
            if state["stop"]:
                break
            time.sleep(1)
    return 0


def cmd_start(a):
    need_linux("start")
    if service_active():
        print(f"already running as a service (autostart on). See: python3 {Path(__file__).name} status")
        return 0
    if running_pid(a):
        print(f"already running (pid {running_pid(a)}).")
        return 0
    log_file(a).parent.mkdir(parents=True, exist_ok=True)
    with open(log_file(a), "a") as log:
        p = subprocess.Popen([sys.executable, "-u", str(Path(__file__).resolve())] + run_args(a),
                             stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, start_new_session=True)
    pid_file(a).write_text(str(p.pid))
    time.sleep(2)
    if p.poll() is not None:
        pid_file(a).unlink(missing_ok=True)
        print(f"it stopped right away; the end of {log_file(a)}:")
        print("".join(log_file(a).read_text().splitlines(True)[-10:]))
        return 1
    print(f"started in the background (pid {p.pid}). It keeps running after you log out.")
    print(f"  status:  python3 {Path(__file__).name} status")
    print(f"  watch:   python3 {Path(__file__).name} log")
    print(f"  stop:    python3 {Path(__file__).name} stop")
    print(f"After a reboot it does not start by itself; for that: python3 {Path(__file__).name} autostart on")
    return 0


def cmd_stop(a):
    need_linux("stop")
    if service_active():
        print(f"it runs as a service: python3 {Path(__file__).name} autostart off   (stops it and no start at boot)")
        return 1
    pid = running_pid(a)
    if not pid:
        print("not running.")
        return 0
    os.kill(pid, signal.SIGTERM)
    for _ in range(30):
        if not running_pid(a):
            break
        time.sleep(0.5)
    pid_file(a).unlink(missing_ok=True)
    print("stopped.")
    return 0


def schedule_text(a) -> str:
    hours = parse_hours(a.hours)
    if hours is None:
        return "all day"
    inside, t = next_change(hours)
    return (f"{a.hours} daily - now RECORDING, until {datetime.fromtimestamp(t):%H:%M}" if inside else
            f"{a.hours} daily - now NOT saving (daytime), next start {datetime.fromtimestamp(t):%a %H:%M}")


def cmd_status(a):
    base = room_dir(a)
    if LINUX:
        pid = running_pid(a)
        how = "running as a service (starts at boot)" if service_active() else \
              f"running in the background (pid {pid})" if pid else "NOT running"
        print(f"receiver:   {how}")
    print(f"this PC:    {', '.join(local_ips()) or '?'}")
    print(f"schedule:   {schedule_text(a)}")
    print(f"data:       {base}")
    lc = base / "logs" / "last_contact.txt"
    if lc.exists():
        seen = time.time() - float(lc.read_text().split()[0])
        print(f"sink:       last heard {seen / 60:.0f} min ago" + ("  <- WARNING: the S3 is not reaching this PC"
                                                                 if seen > 300 else ""))
    if base.exists():
        print(f"free disk:  {free_gb(base):.1f} GB")
    h = base / "logs" / "health.csv"
    rows = [r.split(",") for r in h.read_text().splitlines()[1:]] if h.exists() else []
    if not rows:
        print("blocks:     none saved yet")
        return 0
    last = rows[-1]
    ago = time.time() - float(last[0])
    today = datetime.now().strftime("%Y-%m-%d")
    rows_today = [r for r in rows if r[1].startswith(today)]
    print(f"last block: {last[1]} ({ago / 60:.0f} min ago): {last[6]} records, {last[9]} links, "
          f"slowest {last[10]} {last[11]} Hz")
    print(f"today:      {len(rows_today)} blocks, {sum(int(r[6]) for r in rows_today):,} records, "
          f"{sum(int(r[5]) for r in rows_today)} missing")
    folders = day_folders(base / "csi")
    if folders:
        size = sum(f.stat().st_size for f in folders[-1].iterdir()) / 1e6
        print(f"newest day: {folders[-1].relative_to(base)} ({size:.0f} MB); {len(folders)} day folders in all")
    hours = parse_hours(a.hours)
    if ago > 300 and (hours is None or next_change(hours)[0]):
        print("WARNING: no block for more than 5 min: is the sink powered and on its Wi-Fi? "
              "Has this PC's IP changed?")
    elif int(last[9]) < a.expect_links:
        print(f"WARNING: only {last[9]} of {a.expect_links} links: a board is off or out of range")
    return 0


def cmd_log(a):
    f = log_file(a)
    if not f.exists():
        f = room_dir(a) / "logs" / "events.log"
    if not f.exists():
        raise SystemExit("no log yet")
    print("".join(f.read_text().splitlines(True)[-30:]), end="")
    print("--- following (Ctrl+C to quit) ---", flush=True)
    with open(f) as fh:
        fh.seek(0, 2)
        try:
            while True:
                line = fh.readline()
                print(line, end="", flush=True) if line else time.sleep(1)
        except KeyboardInterrupt:
            return 0


def wifi_iface(a) -> str:
    if a.iface:
        return a.iface
    ok, out = sh(["nmcli", "-t", "-f", "DEVICE,TYPE", "device"], quiet=True)
    for line in out.splitlines():
        dev, _, typ = line.partition(":")
        if typ == "wifi":
            return dev
    raise SystemExit("no Wi-Fi adapter found (nmcli device). Plug in the USB Wi-Fi adapter, or give --iface")


def port_rule(iface, port, mac=None):
    rule = ["-i", iface, "-p", "tcp", "--dport", str(port)]
    return rule + (["-m", "mac", "--mac-source", mac] if mac else []) + ["-j", "ACCEPT"]


def firewall_rules(iface, port, mac=None):
    """Only for traffic arriving over the Wi-Fi: replies, and the receiver's port from the sink's MAC
    (from anyone if mac is None), come in; everything else is dropped. The wired network is not touched."""
    return [("iptables", ["-i", iface, "-m", "conntrack", "--ctstate", "ESTABLISHED,RELATED", "-j", "ACCEPT"]),
            ("iptables", port_rule(iface, port, mac)),
            ("iptables", ["-i", iface, "-j", "DROP"]),
            ("ip6tables", ["-i", iface, "-j", "DROP"])]


def remove_rule(tool, rule):
    while sh([tool, "-C", "INPUT"] + rule, quiet=True, sudo=True)[0]:
        sh([tool, "-D", "INPUT"] + rule, quiet=True, sudo=True)


def cmd_network_setup(a):
    need_linux("network-setup")
    if not shutil.which("nmcli"):
        raise SystemExit("nmcli (NetworkManager) not found")
    iface = wifi_iface(a)
    mac = None if a.allow_any else a.sink_mac
    print(f"1/4  firewall on the Wi-Fi adapter {iface}: only port {a.port}, "
          + ("from ANY device (for send-test; run network-setup again without --allow-any afterwards)" if mac is None
             else f"only from the sink {mac}") + "; the wired network is not touched")
    remove_rule("iptables", port_rule(iface, a.port, a.sink_mac if mac is None else None))   # the other variant
    pos = {"iptables": 1, "ip6tables": 1}
    for tool, rule in firewall_rules(iface, a.port, mac):
        if not sh([tool, "-C", "INPUT"] + rule, quiet=True, sudo=True)[0]:
            sh([tool, "-I", "INPUT", str(pos[tool])] + rule, check=True, sudo=True)
        pos[tool] += 1
    print(f"2/4  looking for {a.ssid}")
    sh(["nmcli", "radio", "wifi", "on"], sudo=True)
    sh(["nmcli", "device", "wifi", "rescan", "ifname", iface], quiet=True, sudo=True)
    time.sleep(4)
    ok, out = sh(["nmcli", "-t", "-f", "SSID,SIGNAL", "device", "wifi", "list", "ifname", iface], quiet=True, sudo=True)
    signals = [int(l.rsplit(":", 1)[1]) for l in out.splitlines() if l.rsplit(":", 1)[0] == a.ssid and l[-1].isdigit()]
    if not signals:
        raise SystemExit(f"{a.ssid} is not visible from here. Try the adapter on a USB extension cable nearer the "
                         f"door/window, or ask IT to allow TCP {a.port} from {a.ssid} to this PC's wired IP.")
    print(f"     found, signal {max(signals)}/100" + ("  (weak: may drop now and then)" if max(signals) < 30 else ""))
    print(f"3/4  connecting (it asks for the {a.ssid} password; it is not stored in this script)")
    if sh(["nmcli", "-t", "-f", "NAME", "connection", "show"], quiet=True)[1].splitlines().count(a.ssid):
        sh(["nmcli", "connection", "up", a.ssid], check=True, sudo=True)
    else:
        sh(["nmcli", "--ask", "device", "wifi", "connect", a.ssid, "ifname", iface, "name", a.ssid], check=True, sudo=True)
    # internet and everything else stay on the cable
    sh(["nmcli", "connection", "modify", a.ssid, "ipv4.never-default", "yes", "ipv6.never-default", "yes",
        "connection.autoconnect", "yes"], check=True, sudo=True)
    sh(["nmcli", "connection", "up", a.ssid], quiet=True, sudo=True)
    print("4/4  address on the Wi-Fi")
    ip = ""
    for _ in range(15):
        ok, out = sh(["ip", "-4", "-o", "addr", "show", iface], quiet=True)
        if "inet " in out:
            ip = out.split("inet ")[1].split("/")[0]
            break
        time.sleep(1)
    if not ip:
        raise SystemExit("connected, but no IP address yet; run network-setup again in a minute")
    note = room_dir(a) / "logs" / "network.txt"
    note.parent.mkdir(parents=True, exist_ok=True)
    note.write_text(f"{datetime.now():%Y-%m-%d %H:%M}  {a.ssid} on {iface}: {ip}\n")
    print(f"\nDone. This PC on {a.ssid}: {ip}")
    print(f"Flash the S3 with   CONFIG_CSI_UPLOAD_HOST=\"{ip}\"   (firmware/csi_node/sdkconfig.defaults.upload)")
    if mac:
        print(f"Only the sink can connect. To check from a laptop with send-test, first run "
              f"network-setup --allow-any, then network-setup again.")
    else:
        print(f"Check from a laptop on {a.ssid}:   python {Path(__file__).name} send-test {ip}")
        print("Afterwards run network-setup again (without --allow-any): then only the sink is let in.")
    print(f"Undo all of this:   python3 {Path(__file__).name} network-undo")
    return 0


def cmd_network_undo(a):
    need_linux("network-undo")
    iface = wifi_iface(a)
    sh(["nmcli", "connection", "delete", a.ssid], quiet=True, sudo=True)
    for tool, rule in firewall_rules(iface, a.port, a.sink_mac) + firewall_rules(iface, a.port, None):
        remove_rule(tool, rule)
    print(f"done: {a.ssid} forgotten and the Wi-Fi firewall rules removed. The PC is as before.")
    print("(Wi-Fi itself is still switched on; to switch it off: sudo nmcli radio wifi off)")
    return 0


def cmd_autostart(a):
    need_linux("autostart")
    unit = Path(f"/etc/systemd/system/{SERVICE}.service")
    if a.state == "off":
        sh(["systemctl", "disable", "--now", SERVICE], quiet=True, sudo=True)
        sh(["rm", "-f", str(unit)], sudo=True)
        sh(["systemctl", "daemon-reload"], sudo=True)
        print("autostart off: the receiver is stopped and will not start at boot.")
        return 0
    if running_pid(a):
        cmd_stop(a)                                         # the service takes over
    log_file(a).parent.mkdir(parents=True, exist_ok=True)
    text = f"""[Unit]
Description=CSI receiver ({a.room})
After=network-online.target
Wants=network-online.target

[Service]
User={getpass.getuser()}
WorkingDirectory={ROOT}
ExecStart={sys.executable} -u {Path(__file__).resolve()} {' '.join(run_args(a))}
StandardOutput=append:{log_file(a).resolve()}
StandardError=append:{log_file(a).resolve()}
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
"""
    subprocess.run((["sudo"] if os.geteuid() else []) + ["tee", str(unit)], input=text, text=True,
                   stdout=subprocess.DEVNULL, check=True)
    sh(["systemctl", "daemon-reload"], check=True, sudo=True)
    sh(["systemctl", "enable", "--now", SERVICE], check=True, sudo=True)
    print("autostart on: running now, and starts by itself after every reboot.")
    return 0


def cmd_send_test(a):
    """Send one small fake block (marked as test) to a receiver and wait for its OK."""
    rec = np.zeros(100, REC_IN)
    head = {"magic": "CSIBLK", "v": 1, "test": 1, "node": 0, "block": 0, "boot": 0, "rate": 50,
            "rec": REC_IN.itemsize, "count": len(rec), "t0_us": 0, "t1_us": 0, "now_us": 0, "stats_len": 0}
    print(f"connecting to {a.host}:{a.port} ...")
    try:
        with socket.create_connection((a.host, a.port), timeout=10) as s:
            s.sendall(json.dumps(head).encode() + b"\n" + rec.tobytes())
            s.settimeout(10)
            ack = s.recv(32)
    except OSError as e:
        print(f"FAILED: {e}\n  -> receiver not running, wrong IP, firewall on that PC, or the networks are not connected")
        return 1
    print("OK: the receiver got the test block. The sink can upload to this address." if ack.startswith(b"OK")
          else f"FAILED: unexpected answer {ack!r}")
    return 0 if ack.startswith(b"OK") else 1


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--room", default=ROOM, help=f"room name, the data folder's name (default {ROOM})")
    ap.add_argument("--out", default=str(ROOT / "data"), help="where to save (default: data/ next to this script)")
    ap.add_argument("--port", type=int, default=PORT, help=f"TCP port the sink uploads to (default {PORT})")
    ap.add_argument("--hours", default=RECORD_HOURS,
                    help=f'save only in this daily window, e.g. "00:00-08:00" or "22:00-06:00"; '
                         f'"always" = all day (default "{RECORD_HOURS or "always"}")')
    sub = ap.add_subparsers(dest="cmd", metavar="command")
    r = sub.add_parser("run", help="receive in this terminal (Ctrl+C stops)")
    r.add_argument("--forever", action="store_true", help="start again after an error")
    r.add_argument("--announce-port", type=int, default=5006, help="UDP 'I am here' broadcast for the sink (0 = off)")
    r.add_argument("--reserve-gb", type=float, default=2.0, help="thin old days below this free space (GB)")
    r.add_argument("--keep-every", type=int, default=6, help="when thinning an old day, keep every N-th hour")
    r.add_argument("--summary-s", type=float, default=10.0)
    r.add_argument("--quiet-s", type=float, default=600, help="warn when no block came for this long")
    r.add_argument("--duration", type=float, default=0, help="stop after N s (0 = run for ever)")
    r.add_argument("--max-blocks", type=int, default=0, help="stop after N blocks (tests)")
    sub.add_parser("start", help="run in the background (keeps running after logout)")
    sub.add_parser("stop", help="stop the background receiver")
    sub.add_parser("status", help="is it running, last block, links, disk")
    sub.add_parser("log", help="show the log and follow it")
    for name, text in (("network-setup", f"join {WIFI_SSID} with the Wi-Fi adapter (firewall: only the receiver's port)"),
                       ("network-undo", "leave the Wi-Fi network and remove the firewall rules")):
        n = sub.add_parser(name, help=text)
        n.add_argument("--ssid", default=WIFI_SSID)
        n.add_argument("--iface", help="Wi-Fi adapter (default: the first one nmcli finds)")
        n.add_argument("--sink-mac", default=SINK_MAC, help=f"the only device let in (default {SINK_MAC})")
        n.add_argument("--allow-any", action="store_true",
                       help="let any device on the Wi-Fi reach the port (only for send-test from a laptop)")
    au = sub.add_parser("autostart", help="on: run as a service that starts at boot; off: remove it")
    au.add_argument("state", choices=["on", "off"])
    t = sub.add_parser("send-test", help="check the network: send a test block to a receiver")
    t.add_argument("host", help="IP of the PC running the receiver")
    a = ap.parse_args(argv)
    a.expect_links = EXPECT_LINKS
    if a.cmd is None:                                         # no command = run here
        a = ap.parse_args(["--room", a.room, "--out", a.out, "--port", str(a.port), "--hours", a.hours, "run"])
        a.expect_links = EXPECT_LINKS
    return {"run": cmd_run, "start": cmd_start, "stop": cmd_stop, "status": cmd_status, "log": cmd_log,
            "network-setup": cmd_network_setup, "network-undo": cmd_network_undo, "autostart": cmd_autostart,
            "send-test": cmd_send_test}[a.cmd](a)


if __name__ == "__main__":
    sys.exit(main() or 0)
