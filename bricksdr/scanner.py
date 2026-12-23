# -*- coding: utf-8 -*-
"""BrickSDR — activity scanner (favorites + voice channels).

Hops through a channel list like a real scanner: an empty
frequency is skipped quickly, a frequency with a signal (spectrum
SNR above the threshold at band center) is held for as long as
someone is actually transmitting, and scanning resumes after a
short silence — with a hard cap so a broadcast FM station cannot
block the scan forever.  Every stop is counted per channel
(hits + last heard) for the scanner screen.

Pure logic without pygame; app.py supplies time and SNR, so the
hop/hold/resume rules are unit-testable with synthetic SNR.
"""
import time

DWELL_EMPTY = 1.5       # s without signal -> next channel
SILENCE_RESUME = 2.5    # s of silence after activity -> resume
MAX_HOLD = 45.0         # s cap on one stop (FM stations!)
SNR_THRESHOLD = 10.0    # dB above the noise median at band center

# Voice channels worth scanning around Gorzow: railway, PMR446,
# ham calling, aviation.  (title, freq, mode, bandwidth)
_VOICE = [
    ("Railway 150.575", 150_575_000, "NFM", 12_500),
    ("2 m calling 145.500", 145_500_000, "NFM", 12_500),
    ("70 cm calling 433.500", 433_500_000, "NFM", 12_500),
    ("Aviation emergency 121.500", 121_500_000, "AM", 10_000),
    ("Aviation 124.000", 124_000_000, "AM", 10_000),
] + [("PMR446 ch %d" % (i + 1), 446_006_250 + i * 12_500,
      "NFM", 12_500) for i in range(8)]


def voice_channels():
    """Scanner items for the voice-band set (menu-item shape)."""
    return [{"title": title, "freq": freq, "mode": mode,
             "bandwidth": bw, "gain_idx": None, "kind": "favorite"}
            for title, freq, mode, bw in _VOICE]


class ActivityScanner:
    def __init__(self):
        self.active = False
        self.items = []
        self.index = 0
        self.hop_at = 0.0
        self.signal_seen = False
        self.last_signal_at = 0.0
        self.last_snr = None
        self.hits = {}           # index -> stops with activity
        self.last_heard = {}     # index -> epoch
        self.set_name = ""

    def start(self, items, now, start_index=0, set_name=""):
        """items: channel entries (dict with freq/mode/...).
        Returns the current entry, or None if the list is empty."""
        self.items = list(items)
        self.set_name = set_name
        if not self.items:
            self.active = False
            return None
        self.active = True
        self.index = start_index % len(self.items)
        self.hop_at = now
        self.signal_seen = False
        self.last_signal_at = 0.0
        self.last_snr = None
        self.hits = {}
        self.last_heard = {}
        return self.current()

    def stop(self):
        self.active = False

    def current(self):
        if not self.items:
            return None
        return self.items[self.index % len(self.items)]

    def _hop(self, index, now):
        self.index = index % len(self.items)
        self.hop_at = now
        self.signal_seen = False
        self.last_signal_at = 0.0
        self.last_snr = None
        return self.current()

    def next(self, now):
        return self._hop(self.index + 1, now) if self.active else None

    def prev(self, now):
        return self._hop(self.index - 1, now) if self.active else None

    @property
    def holding(self):
        """Stopped on activity (vs. still searching)."""
        return self.active and self.signal_seen

    def dwell_limit(self):
        return MAX_HOLD if self.signal_seen else DWELL_EMPTY

    def remaining(self, now):
        if not self.active:
            return 0.0
        if self.signal_seen:
            return max(0.0, min(MAX_HOLD - (now - self.hop_at),
                                SILENCE_RESUME
                                - (now - self.last_signal_at)))
        return max(0.0, DWELL_EMPTY - (now - self.hop_at))

    def poll(self, now, snr_db=None):
        """Call in the UI loop. Returns a new entry when it is time
        to hop to the next channel, otherwise None."""
        if snr_db is not None:
            self.last_snr = snr_db
            if snr_db >= SNR_THRESHOLD and self.active:
                if not self.signal_seen:
                    self.hits[self.index] = \
                        self.hits.get(self.index, 0) + 1
                self.signal_seen = True
                self.last_signal_at = now
                self.last_heard[self.index] = now
        if not self.active or len(self.items) < 2:
            return None
        if self.signal_seen:
            silent_for = now - self.last_signal_at
            held_for = now - self.hop_at
            if silent_for >= SILENCE_RESUME or held_for >= MAX_HOLD:
                return self._hop(self.index + 1, now)
            return None
        if now - self.hop_at >= DWELL_EMPTY:
            return self._hop(self.index + 1, now)
        return None

    def status_text(self, now):
        item = self.current()
        if not self.active or item is None:
            return ""
        name = item.get("title", "").lstrip("★ ").strip()
        sig = "SIGNAL - holding" if self.signal_seen else "searching"
        return "SCANNER %d/%d  %s  ·  %s  ·  next in %.0f s" % (
            self.index + 1, len(self.items), name, sig,
            max(1.0, self.remaining(now)))

    def rows(self, now=None):
        """Per-channel rows for the scanner screen."""
        now = time.time() if now is None else now
        out = []
        for i, item in enumerate(self.items):
            heard = self.last_heard.get(i)
            out.append({
                "title": item.get("title", "").lstrip("★ ").strip(),
                "freq": item.get("freq", 0),
                "mode": item.get("mode", ""),
                "current": i == self.index,
                "hits": self.hits.get(i, 0),
                "heard_ago": (int(now - heard)
                              if heard else None),
            })
        return out


# old name kept: the favorites scanner is the activity scanner
FavoriteScanner = ActivityScanner
