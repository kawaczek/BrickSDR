# -*- coding: utf-8 -*-
"""BrickSDR staging — radiosonde decoder (400-406 MHz, Vaisala RS41).

Pipeline: rtl_power scan of 400-406 MHz -> lock the strongest
carrier -> rtl_sdr (240 kS/s) -> bin/bricksdr_sonde (C helper:
FM discriminator, header correlation, bit sampling) -> JSON lines
with the whitened frame hex -> this module de-whitens and parses.

RS41 frame (community reverse engineering, cf. bazjo/RS41_Decoding
and rs1729/RS rs41mod, from which the block offsets and the PTU
calibration maths below are taken): GFSK 4800 baud, deviation
about +-2.4 kHz, one 320-byte frame per second (518 max with
xdata).  Bytes are XOR-whitened with a 64-byte mask and sent
LSB-first.  After de-whitening: 8-byte header 86 35 F4 40 93 DF
1A 60, 48 bytes Reed-Solomon parity, 1 frame-type byte
(0x0F standard / 0xF0 extended), then TLV blocks
[id][len][data][CRC-16 LE] with CRC-16/CCITT (poly 0x1021,
init 0xFFFF) over the data part only:
  0x79 status  frame number, serial, battery, cal subframe
  0x7A meas    12 x u24 sensor counts (T / RH / TH / P triples)
  0x7C GPS1    GPS week + iTOW, satellite list
  0x7D GPS2    raw pseudoranges (not parsed)
  0x7B GPS3    ECEF position (cm) + velocity (cm/s), numSV
  0x7E xdata   auxiliary (reported as hex only)
  0x76 empty
Blocks are CRC-checked individually, so a frame with a damaged
block still yields e.g. the position.  The Reed-Solomon ECC is
NOT implemented in v1: on a weak signal frames that rs41mod
would repair are lost here (the block CRCs still gate garbage).
Temperature/humidity need the calibration subframes carried one
per frame in the status block (51 subframes, ~51 s to collect
the full set; temperature needs subframes 3-6, humidity also 7).
Humidity uses rs41mod's empirical formula and is approximate.
Pressure (RS41-SGP only) is not converted in v1.

Other sonde types (DFM, M10/M20, iMS...) are detected as a
carrier in the band but not decoded; the frame list says so
instead of inventing data.  No ready Debian arm64 package exists
for sondedump / rs41mod / radiosonde_auto_rx (checked 2026-12),
hence the own C helper, same pattern as bricksdr_meshcore.

Interface mirrors MeshcoreDecoder: start(gain_db) -> bool,
stop(), frames (dicts, newest last, max 100), count (RS41
frames with at least the status or GPS block CRC-ok),
started_at, elapsed, error, poll_error(), logger.
"""
import json
import math
import os
import struct
import subprocess
import threading
import time
from datetime import datetime, timedelta, timezone

try:
    from bricksdr.config import BIN_DIR, rtl_block_size, tool_env
    from bricksdr.decoderlog import DecoderLogger
    from bricksdr.procs import TailReader, kill_tree, spawn
except ImportError:                     # staging / standalone use
    from .config import BIN_DIR, rtl_block_size, tool_env      # noqa
    from .decoderlog import DecoderLogger                      # noqa
    from .procs import TailReader, kill_tree, spawn            # noqa

SCAN_LOW_HZ = 400_000_000
SCAN_HIGH_HZ = 406_000_000
SAMPLE_RATE = 240_000            # 5x decimation in the helper -> 48 k
DWELL_S = 14.0                   # per candidate carrier
RESCAN_PAUSE_S = 5.0
PEAK_ABOVE_NOISE_DB = 10.0

MASK = bytes([
    0x96, 0x83, 0x3E, 0x51, 0xB1, 0x49, 0x08, 0x98,
    0x32, 0x05, 0x59, 0x0E, 0xF9, 0x44, 0xC6, 0x26,
    0x21, 0x60, 0xC2, 0xEA, 0x79, 0x5D, 0x6D, 0xA1,
    0x54, 0x69, 0x47, 0x0C, 0xDC, 0xE8, 0x5C, 0xF1,
    0xF7, 0x76, 0x82, 0x7F, 0x07, 0x99, 0xA2, 0x2C,
    0x93, 0x7C, 0x30, 0x63, 0xF5, 0x10, 0x2E, 0x61,
    0xD0, 0xBC, 0xB4, 0xB6, 0x06, 0xAA, 0xF4, 0x23,
    0x78, 0x6E, 0x3B, 0xAE, 0xBF, 0x7B, 0x4C, 0xC1])
