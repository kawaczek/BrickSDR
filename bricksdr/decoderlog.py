# -*- coding: utf-8 -*-
"""BrickSDR — generic daily JSONL log for the extra decoders
(LoRaWAN, APRS, POCSAG, AIS, ACARS, radiosondes, NOAA, DMR...).

One JSON object per frame in logs/<name>-YYYY-MM-DD.jsonl in the
app folder, append-only, flushed and fsynced per frame, rotated
by day — exiting with SELECT+START (or a flat battery) loses
nothing already decoded.  Logs are the operator's own reception
data: logs/ is gitignored, never in the public repo.
"""
import json
import os
import threading
from datetime import datetime

from .config import APP_DIR

LOG_DIR = os.environ.get("BRICKSDR_LOG_DIR",
                         os.path.join(APP_DIR, "logs"))


class DecoderLogger:
    """Append-only daily JSONL log; never raises into the
    decoder thread — errors land in .error for the UI."""

    def __init__(self, name, log_dir=None):
        self.name = name
        self.dir = log_dir or LOG_DIR
        self.path = ""
        self.count = 0          # frames in today's file
        self.session = 0        # frames logged this session
        self.error = ""
        self._fh = None
        self._day = ""
        self._lock = threading.Lock()

    def _open(self, day):
        os.makedirs(self.dir, exist_ok=True)
        self.path = os.path.join(
            self.dir, "%s-%s.jsonl" % (self.name, day))
        self.count = 0
        if os.path.isfile(self.path):
            with open(self.path, encoding="utf-8",
                      errors="replace") as f:
                self.count = sum(1 for ln in f if ln.strip())
        self._fh = open(self.path, "a", encoding="utf-8")
        self._day = day

    def start(self):
        with self._lock:
            try:
                if self._fh is None:
                    self._open(datetime.now().strftime("%Y-%m-%d"))
                self.error = ""
            except OSError as e:
                self.error = str(e)
                self._fh = None
            return self._fh is not None

    def log(self, record):
        """Append one frame record (dict); flush + fsync."""
        with self._lock:
            try:
                day = datetime.now().strftime("%Y-%m-%d")
                if self._fh is None or day != self._day:
                    self._close_locked()
                    self._open(day)
                rec = dict(record)
                now = datetime.now()
                rec.setdefault("ts", now.isoformat(timespec="seconds"))
                rec.setdefault("epoch", round(now.timestamp(), 3))
                self._fh.write(json.dumps(rec, ensure_ascii=False,
                                          default=str) + "\n")
                self._fh.flush()
                os.fsync(self._fh.fileno())
                self.count += 1
                self.session += 1
                self.error = ""
                return True
            except (OSError, ValueError, TypeError) as e:
                self.error = str(e)
                return False

    def _close_locked(self):
        if self._fh is not None:
            try:
                self._fh.flush()
                os.fsync(self._fh.fileno())
                self._fh.close()
            except OSError:
                pass
            self._fh = None

    def close(self):
        with self._lock:
            self._close_locked()

    def status(self):
        if self.error:
            return "LOG error: %s" % self.error
        if self.path:
            return "LOG %s · %d frames" % (
                os.path.basename(self.path), self.count)
        return "LOG off"
