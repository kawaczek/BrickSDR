# -*- coding: utf-8 -*-
"""BrickSDR — APRS decoder (144.800 MHz in Europe, AX.25/Bell 202).

The DSP lives in the C helper bin/bricksdr_afsk (mode "aprs"):
rtl_sdr at 250 kS/s feeds it uint8 IQ, it FM-demodulates,
correlates the 1200/2200 Hz tones, recovers HDLC frames and
checks the AX.25 FCS, printing one JSON line per frame.  Here
we run that pipeline and parse AX.25 addresses plus the APRS
info field: position (uncompressed and compressed), messages,
status, objects/items, telemetry and weather where simple.

APRS is amateur radio traffic, transmitted in the clear for
anyone to receive — unlike POCSAG paging, no privacy caveat.
"""
import json
import os
import re
import subprocess
import threading
import time
from datetime import datetime

try:                                    # integrated: bricksdr/aprs.py
    from .config import BIN_DIR, rtl_block_size, tool_env
    from .decoderlog import DecoderLogger
    from .procs import TailReader, kill_tree, spawn
except ImportError:                     # staging: repo root on path
    import sys
    sys.path.insert(0, os.path.dirname(os.path.dirname(
        os.path.dirname(os.path.abspath(__file__)))))
    from bricksdr.config import BIN_DIR, rtl_block_size, tool_env
    from bricksdr.decoderlog import DecoderLogger
    from bricksdr.procs import TailReader, kill_tree, spawn

APRS_FREQ = 144_800_000         # Europe; 144.390 MHz in North America
APRS_RATE = 250_000
HELPER = os.environ.get("BRICKSDR_AFSK_BIN",
                        os.path.join(BIN_DIR, "bricksdr_afsk"))


def _callsign(raw):
    """7-byte AX.25 address field -> (callsign-ssid, repeated)."""
    call = "".join(chr(b >> 1) for b in raw[:6]).strip()
    ssid = (raw[6] >> 1) & 0x0F
    repeated = bool(raw[6] & 0x80)      # H bit: digipeated
    if ssid:
        call += "-%d" % ssid
    return call, repeated


def parse_ax25(data):
    """AX.25 UI frame bytes (no FCS) -> dict or None. Never raises
    on short/garbled input: returns None instead."""
    if len(data) < 16:
        return None
    addrs = []
    pos = 0
    while pos + 7 <= len(data):
        call, repeated = _callsign(data[pos:pos + 7])
        addrs.append((call, repeated))
        last = data[pos + 6] & 0x01
        pos += 7
        if last:
            break
        if len(addrs) > 10:             # dst+src+8 digis max
            return None
    else:
        return None
    if len(addrs) < 2 or pos + 2 > len(data):
        return None
    control, pid = data[pos], data[pos + 1]
    info = data[pos + 2:].decode("utf-8", "replace")
    dst, src = addrs[0][0], addrs[1][0]
    path = [c + ("*" if rep else "") for c, rep in addrs[2:]]
    tnc2 = "%s>%s" % (src, dst)
    if path:
        tnc2 += "," + ",".join(path)
    tnc2 += ":" + info
    out = {"src": src, "dst": dst, "path": path, "control": control,
           "pid": pid, "info": info, "raw": tnc2, "lat": None,
           "lon": None, "symbol": "", "comment": "", "kind": "data",
           "title": src, "detail": info[:60]}
    _parse_info(out)
    return out


_POS_RE = re.compile(
    r"^(\d{2})(\d{2}\.\d{2})([NS])(.)(\d{3})(\d{2}\.\d{2})([EW])(.)(.*)$",
    re.S)
_CSE_RE = re.compile(r"^(\d{3})/(\d{3})(.*)$", re.S)
_ALT_RE = re.compile(r"/A=(-?\d{6})")
_WX_RE = re.compile(
    r"(?:(\d{3})/(\d{3}))?g(\d{3})t(-?\d{3})r(\d{3})p(\d{3})P(\d{3})"
    r"h(\d{2})b(\d{5})")


