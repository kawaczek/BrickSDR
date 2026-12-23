# -*- coding: utf-8 -*-
"""BrickSDR — FM station log from RDS (PS / PI / PTY).

Every station whose RDS name decodes — while listening normally
or during the FM RDS scan in Tools — lands in one list keyed by
frequency + PI code, newest first, and in the daily
logs/rds-YYYY-MM-DD.jsonl.  The Tools screen shows the collected
stations; A tunes straight to one.

The scan itself lives in app.py (it drives the stream); this
module owns the collection and the peak picker that turns an
rtl_power FM sweep into a short list of candidate stations, so
the scan only dwells where a carrier actually is.
"""
import time
from datetime import datetime

from .decoderlog import DecoderLogger


class StationLog:
    def __init__(self):
        self.stations = {}       # (freq_hz, pi) -> station dict
        self.logger = DecoderLogger("rds")
        self._logger_open = False

    def _ensure_logger(self):
        if not self._logger_open:
            self.logger.start()
            self._logger_open = True

    def note(self, freq_hz, ps, pi, pty_name="", now=None):
        """Record one decoded RDS identity. Returns the station
        dict when it is new or changed, else None.  A PS without
        a PI is kept too (keyed by frequency alone) but never
        overwrites a PI-confirmed entry on the same frequency."""
        ps = (ps or "").strip()
        if not freq_hz or not ps:
            return None
        now = time.time() if now is None else now
        key = (int(freq_hz), pi or "")
        st = self.stations.get(key)
        if st is None and not pi:
            # same frequency already known with a PI: update it
            for (f, p), cand in self.stations.items():
                if f == int(freq_hz) and p:
                    key, st = (f, p), cand
                    break
        if st is None:
            st = {"freq": int(freq_hz), "ps": ps, "pi": pi or "",
                  "pty": pty_name or "", "first_epoch": now,
                  "count": 0}
            self.stations[key] = st
            changed = True
        else:
            changed = st["ps"] != ps or \
                (pi and st["pi"] != pi)
            st["ps"] = ps
            if pi:
                st["pi"] = pi
            if pty_name:
                st["pty"] = pty_name
        st["last_epoch"] = now
        st["when"] = datetime.fromtimestamp(now).strftime("%H:%M:%S")
        st["count"] += 1
        if changed:
            self._ensure_logger()
            self.logger.log({
                "freq_hz": st["freq"], "ps": st["ps"],
                "pi": st["pi"], "pty": st["pty"],
                "title": "%.1f %s" % (st["freq"] / 1e6, st["ps"]),
            })
            return st
        return None

    def list(self):
        return sorted(self.stations.values(),
                      key=lambda s: s["freq"])

    def __len__(self):
        return len(self.stations)


def fm_peaks(freqs_mhz, peak_db, noise_db, min_snr_db=12.0,
             min_sep_mhz=0.15, limit=40):
    """rtl_power sweep -> candidate station frequencies (Hz).

    Local maxima at least min_snr_db over the noise floor,
    strongest first, kept min_sep_mhz apart (one station's
    shoulders are not three stations), returned in dial order.
    """
    cands = []
    n = len(freqs_mhz)
    for i in range(n):
        if peak_db[i] - noise_db < min_snr_db:
            continue
        lo = peak_db[i - 1] if i > 0 else -999
        hi = peak_db[i + 1] if i < n - 1 else -999
        if peak_db[i] >= lo and peak_db[i] >= hi:
            cands.append((peak_db[i], freqs_mhz[i]))
    cands.sort(reverse=True)
    chosen = []
    for _db, mhz in cands:
        if all(abs(mhz - c) >= min_sep_mhz for c in chosen):
            chosen.append(mhz)
        if len(chosen) >= limit:
            break
    # snap to the 100 kHz FM raster
    return sorted(int(round(mhz * 10)) * 100_000 for mhz in chosen)
