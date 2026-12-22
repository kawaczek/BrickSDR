# -*- coding: utf-8 -*-
"""BrickSDR — favorites frequency scanner.

Hops through Favorites (like the scanner in SDR#): an empty frequency
is skipped quickly (1.5 s), and when a signal appears at band center
(spectrum SNR above the threshold) it stays longer (6 s) so you can
listen — then moves on, so FM stations do not block the scan forever.
D-pad left/right = manually previous/next,
B = stop on the current one, A = menu. Pure logic without pygame;
app.py supplies time and SNR, so it can be tested locally.
"""

DWELL_EMPTY = 1.5       # s without signal -> next
DWELL_SIGNAL = 6.0      # s with signal -> listen, then move on
SNR_THRESHOLD = 10.0    # dB above the noise median at band center


class FavoriteScanner:
    def __init__(self):
        self.active = False
        self.items = []
        self.index = 0
        self.hop_at = 0.0
        self.signal_seen = False
        self.last_snr = None

    def start(self, items, now, start_index=0):
        """items: Favorites menu entries (dict with freq/mode/...).
        Returns the current entry, or None if the list is empty."""
        self.items = list(items)
        if not self.items:
            self.active = False
            return None
        self.active = True
        self.index = start_index % len(self.items)
        self.hop_at = now
        self.signal_seen = False
        self.last_snr = None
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
        self.last_snr = None
        return self.current()

    def next(self, now):
        return self._hop(self.index + 1, now) if self.active else None

    def prev(self, now):
        return self._hop(self.index - 1, now) if self.active else None

    def dwell_limit(self):
        return DWELL_SIGNAL if self.signal_seen else DWELL_EMPTY

    def remaining(self, now):
        if not self.active:
            return 0.0
        return max(0.0, self.dwell_limit() - (now - self.hop_at))

    def poll(self, now, snr_db=None):
        """Call in the UI loop. Returns a new entry when it is time to
        hop to the next favorite, otherwise None."""
        if not self.active or len(self.items) < 2:
            if snr_db is not None:
                self.last_snr = snr_db
                if snr_db >= SNR_THRESHOLD:
                    self.signal_seen = True
            return None
        if snr_db is not None:
            self.last_snr = snr_db
            if snr_db >= SNR_THRESHOLD:
                self.signal_seen = True
        if now - self.hop_at >= self.dwell_limit():
            return self._hop(self.index + 1, now)
        return None

    def status_text(self, now):
        item = self.current()
        if not self.active or item is None:
            return ""
        name = item.get("title", "").lstrip("★ ").strip()
        sig = "signal" if self.signal_seen else "silence"
        return "SCANNER %d/%d  %s  ·  %s  ·  next in %.0f s" % (
            self.index + 1, len(self.items), name, sig,
            max(1.0, self.remaining(now)))