def _parse_position(out, rest):
    """Uncompressed position body after the data-type char (and
    optional timestamp).  Fills lat/lon/symbol/comment."""
    m = _POS_RE.match(rest)
    if not m:
        return False
    lat = int(m.group(1)) + float(m.group(2)) / 60.0
    if m.group(3) == "S":
        lat = -lat
    lon = int(m.group(5)) + float(m.group(6)) / 60.0
    if m.group(7) == "W":
        lon = -lon
    out["lat"], out["lon"] = round(lat, 5), round(lon, 5)
    out["symbol"] = m.group(4) + m.group(8)
    comment = m.group(9)
    wx_first = _WX_RE.search(comment)
    cse = None if wx_first else _CSE_RE.match(comment)
    if cse and cse.group(1) != "000" or (cse and cse.group(2) != "000"):
        out["course_deg"] = int(cse.group(1))
        out["speed_kn"] = int(cse.group(2))
        comment = cse.group(3)
    alt = _ALT_RE.search(comment)
    if alt:
        out["altitude_ft"] = int(alt.group(1))
    wx = _WX_RE.search(comment)
    if wx:
        out["kind"] = "weather"
        out["weather"] = {
            "wind_dir_deg": int(wx.group(1)) if wx.group(1) else None,
            "wind_mph": int(wx.group(2)) if wx.group(2) else None,
            "gust_mph": int(wx.group(3)),
            "temp_f": int(wx.group(4)),
            "rain_1h_hundredths_in": int(wx.group(5)),
            "humidity_pct": int(wx.group(8)) or 100,
            "pressure_hpa": int(wx.group(9)) / 10.0,
        }
    out["comment"] = comment.strip()
    return True


def _parse_compressed(out, rest):
    """Compressed position: symtable + 4+4 base-91 chars + symbol."""
    if len(rest) < 13:
        return False
    def b91(s):
        v = 0
        for ch in s:
            v = v * 91 + (ord(ch) - 33)
        return v
    try:
        lat = 90.0 - b91(rest[1:5]) / 380926.0
        lon = -180.0 + b91(rest[5:9]) / 190463.0
    except Exception:
        return False
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        return False
    out["lat"], out["lon"] = round(lat, 5), round(lon, 5)
    out["symbol"] = rest[0] + rest[9]
    out["comment"] = rest[13:].strip()
    return True


def _parse_info(out):
    info = out["info"]
    if not info:
        return
    kind = info[0]
    body = info[1:]
    if kind in "!=/@":                  # position (/@ = with time)
        if kind in "@/":
            body = body[7:]             # DDHHMMz or HHMMSSh
        out["kind"] = "position"
        if not _parse_position(out, body):
            _parse_compressed(out, body)
    elif kind == ":":                   # message / bulletin / ack
        out["kind"] = "message"
        if len(body) >= 10 and body[9] == ":":
            out["msg_to"] = body[:9].strip()
            text = body[10:]
            m = re.search(r"\{(\w+)$", text)
            if m:
                out["msg_id"] = m.group(1)
                text = text[:m.start()]
            out["msg_text"] = text
            out["comment"] = text
    elif kind == ">":                   # status
        out["kind"] = "status"
        out["comment"] = body.strip()
    elif kind == ";":                   # object
        out["kind"] = "object"
        out["object_name"] = body[:9].strip()
        rest = body[10:]                # * / _ + timestamp
        if rest[:1] in "*_":
            rest = rest[8:]
        _parse_position(out, rest) or _parse_compressed(out, rest)
    elif kind == ")":                   # item
        out["kind"] = "item"
        m = re.match(r"^(.{3,9})[!_](.*)$", body, re.S)
        if m:
            out["object_name"] = m.group(1)
            _parse_position(out, m.group(2)) or \
                _parse_compressed(out, m.group(2))
    elif kind == "T":                   # telemetry T#seq,a1..a5,dig
        out["kind"] = "telemetry"
        m = re.match(r"^#(\d+),([\d.,-]+)", body)
        if m:
            out["telemetry"] = {
                "seq": int(m.group(1)),
                # 5 analog values, then 8 digital bits
                "analog": [float(x) for x in
                           m.group(2).split(",")[:5]
                           if x not in ("", "-")],
            }
            out["comment"] = body
    elif kind == "_":                   # positionless weather
        out["kind"] = "weather"
        wx = _WX_RE.search(body)
        if wx:
            out["weather"] = {"temp_f": int(wx.group(4)),
                              "humidity_pct": int(wx.group(8)) or 100,
                              "pressure_hpa": int(wx.group(9)) / 10.0}
        out["comment"] = body.strip()
    elif kind in "`'":                  # Mic-E: position in dst field
        out["kind"] = "mic-e"
        out["comment"] = "Mic-E (position not decoded)"
    # title/detail for the UI list
    bits = []
    if out.get("msg_to"):
        bits.append("-> %s: %s" % (out["msg_to"], out["msg_text"]))
    elif out["lat"] is not None:
        bits.append("%.5f, %.5f" % (out["lat"], out["lon"]))
        if out["comment"]:
            bits.append(out["comment"][:40])
    elif out["comment"]:
        bits.append(out["comment"][:60])
    if out["path"]:
        bits.append("via " + ",".join(out["path"]))
    out["detail"] = "  ".join(bits) or info[:60]
    out["title"] = out["src"]