HEADER = bytes([0x86, 0x35, 0xF4, 0x40, 0x93, 0xDF, 0x1A, 0x60])
BLOCK_NAMES = {0x79: "status", 0x7A: "meas", 0x7B: "gps_pos",
               0x7C: "gps_time", 0x7D: "gps_raw", 0x7E: "xdata",
               0x76: "empty", 0x7F: "sgm_meas"}
GPS_EPOCH = datetime(1980, 1, 6, tzinfo=timezone.utc)
LEAP_SECONDS = 18                # GPS-UTC offset since 2017-01-01


def crc16(data):
    """CRC-16/CCITT, poly 0x1021, init 0xFFFF (RS41 block CRC)."""
    crc = 0xFFFF
    for byte in data:
        crc ^= byte << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021) & 0xFFFF if crc & 0x8000 \
                else (crc << 1) & 0xFFFF
    return crc


def dewhiten(raw):
    return bytes(b ^ MASK[i % 64] for i, b in enumerate(raw))


def ecef_to_geodetic(x, y, z):
    """ECEF metres -> (lat_deg, lon_deg, alt_m) on WGS84."""
    a, b = 6378137.0, 6356752.31424518
    e2 = (a * a - b * b) / (a * a)
    ee2 = (a * a - b * b) / (b * b)
    lon = math.atan2(y, x)
    p = math.hypot(x, y)
    t = math.atan2(z * a, p * b)
    lat = math.atan2(z + ee2 * b * math.sin(t) ** 3,
                     p - e2 * a * math.cos(t) ** 3)
    r = a / math.sqrt(1 - e2 * math.sin(lat) ** 2)
    alt = p / math.cos(lat) - r if abs(math.cos(lat)) > 1e-9 else 0.0
    return math.degrees(lat), math.degrees(lon), alt


def _u16(d, o):
    return d[o] | (d[o + 1] << 8)


def _i16(d, o):
    v = _u16(d, o)
    return v - 0x10000 if v & 0x8000 else v


def _u24(d, o):
    return d[o] | (d[o + 1] << 8) | (d[o + 2] << 16)


def parse_frame(raw, descrambled=False):
    """Whitened RS41 frame bytes -> telemetry dict (never raises).

    Only CRC-ok blocks contribute fields; `blocks_ok` /
    `blocks_bad` list what was seen.  Temperature/humidity are
    filled in by Rs41Calibrator once calibration subframes have
    been collected — a single frame does not carry them."""
    out = {"type": "RS41", "header_ok": False, "extended": False,
           "blocks_ok": [], "blocks_bad": [], "serial": "",
           "frame_no": None, "batt_v": None, "calfr": None,
           "cal_bytes": b"", "meas": [], "lat": None, "lon": None,
           "alt_m": None, "speed_ms": None, "heading_deg": None,
           "climb_ms": None, "sats": None, "pdop_raw": None,
           "gps_time": None, "xdata_hex": "", "temp_c": None,
           "humidity_pct": None, "title": "RS41", "detail": ""}
    frame = raw if descrambled else dewhiten(raw)
    if len(frame) < 57 or frame[:8] != HEADER:
        return out
    out["header_ok"] = True
    out["extended"] = frame[56] == 0xF0
    pos = 57
    while pos + 4 <= len(frame):
        bid, blen = frame[pos], frame[pos + 1]
        end = pos + 2 + blen
        if end + 2 > len(frame):
            break
        data = frame[pos + 2:end]
        name = BLOCK_NAMES.get(bid, "0x%02x" % bid)
        if crc16(data) != _u16(frame, end):
            out["blocks_bad"].append(name)
            pos = end + 2
            continue
        out["blocks_ok"].append(name)
        try:
            if bid == 0x79 and blen >= 40:
                out["frame_no"] = _u16(data, 0)
                out["serial"] = data[2:10].decode(
                    "ascii", "replace").strip("\x00 ")
                out["batt_v"] = data[10] / 10.0
                out["calfr"] = data[23]
                out["cal_bytes"] = bytes(data[24:40])
            elif bid == 0x7A and blen >= 36:
                out["meas"] = [_u24(data, 3 * i) for i in range(12)]
            elif bid == 0x7C and blen >= 6:
                week, itow_ms = _u16(data, 0), struct.unpack_from(
                    "<I", data, 2)[0]
                gps = GPS_EPOCH + timedelta(
                    weeks=week, milliseconds=itow_ms)
                out["gps_time"] = (gps - timedelta(
                    seconds=LEAP_SECONDS)).isoformat()
                out["gps_week"], out["gps_itow_ms"] = week, itow_ms
            elif bid == 0x7B and blen >= 21:
                xyz = [struct.unpack_from("<i", data, 4 * i)[0] / 100.0
                       for i in range(3)]
                vel = [_i16(data, 12 + 2 * i) / 100.0
                       for i in range(3)]
                lat, lon, alt = ecef_to_geodetic(*xyz)
                if -1000.0 < alt < 80000.0 and any(xyz):
                    out["lat"], out["lon"], out["alt_m"] = lat, lon, alt
                    phi, lam = math.radians(lat), math.radians(lon)
                    vn = (-vel[0] * math.sin(phi) * math.cos(lam)
                          - vel[1] * math.sin(phi) * math.sin(lam)
                          + vel[2] * math.cos(phi))
                    ve = -vel[0] * math.sin(lam) + vel[1] * math.cos(lam)
                    vu = (vel[0] * math.cos(phi) * math.cos(lam)
                          + vel[1] * math.cos(phi) * math.sin(lam)
                          + vel[2] * math.sin(phi))
                    out["speed_ms"] = math.hypot(vn, ve)
                    out["heading_deg"] = math.degrees(
                        math.atan2(ve, vn)) % 360.0
                    out["climb_ms"] = vu
                out["sats"] = data[18]
                out["pdop_raw"] = data[20]
            elif bid == 0x7E:
                out["xdata_hex"] = data.hex()
        except (IndexError, struct.error):
            pass
        pos = end + 2
    bits = []
    if out["serial"]:
        bits.append(out["serial"])
    if out["lat"] is not None:
        bits.append("%.5f, %.5f  %.0f m" % (out["lat"], out["lon"],
                                            out["alt_m"]))
    if out["batt_v"]:
        bits.append("%.1f V" % out["batt_v"])
    out["title"] = "RS41 " + (out["serial"] or "?")
    out["detail"] = "  ".join(bits)
    return out


