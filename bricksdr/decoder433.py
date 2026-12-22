# -*- coding: utf-8 -*-
"""BrickSDR — 433 MHz decoder (rtl_433) as one of the features.

JSON frames from rtl_433 are collected as (time, model, data); the
technical rtl_433 startup log is skipped — only clean frames on screen.
"""
import json
import os
import subprocess
import threading
import time

from .config import BIN_DIR, tool_env
from .procs import kill_tree, spawn


class Decoder433:
    def __init__(self):
        self.proc = None
        self.thread = None
        self.frames = []         # [(time, model, data)]
        self.count = 0
        self.started_at = 0.0
        self.error = ""

    def start(self):
        self.stop()
        cmd = [os.path.join(BIN_DIR, "rtl_433"), "-f", "433.92M",
               "-F", "json", "-M", "time:iso"]
        try:
            self.proc = spawn(
                cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                env=tool_env())
        except OSError as e:
            self.error = str(e)
            return False
        self.error = ""
        self.frames = []
        self.count = 0
        self.started_at = time.time()
        self.thread = threading.Thread(target=self._reader, daemon=True)
        self.thread.start()
        return True

    def stop(self):
        proc, self.proc = self.proc, None
        kill_tree(proc)
        if self.thread is not None and self.thread.is_alive():
            self.thread.join(timeout=1)
        self.thread = None

    @property
    def elapsed(self):
        return int(time.time() - self.started_at) if self.started_at else 0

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
                when = str(d.pop("time", ""))[-8:]
                model = d.pop("model", "?")
                for k in ("protocol", "mic", "mod", "freq", "rssi", "snr",
                          "noise"):
                    d.pop(k, None)
                data = "  ".join("%s=%s" % (k, v) for k, v in d.items())
                self.frames.append((when, model, data))
                del self.frames[:-100]
                self.count += 1
        except Exception:
            pass
