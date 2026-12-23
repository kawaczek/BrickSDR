# -*- coding: utf-8 -*-
"""BrickSDR — ADS-B 1090 MHz decoder (Mode S / DF17).

Frames come from rtl_adsb in the rtl-sdr package (already in the
Brick's bin/), which prints Mode S messages as hex. Here we decode
DF17/18: callsign (TC 1-4), CPR even/odd position (TC 9-18/20-22)
with altitude, and speed/heading (TC 19). Mode S CRC-24 rejects
false frames. An antenna tuned for 868 MHz will be weak at
1090 MHz — the screen says so, but the decoder works with any
antenna.

The pure decoding logic (decode_message / AircraftStore) does not
import pygame and is tested locally on known vectors.
"""
import math
import os
import re
import subprocess
import threading
import time

from .config import BIN_DIR, tool_env
from .procs import TailReader, kill_tree, spawn

_CALLSIGN_CHARS = ("#ABCDEFGHIJKLMNOPQRSTUVWXYZ#####"
                   " ###############0123456789######")
_HEX_RE = re.compile(r"\b([0-9A-Fa-f]{28})\b")
# Mode S CRC polynomial: x^24+x^23+x^22+x^21+x^20+x^19+x^18+x^17+
# x^16+x^15+x^14+x^13+x^12+x^10+x^3+1
_CRC_POLY = 0x1FFF409