class Rs41Calibrator:
    """Collects calibration subframes (one per frame, 51 total)
    and converts meas counts to temperature / humidity with the
    rs41mod formulas.  Resets when the serial changes."""

    def __init__(self):
        self.serial = ""
        self.subframes = {}          # calfr -> 16 bytes

    @property
    def collected(self):
        return len(self.subframes)

    def _cal(self):
        blob = bytearray(51 * 16)
        for idx, data in self.subframes.items():
            if 0 <= idx < 51:
                blob[idx * 16:idx * 16 + 16] = data
        return blob

    def _f32(self, blob, off):
        return struct.unpack_from("<f", blob, off)[0]

    def add(self, parsed):
        """Feed a parse_frame() dict; fills temp_c/humidity_pct
        in place when enough calibration is present."""
        if parsed.get("serial") and parsed["serial"] != self.serial:
            self.serial = parsed["serial"]
            self.subframes = {}
        calfr = parsed.get("calfr")
        if calfr is not None and 0 <= calfr <= 0x32 \
                and len(parsed.get("cal_bytes", b"")) == 16:
            self.subframes.setdefault(calfr, parsed["cal_bytes"])
        meas = parsed.get("meas") or []
        if len(meas) < 9:
            return parsed
        have = self.subframes
        blob = self._cal()
        rf1, rf2 = self._f32(blob, 61), self._f32(blob, 65)

        def temp(f, f1, f2, co_off, cal_off):
            if f2 == f1 or rf2 == rf1:
                return None
            g = (f2 - f1) / (rf2 - rf1)
            rb = (f1 * rf2 - f2 * rf1) / (f2 - f1)
            r = (f / g - rb) * self._f32(blob, cal_off)
            co = [self._f32(blob, co_off + 4 * i) for i in range(3)]
            return (co[0] + co[1] * r + co[2] * r * r
                    + self._f32(blob, cal_off + 4)) \
                * (1.0 + self._f32(blob, cal_off + 8))

        if all(k in have for k in (3, 4, 5, 6)):
            t = temp(meas[0], meas[1], meas[2], 77, 89)
            if t is not None and -120.0 < t < 80.0:
                parsed["temp_c"] = round(t, 2)
        if parsed["temp_c"] is not None and 7 in have \
                and meas[5] != meas[4]:
            # rs41mod empirical humidity (approximate by design)
            cal_h0 = self._f32(blob, 117)
            if cal_h0:
                fh = (meas[3] - meas[4]) / (meas[5] - meas[4])
                rh = 100.0 * ((350.0 / cal_h0) * fh - 7.5)
                t = parsed["temp_c"]
                rh += -t / 5.5
                if t < -20.0:
                    rh *= 1.0 + (-20.0 - t) / 100.0
                if t < -40.0:
                    rh *= 1.0 + (-40.0 - t) / 120.0
                parsed["humidity_pct"] = round(
                    min(100.0, max(0.0, rh)), 1)
                parsed["humidity_approx"] = True
        return parsed


