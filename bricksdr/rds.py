# -*- coding: utf-8 -*-
"""BrickSDR — stan RDS (nazwa stacji PS, RadioText, PI, PTY).

Sam dekoder RDS siedzi w helperze C (native/bricksdr_iq.c): z MPX
po dyskryminatorze FM wyciąga podnośną 57 kHz i przysyła pipe'em
widma rekordy "BRD1" z tekstem PS=..;PI=..;PTY=..;RT=..;SYNC=...
Ten moduł tylko parsuje rekordy i trzyma stan do wyświetlenia.
Czysty Python bez pygame — testowalny lokalnie.
"""
import re
import time

_KEY_RE = re.compile(r"(?:^|;)(PS|PI|PTY|RT|SYNC|GRP|ERR)=")
PTY_NAMES = [
    "brak", "wiadomości", "aktualności", "informacje", "sport",
    "edukacja", "dramat", "kultura", "nauka", "różne", "pop",
    "rock", "easy listening", "klasyka lekka", "klasyka poważna",
    "inne muzyczne", "pogoda", "finanse", "dzieci", "społeczne",
    "religia", "telefoniczne", "podróże", "wypoczynek", "jazz",
    "country", "muzyka narodowa", "oldies", "folk", "dokument",
    "test alarmu", "alarm",
]


class RdsState:
    def __init__(self):
        self.clear()

    def clear(self, freq=0):
        """Nowa stacja = stary PS/RT znika od razu, nie po synchronizacji."""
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
        """Rekord BRD1 (bytes/str) -> aktualizacja stanu. True, gdy
        PS/RT się zmieniły (UI może odświeżyć)."""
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
        """Krótki napis pod częstotliwością w trybie WFM."""
        if bandwidth_hz and bandwidth_hz < 160_000:
            return "RDS: poszerz pasmo ≥160 kHz"
        if self.ps:
            txt = "RDS: %s" % self.ps
            if self.pi:
                txt += "  PI %s" % self.pi
            if self.pty_name and self.pty > 0:
                txt += "  (%s)" % self.pty_name
            return txt
        if self.sync:
            return "RDS: synchronizacja…"
        return "RDS: szukam…"
