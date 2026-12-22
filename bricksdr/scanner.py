# -*- coding: utf-8 -*-
"""BrickSDR — skaner ulubionych częstotliwości.

Przeskakuje po ulubionych (jak skaner w SDR#): pusta częstotliwość
jest pomijana szybko (1,5 s), a gdy w środku pasma pojawi się sygnał
(SNR widma powyżej progu), zostaje dłużej (6 s), żeby dało się
posłuchać — potem jedzie dalej, więc stacje FM nie blokują skanu
na zawsze. D-pad lewo/prawo = ręcznie poprzednia/następna,
B = zatrzymaj na bieżącej, A = menu. Czysta logika bez pygame;
czas i SNR podaje app.py, więc testuje się lokalnie.
"""

DWELL_EMPTY = 1.5       # s bez sygnału -> następna
DWELL_SIGNAL = 6.0      # s z sygnałem -> posłuchaj i dalej
SNR_THRESHOLD = 10.0    # dB nad medianą szumu w środku pasma


class FavoriteScanner:
    def __init__(self):
        self.active = False
        self.items = []
        self.index = 0
        self.hop_at = 0.0
        self.signal_seen = False
        self.last_snr = None

    def start(self, items, now, start_index=0):
        """items: pozycje menu ulubionych (dict z freq/mode/...).
        Zwraca bieżącą pozycję albo None, gdy lista pusta."""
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
        """Wywołuj w pętli UI. Zwraca nową pozycję, gdy czas przeskoczyć
        na następną ulubioną, inaczej None."""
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
        sig = "sygnał" if self.signal_seen else "cisza"
        return "SKANER %d/%d  %s  ·  %s  ·  następna za %.0f s" % (
            self.index + 1, len(self.items), name, sig,
            max(1.0, self.remaining(now)))