class AprsDecoder:
    """rtl_sdr -> bricksdr_afsk aprs pipeline -> frame list.
    Same interface as MeshcoreDecoder."""

    def __init__(self):
        self.rtl = None
        self.helper = None
        self.thread = None
        self.frames = []         # newest last, dicts for the UI
        self.count = 0
        self.started_at = 0.0
        self.error = ""
        self.tail = None
        self.gain_db = 40.2
        self.freq_hz = APRS_FREQ
        self.logger = DecoderLogger("aprs")

    @staticmethod
    def available():
        return os.path.isfile(HELPER) and os.access(HELPER, os.X_OK)

    @property
    def elapsed(self):
        return int(time.time() - self.started_at) if self.started_at else 0

    def start(self, gain_db=40.2, freq_hz=APRS_FREQ):
        self.stop()
        self.gain_db = gain_db
        self.freq_hz = freq_hz
        self.frames = []
        self.count = 0
        if not self.available():
            self.error = "bricksdr_afsk binary missing in bin/"
            return False
        rtl_cmd = [os.path.join(BIN_DIR, "rtl_sdr"),
                   "-f", str(freq_hz), "-s", str(APRS_RATE),
                   "-g", str(gain_db),
                   "-b", str(rtl_block_size(APRS_RATE)), "-"]
        try:
            self.rtl = spawn(rtl_cmd, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, env=tool_env())
            self.helper = spawn([HELPER, "aprs"],
                                stdin=self.rtl.stdout,
                                stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, env=tool_env())
        except OSError as e:
            self.error = str(e)
            self.stop()
            return False
        self.rtl.stdout.close()
        self.tail = TailReader(self.rtl.stderr)
        self.error = ""
        self.logger.start()
        self.started_at = time.time()
        self.thread = threading.Thread(target=self._reader, daemon=True)
        self.thread.start()
        return True

    def poll_error(self):
        if self.error:
            return self.error
        for proc, name in ((self.rtl, "rtl_sdr"),
                           (self.helper, "bricksdr_afsk")):
            if proc is not None and proc.poll() is not None:
                detail = self.tail.text() if self.tail else ""
                self.error = ("%s exited (code %s) — dongle in use "
                              "or unplugged.%s"
                              % (name, proc.returncode,
                                 (" " + detail) if detail else ""))
                break
        return self.error

    def stop(self):
        helper, self.helper = self.helper, None
        rtl, self.rtl = self.rtl, None
        kill_tree(helper)
        kill_tree(rtl)
        self.logger.close()
        if self.thread is not None and self.thread.is_alive():
            self.thread.join(timeout=1)
        self.thread = None

    def _reader(self):
        proc = self.helper
        try:
            for raw in proc.stdout:
                line = raw.decode("utf-8", "replace").strip()
                if not line.startswith("{"):
                    continue
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue
                if ev.get("event") != "frame":
                    continue
                try:
                    data = bytes.fromhex(ev.get("hex", ""))
                except ValueError:
                    continue
                frame = parse_ax25(data)
                if frame is None:
                    continue
                frame.update({
                    "when": datetime.now().strftime("%H:%M:%S"),
                    "freq_hz": self.freq_hz,
                    "len": ev.get("len", len(data)),
                    "level_dbfs": ev.get("level_dbfs"),
                    "cfo_hz": ev.get("cfo_hz"),
                    "hex": ev.get("hex", ""),
                })
                self.frames.append(frame)
                del self.frames[:-100]
                self.logger.log(frame)
                self.count += 1
        except Exception:
            pass
