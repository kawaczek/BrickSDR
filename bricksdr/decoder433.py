# -*- coding: utf-8 -*-
"""BrickSDR — 433 MHz devices decoder (rtl_433) + TPMS engine.

rtl_433 (already in bin/) does the RF work: EV1527/SC226x remotes,
Nexus and Fine Offset weather sensors, doorbells, switches and
TPMS tire sensors are all in its default protocol set.  This
module runs it with JSON output + level metadata, classifies each
frame in plain words (weather / remote / doorbell / TPMS / ...),
keeps a device list (last values per device) and appends every
accepted frame to the daily JSONL log.

False-frame guards, same lesson as the DMR decoder: frames below
an SNR floor are dropped, and codeless protocols without a CRC
(EV1527 remotes) must repeat the identical code a few times in a
row before they are shown or logged — a real remote repeats its
frame for as long as the button is held, noise does not.
"""
import json
import os
import subprocess
import threading
import time
from datetime import datetime

from .config import BIN_DIR, tool_env
from .decoderlog import DecoderLogger
from .procs import TailReader, kill_tree, spawn

FREQ_433 = 433_920_000
SNR_FLOOR_DB = 5.0          # below this a "frame" is treated as noise
REPEAT_NEEDED = 3           # identical codeless frames to accept
REPEAT_WINDOW_S = 3.0

# model-name fragments -> plain category (checked in order)
_CATEGORIES = (
    ("tpms", "TPMS tire sensor"),
    ("doorbell", "doorbell"),
    ("ev1527", "remote (EV1527)"),
    ("sc226", "remote (EV1527)"),
    ("remote", "remote"),
    ("weather", "weather station"),
    ("nexus", "weather sensor"),
    ("fine offset", "weather sensor"),
    ("temperature", "weather sensor"),
    ("soil", "soil sensor"),
    ("switch", "wireless switch"),
    ("proove", "wireless switch"),
    ("nexa", "wireless switch"),
    ("plug", "smart plug"),
    ("smoke", "smoke alarm"),
    ("leak", "water leak sensor"),
    ("pir", "motion sensor"),
    ("motion", "motion sensor"),
    ("contact", "door/window contact"),
)

# fields worth showing first, in this order, with friendly units
_VALUE_FIELDS = (
    ("temperature_C", "%.1f C"),
    ("temperature_F", "%.1f F"),
    ("humidity", "hum %s%%"),
    ("pressure_kPa", "%.0f kPa"),
    ("pressure_PSI", "%.1f psi"),
    ("pressure_bar", "%.2f bar"),
    ("rain_mm", "rain %.1f mm"),
    ("wind_avg_km_h", "wind %.1f km/h"),
    ("wind_dir_deg", "dir %s deg"),
    ("moisture", "moisture %s%%"),
    ("battery_ok", "battery %s"),
    ("state", "state %s"),
    ("command", "cmd %s"),
    ("code", "code %s"),
    ("data", "data %s"),
    ("channel", "ch %s"),
    ("id", "id %s"),
)


def classify(model, data):
    """Plain category for one rtl_433 frame."""
    low = (model or "").lower()
    if any(k.startswith("pressure") for k in data):
        return "TPMS tire sensor"
    for frag, label in _CATEGORIES:
        if frag in low:
            return label
    if "temperature_C" in data or "humidity" in data:
        return "weather sensor"
    return "433 MHz device"


def needs_repeat(model, data):
    """Codeless protocols have no CRC: demand repeats (see header).
    rtl_433 marks integrity-checked frames with a mic field."""
    if data.get("mic"):
        return False
    low = (model or "").lower()
    return "ev1527" in low or "sc226" in low or "generic remote" in low


def frame_detail(data):
    parts = []
    for key, fmt in _VALUE_FIELDS:
        if key in data and data[key] not in (None, ""):
            try:
                parts.append(fmt % data[key])
            except (TypeError, ValueError):
                parts.append("%s %s" % (key, data[key]))
    if not parts:
        skip = {"model", "time", "protocol", "mic", "mod", "freq",
                "rssi", "snr", "noise", "title", "detail", "when",
                "category", "crc_ok", "freq_hz", "snr_db"}
        parts = ["%s=%s" % (k, v) for k, v in data.items()
                 if k not in skip]
    return "  ".join(parts)


def device_key(model, data):
    return (model, str(data.get("id", "")), str(data.get("channel", "")))


