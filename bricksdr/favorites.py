# -*- coding: utf-8 -*-
"""BrickSDR — favorite frequencies (like the Frequency Manager in SDR#).

Persistent JSON next to the app: favorites.json in APP_DIR
(/userdata/system/apps/rtlsdr/favorites.json on the Brick). An entry:
name, frequency Hz, demodulation mode, bandwidth Hz (or None),
gain dB. The first run (no file) seeds a few sensible entries;
an empty list in the file is respected (the user deleted everything).
Older versions used ulubione.json with an "ulubione" key and the
Polish mode value "brak"; those files are migrated on load.
"""
import json
import os

from .config import (APP_DIR, BANDWIDTHS, FREQ_MAX, FREQ_MIN, GAINS,
                     MODES, fmt_bandwidth)

FAVORITES_PATH = os.environ.get(
    "BRICKSDR_FAVORITES", os.path.join(APP_DIR, "favorites.json"))
MAX_FAVORITES = 50
LEGACY_PATH = os.path.join(APP_DIR, "ulubione.json")

# seed on first run: (name, freq, mode, bandwidth, gain dB)
DEFAULTS = [
    ("CB channel 20",     27_205_000,  "AM",   10_000,  49.6),
    ("FM Radio 99.6",     99_600_000,  "WFM",  200_000, 40.2),
    ("Aviation",          124_000_000, "AM",   10_000,  40.2),
    ("PMR446 channel 1",  446_006_250, "NFM",  12_500,  40.2),
    ("433.92 remotes",    433_920_000, "off", None,    40.2),
    ("MeshCore 869.618",  869_618_000, "off", None,    40.2),
]


# Known Polish seed names from older versions, keyed by (name, freq) so
# user-added entries are never renamed: renamed to English on load.
LEGACY_SEED_NAMES = {
    ("CB kanał 20", 27_205_000): "CB channel 20",
    ("Radio FM 99,6", 99_600_000): "FM Radio 99.6",
    ("Lotnictwo", 124_000_000): "Aviation",
    ("PMR446 kanał 1", 446_006_250): "PMR446 channel 1",
    ("433,92 piloty", 433_920_000): "433.92 remotes",
    ("MeshCore 869,618", 869_618_000): "MeshCore 869.618",
}


def fmt_mhz(hz):
    """Frequency with a decimal point: 99.600 MHz
    (PMR to 10 Hz precision: 446.00625 MHz)."""
    if hz % 1000:
        txt = ("%.5f" % (hz / 1e6)).rstrip("0")
    else:
        txt = "%.3f" % (hz / 1e6)
    return txt + " MHz"


def auto_name(freq, mode):
    """Automatic name when the user does not enter their own."""
    if mode and mode != "off":
        return "%s %s" % (fmt_mhz(freq), mode)
    return fmt_mhz(freq)


def nearest_gain_idx(gain_db):
    return min(range(len(GAINS)), key=lambda i: abs(GAINS[i] - gain_db))


def nearest_bandwidth_idx(mode, bandwidth):
    values = BANDWIDTHS[mode]
    return min(range(len(values)), key=lambda i: abs(values[i] - bandwidth))


def _clean(entry):
    """Validation of an entry from the file/UI; None if it makes no sense."""
    try:
        freq = int(entry["freq"])
        mode = str(entry.get("mode") or "off")
        if mode == "brak":  # legacy Polish mode value
            mode = "off"
        if mode not in MODES:
            mode = "off"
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
        source = self.path
        if not os.path.exists(source) and os.path.exists(LEGACY_PATH):
            source = LEGACY_PATH  # migrate the old Polish filename
        if not os.path.exists(source):
            self.items = [_clean({"name": n, "freq": f, "mode": m,
                                   "bandwidth": b, "gain": g})
                          for n, f, m, b, g in DEFAULTS]
            self.save()
            return
        try:
            with open(source, encoding="utf-8") as fh:
                raw = json.load(fh)
            if isinstance(raw, dict):
                items = raw.get("favorites", raw.get("ulubione", []))
            else:
                items = raw
            self.items = [e for e in (_clean(x) for x in items)
                          if e is not None][:MAX_FAVORITES]
            for e in self.items:
                e["name"] = LEGACY_SEED_NAMES.get(
                    (e["name"], e["freq"]), e["name"])
        except (OSError, ValueError, AttributeError):
            self.items = []

    def save(self):
        data = {"favorites": self.items}
        try:
            tmp = self.path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(data, fh, ensure_ascii=False, indent=1)
            os.replace(tmp, self.path)
        except OSError:
            try:    # /userdata (exfat) sometimes does not like replace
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
        """Add the current settings; same freq+mode = update the
        bandwidth/gain of the existing entry (the name stays). Returns
        (status, entry); the status codes are legacy internal keys
        shared with app.py (added/updated/full/error)."""
        entry = _clean({"name": name, "freq": freq, "mode": mode,
                        "bandwidth": bandwidth, "gain": gain_db})
        if entry is None:
            return "error", None
        idx = self.find(entry["freq"], entry["mode"])
        if idx is not None:
            entry["name"] = self.items[idx]["name"]
            self.items[idx] = entry
            self.save()
            return "updated", entry
        if len(self.items) >= MAX_FAVORITES:
            return "full", None
        self.items.append(entry)
        self.save()
        return "added", entry

    def remove(self, index):
        if 0 <= index < len(self.items):
            entry = self.items.pop(index)
            self.save()
            return entry
        return None

    def menu_items(self):
        """Entries as app menu items (kind=favorite)."""
        items = []
        for i, e in enumerate(self.items):
            desc = fmt_mhz(e["freq"])
            if e["mode"] != "off":
                desc += " · %s" % e["mode"]
                if e["bandwidth"]:
                    desc += " · bandwidth %s" % fmt_bandwidth(e["bandwidth"])
            desc += " · gain %.1f dB" % e["gain"]
            items.append({
                "title": "★ " + e["name"], "desc": desc,
                "kind": "favorite", "fav_index": i,
                "freq": e["freq"], "mode": e["mode"],
                "bandwidth": e["bandwidth"],
                "gain_idx": nearest_gain_idx(e["gain"]),
            })
        return items