def parse_rtl_power_csv(text):
    """rtl_power CSV text -> sorted [(freq_hz, db)] bins."""
    bins = {}
    for line in text.splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 7:
            continue
        try:
            low, step = float(parts[2]), float(parts[4])
            values = [float(v) for v in parts[6:] if v]
        except ValueError:
            continue
        for i, v in enumerate(values):
            freq = low + i * step
            if freq not in bins or v > bins[freq]:
                bins[freq] = v
    return sorted(bins.items())


def find_peaks(bins, above_db=PEAK_ABOVE_NOISE_DB):
    """Bins -> [(freq_hz, db)] carrier peaks, strongest first.
    A peak is a cluster of bins above median+above_db; its
    frequency is the cluster's strongest bin."""
    if not bins:
        return []
    levels = sorted(db for _f, db in bins)
    noise = levels[len(levels) // 2]
    peaks, cluster = [], []
    for freq, db in bins:
        if db >= noise + above_db:
            cluster.append((freq, db))
        elif cluster:
            peaks.append(max(cluster, key=lambda p: p[1]))
            cluster = []
    if cluster:
        peaks.append(max(cluster, key=lambda p: p[1]))
    return sorted(peaks, key=lambda p: -p[1])


class SondeDecoder:
    """Scan 400-406 MHz, lock a carrier, decode RS41 frames."""

    def __init__(self, bin_dir=None):
        self.bin_dir = bin_dir or BIN_DIR
        self.frames = []
        self.count = 0
        self.carriers = 0
        self.started_at = 0.0
        self.error = ""
        self.gain_db = 40.2
        self.locked_freq_hz = None
        self.level_dbfs = None
        self.last_scan = []          # [(freq_hz, db)]
        self.calibrator = Rs41Calibrator()
        self.logger = DecoderLogger("sonde")
        self._stop = threading.Event()
        self._thread = None
        self._rtl = None
        self._helper = None
        self._tail = None

    def _bin(self, name):
        return os.path.join(self.bin_dir, name)

    def available(self):
        return all(os.path.isfile(self._bin(n))
                   and os.access(self._bin(n), os.X_OK)
                   for n in ("rtl_sdr", "bricksdr_sonde"))

    @property
    def elapsed(self):
        return int(time.time() - self.started_at) if self.started_at else 0

    def start(self, gain_db=40.2, freq_hz=None):
        """freq_hz=None scans 400-406 MHz with rtl_power and
        locks the strongest carrier; a fixed freq skips scanning
        (rtl_power not needed then)."""
        self.stop()
        self.gain_db = gain_db
        self.frames, self.count, self.carriers = [], 0, 0
        self.locked_freq_hz = freq_hz
        self.calibrator = Rs41Calibrator()
        if not self.available():
            self.error = "rtl_sdr / bricksdr_sonde binary missing in bin/"
            return False
        if freq_hz is None and not os.access(
                self._bin("rtl_power"), os.X_OK):
            self.error = "rtl_power missing in bin/ (needed to scan)"
            return False
        self.error = ""
        self._stop.clear()
        self.logger.start()
        self.started_at = time.time()
        self._thread = threading.Thread(
            target=self._manager, args=(freq_hz,), daemon=True)
        self._thread.start()
        return True

    def poll_error(self):
        return self.error

    def stop(self):
        self._stop.set()
        kill_tree(self._helper)
        kill_tree(self._rtl)
        self._helper = self._rtl = None
        if self._thread is not None and self._thread.is_alive() \
                and threading.current_thread() is not self._thread:
            self._thread.join(timeout=2)
        self._thread = None
        self.logger.close()

    # -- internals -------------------------------------------------
    def _emit(self, frame, log=True):
        frame.setdefault("when", datetime.now().strftime("%H:%M:%S"))
        self.frames.append(frame)
        del self.frames[:-100]
        if log:
            rec = {k: v for k, v in frame.items()
                   if k not in ("cal_bytes", "meas")}
            self.logger.log(rec)

    def _scan(self):
        cmd = [self._bin("rtl_power"), "-f", "400M:406M:5k",
               "-g", str(self.gain_db), "-i", "1", "-1", "-"]
        try:
            proc = spawn(cmd, stdout=subprocess.PIPE,
                         stderr=subprocess.PIPE, env=tool_env())
            self._rtl = proc
            out, _err = proc.communicate(timeout=30)
        except (OSError, subprocess.TimeoutExpired) as e:
            self.error = "rtl_power scan failed: %s" % e
            kill_tree(self._rtl)
            return []
        finally:
            self._rtl = None
        peaks = find_peaks(parse_rtl_power_csv(
            out.decode("utf-8", "replace")))
        self.last_scan = peaks
        return peaks

    def _listen(self, freq_hz, dwell_s):
        """Run rtl_sdr+helper on freq; returns True if an RS41
        frame was decoded (caller then stays locked)."""
        rtl_cmd = [self._bin("rtl_sdr"), "-f", str(int(freq_hz)),
                   "-s", str(SAMPLE_RATE), "-g", str(self.gain_db),
                   "-b", str(rtl_block_size(SAMPLE_RATE)), "-"]
        got_frame = False
        carrier_seen = False
        deadline = time.time() + dwell_s
        try:
            self._rtl = spawn(rtl_cmd, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, env=tool_env())
            self._helper = spawn([self._bin("bricksdr_sonde")],
                                 stdin=self._rtl.stdout,
                                 stdout=subprocess.PIPE,
                                 stderr=subprocess.PIPE, env=tool_env())
            self._rtl.stdout.close()
            self._tail = TailReader(self._rtl.stderr)
            self.locked_freq_hz = int(freq_hz)
            for raw in self._helper.stdout:
                if self._stop.is_set():
                    break
                if not got_frame and time.time() > deadline:
                    break
                line = raw.decode("utf-8", "replace").strip()
                if not line.startswith("{"):
                    continue
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue
                if ev.get("event") == "level":
                    self.level_dbfs = ev.get("level_dbfs")
                    if ev.get("carrier"):
                        carrier_seen = True
                    continue
                if ev.get("event") != "frame":
                    continue
                try:
                    data = bytes.fromhex(ev.get("hex", ""))
                except ValueError:
                    continue
                parsed = self.calibrator.add(parse_frame(data))
                if not parsed["header_ok"]:
                    continue
                got_frame = True
                deadline = time.time() + 30.0   # stay while it talks
                parsed.update({
                    "freq_hz": int(freq_hz),
                    "level_dbfs": ev.get("level_dbfs"),
                    "corr": ev.get("corr"),
                    "cal_collected": self.calibrator.collected})
                parsed.pop("cal_bytes", None)
                if parsed["blocks_ok"]:
                    self.count += 1
                self._emit(parsed)
        except OSError as e:
            self.error = str(e)
        finally:
            kill_tree(self._helper)
            kill_tree(self._rtl)
            self._helper = self._rtl = None
        if carrier_seen and not got_frame and not self._stop.is_set():
            self.carriers += 1
            self._emit({
                "type": "carrier", "title": "carrier %.4f MHz"
                % (freq_hz / 1e6),
                "detail": "signal in sonde band, no RS41 frame "
                          "(other sonde type or too weak)",
                "freq_hz": int(freq_hz),
                "level_dbfs": self.level_dbfs, "lat": None,
                "lon": None})
        return got_frame

    def _manager(self, fixed_freq_hz):
        while not self._stop.is_set():
            if fixed_freq_hz:
                self._listen(fixed_freq_hz, 30.0)
                if not self._stop.is_set():
                    self._stop.wait(RESCAN_PAUSE_S)
                continue
            peaks = self._scan()
            if self._stop.is_set():
                break
            if not peaks:
                self._emit({"type": "scan", "title": "scan 400-406 MHz",
                            "detail": "no carrier above noise",
                            "freq_hz": None, "lat": None, "lon": None},
                           log=False)
                self._stop.wait(RESCAN_PAUSE_S)
                continue
            self._emit({"type": "scan", "title": "scan 400-406 MHz",
                        "detail": "%d carrier(s): %s" % (
                            len(peaks), ", ".join(
                                "%.3f" % (f / 1e6) for f, _d in peaks[:5])),
                        "freq_hz": int(peaks[0][0]),
                        "lat": None, "lon": None}, log=False)
            for freq, _db in peaks[:4]:
                if self._stop.is_set():
                    break
                if self._listen(freq, DWELL_S):
                    break        # was locked; rescan when it ends