class Rtl433Engine:
    """One rtl_433 process -> accepted frame dicts + device list.

    accept(model, data) filters frames (TPMS screen keeps only
    tire sensors); protocols optionally restricts rtl_433 to an
    explicit protocol-number list (-R), which also enables the
    few TPMS protocols that are off by default.
    """

    def __init__(self, log_name, accept=None, protocols=None):
        self.log_name = log_name
        self.accept = accept
        self.protocols = protocols
        self.proc = None
        self.thread = None
        self.tail = None
        self.frames = []         # newest last, dicts for the UI
        self.devices = {}        # device_key -> device dict
        self.count = 0           # accepted frames this session
        self.dropped = 0         # noise / unconfirmed frames
        self.started_at = 0.0
        self.error = ""
        self.logger = DecoderLogger(log_name)
        self._pending = {}       # repeat-confirmation candidates

    @property
    def elapsed(self):
        return int(time.time() - self.started_at) if self.started_at else 0

    def device_list(self):
        return sorted(self.devices.values(),
                      key=lambda d: -d["last_epoch"])

    def start(self, gain_db=40.2):
        self.stop()
        cmd = [os.path.join(BIN_DIR, "rtl_433"), "-f", "433.92M",
               "-g", str(gain_db), "-F", "json", "-M", "time:iso",
               "-M", "level", "-Y", "minsnr=%g" % SNR_FLOOR_DB]
        for proto in self.protocols or ():
            cmd += ["-R", str(proto)]
        try:
            self.proc = spawn(
                cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                env=tool_env())
        except OSError as e:
            self.error = str(e)
            return False
        self.tail = TailReader(self.proc.stderr)
        self.error = ""
        self.frames = []
        self.devices = {}
        self.count = 0
        self.dropped = 0
        self._pending = {}
        self.started_at = time.time()
        self.logger.start()
        self.thread = threading.Thread(target=self._reader, daemon=True)
        self.thread.start()
        return True

    def poll_error(self):
        if self.error:
            return self.error
        if self.proc is not None and self.proc.poll() is not None:
            detail = self.tail.text() if self.tail else ""
            self.error = ("rtl_433 exited (code %s) — dongle in use "
                          "or unplugged.%s"
                          % (self.proc.returncode,
                             (" " + detail) if detail else ""))
        return self.error

    def stop(self):
        proc, self.proc = self.proc, None
        kill_tree(proc)
        if self.thread is not None and self.thread.is_alive():
            self.thread.join(timeout=1)
        self.thread = None
        self.logger.close()

    def feed(self, raw, now=None):
        """One rtl_433 JSON dict -> accepted frame dict or None.
        Pure enough to unit-test with synthetic frames."""
        now = time.time() if now is None else now
        d = dict(raw)
        model = str(d.get("model", "?"))
        snr = d.get("snr")
        if snr is not None:
            try:
                if float(snr) < SNR_FLOOR_DB:
                    self.dropped += 1
                    return None
            except (TypeError, ValueError):
                pass
        if self.accept is not None and not self.accept(model, d):
            return None
        if needs_repeat(model, d):
            key = (model, str(d.get("code", d.get("data", ""))),
                   str(d.get("id", "")))
            seen_at, hits = self._pending.get(key, (now, 0))
            if now - seen_at > REPEAT_WINDOW_S:
                seen_at, hits = now, 0
            hits += 1
            self._pending[key] = (seen_at, hits)
            if hits < REPEAT_NEEDED:
                self.dropped += 1
                return None
            # confirmed: keep counting so a held button keeps
            # producing frames, but do not re-arm the gate
        when = str(d.get("time", ""))[-8:] or \
            datetime.fromtimestamp(now).strftime("%H:%M:%S")
        category = classify(model, d)
        detail = frame_detail(d)
        frame = dict(d)
        frame.update({
            "when": when, "title": "%s — %s" % (model, category),
            "detail": detail, "category": category,
            "freq_hz": FREQ_433, "crc_ok": True,
            "snr_db": float(snr) if snr is not None else None,
        })
        self.frames.append(frame)
        del self.frames[:-100]
        self.count += 1
        key = device_key(model, d)
        dev = self.devices.get(key)
        if dev is None:
            dev = {"model": model, "category": category,
                   "id": d.get("id", ""), "channel": d.get("channel", ""),
                   "first_epoch": now, "count": 0}
            self.devices[key] = dev
        dev.update({"detail": detail, "when": when,
                    "last_epoch": now, "snr_db": frame["snr_db"]})
        dev["count"] += 1
        self.logger.log(frame)
        return frame

    def _reader(self):
        proc = self.proc
        try:
            for raw in proc.stdout:
                line = raw.decode("utf-8", "replace").strip()
                if not line.startswith("{"):
                    continue            # skip the technical rtl_433 log
                try:
                    d = json.loads(line)
                except ValueError:
                    continue
                self.feed(d)
        except Exception:
            pass


class Decoder433(Rtl433Engine):
    """All 433 MHz devices: remotes, weather, doorbells, TPMS..."""

    def __init__(self):
        super().__init__("433")
