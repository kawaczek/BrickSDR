# -*- coding: utf-8 -*-
"""BrickSDR — RDS state (station name PS, RadioText, PI, PTY).

The RDS decoder itself lives in the C helper (native/bricksdr_iq.c):
from the MPX after the FM discriminator it extracts the 57 kHz
subcarrier and sends "BRD1" records over the spectrum pipe with text
PS=..;PI=..;PTY=..;RT=..;SYNC=...
This module only parses the records and holds state for display.
Pure Python without pygame — testable locally.
"""
import re
import time

_KEY_RE = re.compile(r"(?:^|;)(PS|PI|PTY|RT|SYNC|GRP|ERR)=")
PTY_NAMES = [
    "none", "news", "current affairs", "information", "sport",
    "education", "drama", "culture", "science", "varied", "pop",
    "rock", "easy listening", "light classical", "serious classical",
    "other music", "weather", "finance", "children's programs",
    "social affairs", "religion", "phone-in", "travel", "leisure",
    "jazz", "country", "national music", "oldies", "folk",
    "documentary", "alarm test", "alarm",
]


class RdsState:
    def __init__(self):
        self.clear()

    def clear(self, freq=0):
        """New station = old PS/RT disappears right away, not after sync."""
        self.ps = ""
        self.rt = ""
        self.pi = ""
        self.pty = -1
        self.sync = False
        self.groups = 0
        self.errors = 0
        self.freq = freq
        self.updated_at = 0.0
        self.ps_at = 0.0

    @property
    def pty_name(self):
        if 0 <= self.pty < len(PTY_NAMES):
            return PTY_NAMES[self.pty]
        return ""

    def feed(self, payload):
        """BRD1 record (bytes/str) -> state update. True when
        PS/RT changed (UI may refresh)."""
        if isinstance(payload, bytes):
            payload = payload.decode("ascii", "replace")
        fields = {}
        matches = list(_KEY_RE.finditer(payload))
        for i, m in enumerate(matches):
            start = m.end()
            end = matches[i + 1].start() if i + 1 < len(matches) \
                else len(payload)
            fields[m.group(1)] = payload[start:end]
        if not fields:
            return False
        changed = False
        ps = fields.get("PS", "").strip()
        if ps and ps != self.ps:
            self.ps = ps
            self.ps_at = time.time()
            changed = True
        rt = fields.get("RT", "")
        rt = rt.split("\r")[0].strip()
        if rt and rt != self.rt:
            self.rt = rt
            changed = True
        if fields.get("PI") and fields["PI"] != "0000":
            self.pi = fields["PI"]
        try:
            self.pty = int(fields.get("PTY", self.pty))
            self.sync = fields.get("SYNC", "0") == "1"
            self.groups = int(fields.get("GRP", self.groups))
            self.errors = int(fields.get("ERR", self.errors))
        except ValueError:
            pass
        self.updated_at = time.time()
        return changed

    def status_text(self, bandwidth_hz):
        """Short label below the frequency in WFM mode."""
        if bandwidth_hz and bandwidth_hz < 160_000:
            return "RDS: widen bandwidth ≥160 kHz"
        if self.ps:
            txt = "RDS: %s" % self.ps
            if self.pi:
                txt += "  PI %s" % self.pi
            if self.pty_name and self.pty > 0:
                txt += "  (%s)" % self.pty_name
            return txt
        if self.sync:
            return "RDS: syncing…"
        return "RDS: searching…"