def _bits(data, start, length):
    """Bits [start, start+length) from bytes, MSB first."""
    val = 0
    for i in range(start, start + length):
        val = (val << 1) | ((data[i // 8] >> (7 - i % 8)) & 1)
    return val


def crc24_ok(data):
    """DF17/18: the CRC remainder of the whole 112-bit frame must be zero."""
    reg = 0
    for i in range(len(data) * 8):
        reg = (reg << 1) | ((data[i // 8] >> (7 - i % 8)) & 1)
        if reg & (1 << 24):
            reg ^= _CRC_POLY
    return reg == 0


def _altitude_ft(field12):
    """12-bit altitude field; Q=1 -> 25 ft steps, Q=0 -> Gillham
    (skipped, returns None)."""
    if field12 == 0:
        return None
    if (field12 >> 4) & 1:                      # Q bit
        n = ((field12 >> 5) << 4) | (field12 & 0xF)
        return n * 25 - 1000
    return None


def _nl(lat):
    """Number of CPR longitude zones for latitude lat."""
    if lat == 0:
        return 59
    if abs(lat) == 87:
        return 2
    if abs(lat) > 87:
        return 1
    a = 1 - math.cos(math.pi / 30.0)
    b = math.cos(math.radians(abs(lat))) ** 2
    return int(math.floor(2 * math.pi / math.acos(1 - a / b)))


def cpr_global(even, odd, newest_odd):
    """Global CPR decoding from an even/odd pair.
    even/odd: (lat_cpr, lon_cpr) in the range 0..1. Returns (lat, lon)."""
    lat_e, lon_e = even
    lat_o, lon_o = odd
    dlat_e, dlat_o = 360.0 / 60, 360.0 / 59
    j = math.floor(59 * lat_e - 60 * lat_o + 0.5)
    lat_e_dec = dlat_e * ((j % 60) + lat_e)
    lat_o_dec = dlat_o * ((j % 59) + lat_o)
    if lat_e_dec >= 270:
        lat_e_dec -= 360
    if lat_o_dec >= 270:
        lat_o_dec -= 360
    if _nl(lat_e_dec) != _nl(lat_o_dec):
        return None
    lat = lat_o_dec if newest_odd else lat_e_dec
    nl = _nl(lat)
    ni = max(nl - (1 if newest_odd else 0), 1)
    dlon = 360.0 / ni
    m = math.floor(lon_e * (nl - 1) - lon_o * nl + 0.5)
    lon_cpr = lon_o if newest_odd else lon_e
    lon = dlon * ((m % ni) + lon_cpr)
    if lon > 180:
        lon -= 360
    return lat, lon


def decode_message(hexmsg):
    """Mode S frame hex -> dict or None (not DF17/18 / bad CRC)."""
    try:
        data = bytes.fromhex(hexmsg.strip().strip("*;"))
    except ValueError:
        return None
    if len(data) != 14:
        return None
    df = data[0] >> 3
    if df not in (17, 18) or not crc24_ok(data):
        return None
    out = {"icao": data[1:4].hex().upper(), "df": df}
    tc = data[4] >> 3
    out["tc"] = tc
    if 1 <= tc <= 4:
        chars = []
        for i in range(8):
            code = _bits(data, 40 + i * 6, 6)
            chars.append(_CALLSIGN_CHARS[code] if code < 64 else " ")
        out["callsign"] = "".join(chars).strip()
    elif 9 <= tc <= 18 or 20 <= tc <= 22:
        out["alt_ft"] = _altitude_ft(_bits(data, 40, 12))
        out["odd"] = bool(_bits(data, 53, 1))
        out["lat_cpr"] = _bits(data, 54, 17) / 131072.0
        out["lon_cpr"] = _bits(data, 71, 17) / 131072.0
    elif tc == 19:
        subtype = data[4] & 7
        if subtype in (1, 2):
            ew_sign = _bits(data, 45, 1)
            ew_vel = _bits(data, 46, 10) - 1
            ns_sign = _bits(data, 56, 1)
            ns_vel = _bits(data, 57, 10) - 1
            if ew_vel >= 0 and ns_vel >= 0:
                scale = 4 if subtype == 2 else 1
                vx = (-ew_vel if ew_sign else ew_vel) * scale
                vy = (-ns_vel if ns_sign else ns_vel) * scale
                out["speed_kt"] = int(round(math.hypot(vx, vy)))
                out["heading"] = int(round(
                    math.degrees(math.atan2(vx, vy)) % 360))
            vr_sign = _bits(data, 68, 1)
            vr = (_bits(data, 69, 9) - 1) * 64
            if vr >= 0:
                out["vert_fpm"] = -vr if vr_sign else vr
        elif subtype in (3, 4):
            if _bits(data, 45, 1):
                out["heading"] = int(round(
                    _bits(data, 46, 10) / 1024.0 * 360))
            speed = _bits(data, 57, 10) - 1
            if speed >= 0:
                out["speed_kt"] = speed * (4 if subtype == 4 else 1)
    return out


class AircraftStore:
    """Aircraft by ICAO; position from a CPR even/odd pair (within 10 s)."""

    def __init__(self):
        self.aircraft = {}
        self.messages = 0

    def feed(self, hexmsg, now=None):
        now = time.time() if now is None else now
        msg = decode_message(hexmsg)
        if msg is None:
            return None
        self.messages += 1
        ac = self.aircraft.setdefault(msg["icao"], {
            "icao": msg["icao"], "callsign": "", "alt_ft": None,
            "speed_kt": None, "heading": None, "vert_fpm": None,
            "lat": None, "lon": None, "msgs": 0, "last": now,
            "trail": [], "_even": None, "_odd": None,
        })
        ac["msgs"] += 1
        ac["last"] = now
        for key in ("callsign", "alt_ft", "speed_kt", "heading",
                    "vert_fpm"):
            if msg.get(key) not in (None, ""):
                ac[key] = msg[key]
        if "lat_cpr" in msg:
            slot = "_odd" if msg["odd"] else "_even"
            ac[slot] = (msg["lat_cpr"], msg["lon_cpr"], now)
            ev, od = ac["_even"], ac["_odd"]
            if ev and od and abs(ev[2] - od[2]) <= 10:
                pos = cpr_global((ev[0], ev[1]), (od[0], od[1]),
                                 newest_odd=od[2] >= ev[2])
                if pos:
                    ac["lat"], ac["lon"] = pos
                    trail = ac.setdefault("trail", [])
                    if not trail or abs(trail[-1][0] - pos[0]) > 1e-4 \
                            or abs(trail[-1][1] - pos[1]) > 1e-4:
                        trail.append((round(pos[0], 5),
                                      round(pos[1], 5)))
                        del trail[:-40]
        return ac

    def list(self, now=None, max_age=120):
        now = time.time() if now is None else now
        alive = [ac for ac in self.aircraft.values()
                 if now - ac["last"] <= max_age]
        return sorted(alive, key=lambda a: -a["last"])

    def map_points(self, now=None):
        """Live map points for the offline map (Y in the decoder):
        one per aircraft with a CPR position, trail included."""
        pts = []
        for ac in self.list(now=now):
            if ac["lat"] is None or ac["lon"] is None:
                continue
            name = ac["callsign"] or ac["icao"]
            bits = []
            if ac["alt_ft"] is not None:
                bits.append("%d ft" % ac["alt_ft"])
            if ac["speed_kt"] is not None:
                bits.append("%d kt" % ac["speed_kt"])
            if ac["heading"] is not None:
                bits.append("heading %03d" % ac["heading"])
            pts.append({
                "name": name, "lat": ac["lat"], "lon": ac["lon"],
                "type": None, "kind": "aircraft",
                "detail": "  ".join(bits) or ac["icao"],
                "trail": list(ac.get("trail") or []),
                "heading": ac["heading"],
            })
        return pts


class AdsbDecoder:
    """rtl_adsb process -> AircraftStore. start(gain_db) / stop()."""

    def __init__(self):
        self.proc = None
        self.thread = None
        self.store = AircraftStore()
        self.started_at = 0.0
        self.error = ""
        self.tail = None
        self.gain_db = 49.6

    @staticmethod
    def available():
        path = os.path.join(BIN_DIR, "rtl_adsb")
        return os.path.isfile(path) and os.access(path, os.X_OK)

    @property
    def elapsed(self):
        return int(time.time() - self.started_at) if self.started_at else 0

    def start(self, gain_db=49.6):
        self.stop()
        self.gain_db = gain_db
        self.store = AircraftStore()
        if not self.available():
            self.error = "rtl_adsb binary missing in bin/"
            return False
        cmd = [os.path.join(BIN_DIR, "rtl_adsb"), "-g", str(gain_db)]
        try:
            self.proc = spawn(
                cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                env=tool_env())
        except OSError as e:
            self.error = str(e)
            return False
        self.tail = TailReader(self.proc.stderr)
        self.error = ""
        self.started_at = time.time()
        self.thread = threading.Thread(target=self._reader, daemon=True)
        self.thread.start()
        return True

    def poll_error(self):
        if self.error:
            return self.error
        if self.proc is not None and self.proc.poll() is not None:
            detail = self.tail.text() if self.tail else ""
            self.error = ("rtl_adsb exited (code %s) — dongle in use "
                          "or unplugged.%s"
                          % (self.proc.returncode,
                             (" " + detail) if detail else ""))
        return self.error

    def stop(self):
        proc, self.proc = self.proc, None
        kill_tree(proc)
        if self.thread is not None and self.thread.is_alive():
            self.thread.join(timeout=1)
        self.thread = None

    def _reader(self):
        proc = self.proc
        try:
            for raw in proc.stdout:
                line = raw.decode("ascii", "replace")
                m = _HEX_RE.search(line)
                if m:
                    self.store.feed(m.group(1))
        except Exception:
            pass
