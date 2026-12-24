# CSI receiver (lab PC)

Saves the Wi-Fi CSI data from the ESP32 mesh in room ecl_conf_room.

The ESP32-S3 sink measures for 60 s, then pauses and sends that block over the NU_Devices Wi-Fi to this PC. Then it measures again. This program only **receives and saves** the blocks. All analysis is done later on our own laptops.

Everything is in one file, `csi_receiver.py`. It needs Python 3 and numpy.

## Setup (once)

```bash
cd ECL-QSLab && git pull          # this folder is csi_receiver/ in the ECL-QSLab repo
cd csi_receiver
sudo apt install python3-numpy
python3 csi_receiver.py network-setup
```

`network-setup` does four things:
1. Sets the firewall on the Wi-Fi adapter so that only the receiver's port (5005) can come in, and **only from the S3** (by its fixed MAC address, `1a:00:00:00:00:07`). Nothing changes for the wired network.
2. Checks that NU_Devices is visible and shows its signal strength.
3. Connects the Wi-Fi adapter to NU_Devices. It asks for the password, which is not stored in this repo. Internet and all other traffic stay on the cable.
4. Prints this PC's address on NU_Devices.

The S3 must be flashed with that address (`CONFIG_CSI_UPLOAD_HOST`). If the address ever changes, the S3 has to be flashed again.

To undo it all: `python3 csi_receiver.py network-undo`.

## Recording hours

It saves data **only from 00:00 to 08:00 every night**. During the day the S3 keeps sending its blocks, and the receiver answers them so the S3 doesn't retry, but nothing is saved.
- A block that crosses 00:00 or 08:00 is cut at that time.
- Each night goes into the folder of its date, e.g. the night of 24→25 December into `csi/2026-12/2026-12-25/`.

To change the hours, either:
- edit `RECORD_HOURS` at the top of `csi_receiver.py`, then `stop` and `start`;
- or set them per start:
  ```bash
  python3 csi_receiver.py --hours 22:00-06:00 start     # nights from 22:00
  python3 csi_receiver.py --hours always start          # all day
  ```
`status` shows the schedule, whether it's saving right now, and when the S3 was last heard. During the day it is normal that no new blocks are saved.

## Use

```bash
python3 csi_receiver.py start      # receive in the background (keeps running after logout)
python3 csi_receiver.py status     # running? last block, links, blocks today, disk space
python3 csi_receiver.py log        # watch the log (Ctrl+C to quit watching; the receiver keeps running)
python3 csi_receiver.py stop       # stop
```

- `start` restarts the receiver by itself after an error, but not after a reboot. For that, use `autostart on` instead (needs sudo): it runs as a service that starts at boot. Undo it with `autostart off`.
- `run` receives in the open terminal instead of in the background.

Example of `status` output when everything works:
```
receiver:   running in the background (pid 682)
last block: 2026-12-22 14:03:49 (0 min ago): 29692 records, 12 links, slowest tx6-rx4 30.5 Hz
today:      48 blocks, 1,402,113 records, 0 missing
newest day: csi/2026-12/2026-12-22 (130 MB); 1 day folders in all
```
`status` also prints a warning if no block has come in for more than 5 minutes, or if links are missing.

## Where the data is

```
data/ecl_conf_room/
├── csi/
│   └── 2026-12/                  one folder per month
│       ├── 2026-12-22/           one folder per day
│       │   ├── rx_sink.bin.gz    all CSI of that day (compressed binary)
│       │   ├── blocks.csv        one row per block: start, end, records, links
│       │   └── session.json      what is in the folder
│       └── 2026-12-22_part2/     the same day after an interruption (restart)
├── summary/
│   └── 2026-12-22.csv.gz         every 10 s per link: RSSI, motion, mean amplitude
└── logs/
    ├── health.csv                one row per block: links, slowest link, missing blocks, disk
    ├── events.log                start, stop, warnings
    └── receiver.log              everything the receiver prints
```

**Analysis:** copy `data/ecl_conf_room` to a laptop, then load a day in pieces with the project's analysis code:
```python
load_session(".../csi/2026-12/2026-12-22", start="14:00", end="16:00")
```

**Disk use:**
- About 4–5 GB per day. Check free space with `python3 csi_receiver.py status`.
- When the disk gets nearly full, old days are cut down to every 6th hour, and then the oldest days are deleted. The summaries are always kept.

## Checking the network path

By default only the S3 can connect, so a laptop test is blocked. To test from a laptop on NU_Devices:

1. **On this PC**, let any device in for the test:
   ```bash
   python3 csi_receiver.py network-setup --allow-any
   ```
2. **On the laptop** (with `csi_receiver.py` on it):
   ```
   python csi_receiver.py send-test <the IP that network-setup printed>
   ```
   - **`OK`:** the path works. Test blocks are not saved.
   - **`FAILED`:** either the receiver isn't running here, or the address is wrong.
3. **On this PC**, go back to S3-only:
   ```bash
   python3 csi_receiver.py network-setup
   ```

## Settings

At the top of `csi_receiver.py`:

| Setting | Default | What |
|---|---|---|
| `ROOM` | `ecl_conf_room` | name of the data folder |
| `PORT` | `5005` | TCP port the S3 uploads to |
| `WIFI_SSID` | `NU_Devices` | the S3's Wi-Fi network |
| `EXPECT_LINKS` | `12` | links expected from 4 boards |
| `SINK_MAC` | `1a:00:00:00:00:07` | the only device let in over the Wi-Fi |
| `RECORD_HOURS` | `00:00-08:00` | daily saving window (`""` = all day) |

To change them for one run only, use `--room` or `--port`, e.g. `python3 csi_receiver.py --room room_316 start`.

## Updating

```bash
python3 csi_receiver.py stop && git pull && python3 csi_receiver.py start
```
