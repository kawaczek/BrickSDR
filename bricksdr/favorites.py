# -*- coding: utf-8 -*-
"""BrickSDR — ulubione częstotliwości (jak Frequency Manager w SDR#).

Trwały zapis JSON obok aplikacji: ulubione.json w APP_DIR
(/userdata/system/apps/rtlsdr/ulubione.json na cegle). Wpis:
nazwa, częstotliwość Hz, tryb demodulacji, bandwidth Hz (albo None),
gain dB. Pierwsze uruchomienie (brak pliku) zasiewa kilka sensownych
wpisów; pusta lista w pliku jest szanowana (użytkownik usunął wszystko).
"""
import json
import os

from .config import (APP_DIR, BANDWIDTHS, FREQ_MAX, FREQ_MIN, GAINS,
                     MODES, fmt_bandwidth)

FAVORITES_PATH = os.environ.get(
    "BRICKSDR_FAVORITES", os.path.join(APP_DIR, "ulubione.json"))
MAX_FAVORITES = 50

# zasiew przy pierwszym uruchomieniu: (nazwa, freq, tryb, pasmo, gain dB)
DEFAULTS = [
    ("CB kanał 20",       27_205_000,  "AM",   10_000,  49.6),
    ("Radio FM 99,6",     99_600_000,  "WFM",  200_000, 40.2),
    ("Lotnictwo",         124_000_000, "AM",   10_000,  40.2),
    ("PMR446 kanał 1",    446_006_250, "NFM",  12_500,  40.2),
    ("433,92 piloty",     433_920_000, "brak", None,    40.2),
    ("MeshCore 869,618",  869_618_000, "brak", None,    40.2),
]


def fmt_mhz(hz):
    """Częstotliwość po polsku, z przecinkiem: 99,600 MHz
    (PMR z dokładnością do 10 Hz: 446,00625 MHz)."""
    if hz % 1000:
        txt = ("%.5f" % (hz / 1e6)).rstrip("0")
    else:
        txt = "%.3f" % (hz / 1e6)
    return txt.replace(".", ",") + " MHz"


def auto_name(freq, mode):
    """Nazwa automatyczna, gdy użytkownik nie wpisuje własnej."""
    if mode and mode != "brak":
        return "%s %s" % (fmt_mhz(freq), mode)
    return fmt_mhz(freq)


def nearest_gain_idx(gain_db):
    return min(range(len(GAINS)), key=lambda i: abs(GAINS[i] - gain_db))


def nearest_bandwidth_idx(mode, bandwidth):
    values = BANDWIDTHS[mode]
    return min(range(len(values)), key=lambda i: abs(values[i] - bandwidth))


def _clean(entry):
    """Walidacja wpisu z pliku/UI; None, gdy wpis jest bez sensu."""
    try:
        freq = int(entry["freq"])
        mode = str(entry.get("mode") or "brak")
        if mode not in MODES:
            mode = "brak"
        bandwidth = entry.get("bandwidth")
        if mode in BANDWIDTHS and bandwidth:
            bandwidth = BANDWIDTHS[mode][
                nearest_bandwidth_idx(mode, int(bandwidth))]
        else:
            bandwidth = None
        gain = float(entry.get("gain", 40.2))
        gain = GAINS[nearest_gain_idx(gain)]
        name = str(entry.get("name") or "").strip() or auto_name(freq, mode)
    except (KeyError, TypeError, ValueError):
        return None
    if not (FREQ_MIN <= freq <= FREQ_MAX):
        return None
    return {"name": name[:48], "freq": freq, "mode": mode,
            "bandwidth": bandwidth, "gain": gain}


class Favorites:
    def __init__(self, path=None):
        self.path = path or FAVORITES_PATH
        self.items = []
        self.load()

    def load(self):
        if not os.path.exists(self.path):
            self.items = [_clean({"name": n, "freq": f, "mode": m,
                                   "bandwidth": b, "gain": g})
                          for n, f, m, b, g in DEFAULTS]
            self.save()
            return
        try:
            with open(self.path, encoding="utf-8") as fh:
                raw = json.load(fh)
            items = raw.get("ulubione", raw) if isinstance(raw, dict) else raw
            self.items = [e for e in (_clean(x) for x in items)
                          if e is not None][:MAX_FAVORITES]
        except (OSError, ValueError, AttributeError):
            self.items = []

    def save(self):
        data = {"ulubione": self.items}
        try:
            tmp = self.path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(data, fh, ensure_ascii=False, indent=1)
            os.replace(tmp, self.path)
        except OSError:
            try:    # /userdata (exfat) czasem nie lubi replace
                with open(self.path, "w", encoding="utf-8") as fh:
                    json.dump(data, fh, ensure_ascii=False, indent=1)
            except OSError:
                pass

    def find(self, freq, mode):
        for i, e in enumerate(self.items):
            if e["freq"] == freq and e["mode"] == mode:
                return i
        return None

    def contains(self, freq, mode):
        return self.find(freq, mode) is not None

    def add(self, freq, mode, bandwidth, gain_db, name=None):
        """Dodaj bieżące ustawienia; ten sam freq+tryb = aktualizacja
        pasma/gainu istniejącego wpisu (nazwa zostaje). Zwraca
        (status, wpis): status 'dodano'|'zaktualizowano'|'pelna'."""
        entry = _clean({"name": name, "freq": freq, "mode": mode,
                        "bandwidth": bandwidth, "gain": gain_db})
        if entry is None:
            return "blad", None
        idx = self.find(entry["freq"], entry["mode"])
        if idx is not None:
            entry["name"] = self.items[idx]["name"]
            self.items[idx] = entry
            self.save()
            return "zaktualizowano", entry
        if len(self.items) >= MAX_FAVORITES:
            return "pelna", None
        self.items.append(entry)
        self.save()
        return "dodano", entry

    def remove(self, index):
        if 0 <= index < len(self.items):
            entry = self.items.pop(index)
            self.save()
            return entry
        return None

    def menu_items(self):
        """Wpisy jako pozycje menu aplikacji (kind=favorite)."""
        items = []
        for i, e in enumerate(self.items):
            desc = fmt_mhz(e["freq"])
            if e["mode"] != "brak":
                desc += " · %s" % e["mode"]
                if e["bandwidth"]:
                    desc += " · pasmo %s" % fmt_bandwidth(e["bandwidth"])
            desc += " · gain %s dB" % (
                ("%.1f" % e["gain"]).replace(".", ","))
            items.append({
                "title": "★ " + e["name"], "desc": desc,
                "kind": "favorite", "fav_index": i,
                "freq": e["freq"], "mode": e["mode"],
                "bandwidth": e["bandwidth"],
                "gain_idx": nearest_gain_idx(e["gain"]),
            })
        return items
