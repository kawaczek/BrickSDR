# -*- coding: utf-8 -*-
"""BrickSDR — raw IQ recording to a .cu8 file.

Tools -> Record IQ stops the waterfall stream and runs rtl_sdr
straight into recordings/iq-<stamp>-<freq>MHz-<rate>ksps.cu8
(uint8 interleaved I/Q — the format SDR#, GQRX, Inspectrum and
rtl_433 -r all read, so the capture opens on the laptop as-is).
A .json sidecar next to it carries frequency, sample rate and
gain.  Zero CPU in the app: rtl_sdr writes the file itself.

Safety limits, checked before and during the recording: at most
MAX_SECONDS / MAX_BYTES per file and MIN_FREE_BYTES must stay
free on the card, so a forgotten recording cannot fill /userdata.
"""
import json
import os
import shutil
import subprocess
import time
from datetime import datetime

from .config import BIN_DIR, RECORDINGS_DIR, dongle_usb_speed, tool_env
from .procs import TailReader, kill_tree, spawn

MAX_SECONDS = 180
MAX_BYTES = 384 * 1024 * 1024       # ~3 min at 1.024 MS/s
MIN_FREE_BYTES = 512 * 1024 * 1024


def fmt_bytes(n):
    if n >= 1024 ** 3:
        return "%.2f GB" % (n / float(1024 ** 3))
    if n >= 1024 ** 2:
        return "%.1f MB" % (n / float(1024 ** 2))
    return "%.0f kB" % (n / 1024.0)


class IqRecorder:
    def __init__(self, directory=None):
        self.directory = directory or RECORDINGS_DIR
        self.proc = None
        self.tail = None
        self.path = ""
        self.freq_hz = 0
        self.sample_rate = 0
        self.gain_db = 0.0
        self.started_at = 0.0
        self.error = ""
        self.stop_reason = ""

    @property
    def active(self):
        return self.proc is not None and self.proc.poll() is None

    @property
    def elapsed(self):
        return time.time() - self.started_at if self.started_at else 0.0

    @property
    def bytes_written(self):
        try:
            return os.path.getsize(self.path) if self.path else 0
        except OSError:
            return 0

    def free_bytes(self):
        path = self.directory
        while not os.path.isdir(path):
            parent = os.path.dirname(path)
            if parent == path:
                break
            path = parent
        try:
            return shutil.disk_usage(path).free
        except OSError:
            return 0

    def start(self, freq_hz, gain_db, sample_rate=None):
        """Returns (ok, message)."""
        self.stop()
        if sample_rate is None:
            speed = dongle_usb_speed()
            sample_rate = 512_000 if (speed and speed < 480) \
                else 1_024_000
        try:
            os.makedirs(self.directory, exist_ok=True)
        except OSError as e:
            self.error = str(e)
            return False, self.error
        free = self.free_bytes()
        if free < MIN_FREE_BYTES + 16 * 1024 * 1024:
            self.error = ("Not enough free space on the card: %s "
                          "free, IQ recording needs %s headroom"
                          % (fmt_bytes(free),
                             fmt_bytes(MIN_FREE_BYTES)))
            return False, self.error
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        name = "iq-%s-%.3fMHz-%dksps.cu8" % (
            stamp, freq_hz / 1e6, sample_rate // 1000)
        self.path = os.path.join(self.directory, name)
        self.freq_hz = freq_hz
        self.sample_rate = sample_rate
        self.gain_db = gain_db
        self.stop_reason = ""
        cmd = [os.path.join(BIN_DIR, "rtl_sdr"), "-f", str(freq_hz),
               "-s", str(sample_rate), "-g", str(gain_db), self.path]
        try:
            self.proc = spawn(cmd, stdout=subprocess.DEVNULL,
                              stderr=subprocess.PIPE, env=tool_env())
        except OSError as e:
            self.error = str(e)
            return False, self.error
        self.tail = TailReader(self.proc.stderr)
        self.error = ""
        self.started_at = time.time()
        sidecar = {
            "format": "cu8 (uint8 interleaved I/Q)",
            "freq_hz": freq_hz, "sample_rate": sample_rate,
            "gain_db": gain_db,
            "started": datetime.now().isoformat(timespec="seconds"),
            "file": name,
        }
        try:
            with open(self.path + ".json", "w",
                      encoding="utf-8") as f:
                json.dump(sidecar, f, indent=1)
        except OSError:
            pass
        return True, name

    def poll(self):
        """Enforce limits; returns a stop message or None."""
        if self.proc is None:
            return None
        if self.proc.poll() is not None:
            detail = self.tail.text() if self.tail else ""
            self.error = ("rtl_sdr exited (code %s).%s"
                          % (self.proc.returncode,
                             (" " + detail) if detail else ""))
            self.proc = None
            return self.error
        if self.elapsed >= MAX_SECONDS:
            return self.stop("time limit %d s" % MAX_SECONDS)
        if self.bytes_written >= MAX_BYTES:
            return self.stop("size limit %s" % fmt_bytes(MAX_BYTES))
        if self.free_bytes() < MIN_FREE_BYTES:
            return self.stop("card nearly full (%s free)"
                             % fmt_bytes(self.free_bytes()))
        return None

    def stop(self, reason=""):
        """Stop and return a summary message ('' when idle)."""
        proc, self.proc = self.proc, None
        if proc is None:
            return ""
        kill_tree(proc)
        self.stop_reason = reason
        msg = "IQ saved: %s (%s, %.0f s%s)" % (
            os.path.basename(self.path),
            fmt_bytes(self.bytes_written), self.elapsed,
            ", " + reason if reason else "")
        self.started_at = 0.0
        return msg

    def status_lines(self):
        return [
            "Recording IQ: %.3f MHz at %d kS/s, gain %.1f dB"
            % (self.freq_hz / 1e6, self.sample_rate // 1000,
               self.gain_db),
            "%s   %.0f s / %d s   %s / %s"
            % (os.path.basename(self.path), self.elapsed,
               MAX_SECONDS, fmt_bytes(self.bytes_written),
               fmt_bytes(MAX_BYTES)),
            "Free on card: %s (keeps %s headroom)"
            % (fmt_bytes(self.free_bytes()),
               fmt_bytes(MIN_FREE_BYTES)),
            "Waterfall is paused while IQ records - the dongle "
            "writes raw samples straight to the file (.cu8, "
            "opens in SDR#/GQRX/Inspectrum).",
        ]
