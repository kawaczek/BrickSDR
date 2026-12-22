# -*- coding: utf-8 -*-
"""BrickSDR — AIS decoder (161.975 / 162.025 MHz, staging).

Ships broadcast AIS on two VHF channels; Gorzów is inland, so
expect river traffic on the Warta/Odra and coastal traffic only
with a good antenna and tropo luck.  The DSP lives in the C
helper bin/bricksdr_ais_acars (mode "ais"): rtl_sdr centred on
162.000 MHz at 288 kS/s feeds it uint8 IQ, it channelizes both
25 kHz channels, FM-demodulates the 9600-baud GMSK, undoes
NRZI, de-stuffs HDLC and checks the FCS, and prints one JSON
line per frame with the payload bits packed MSB first.  Here we
run that pipeline and parse the AIS message bit fields
(ITU-R M.1371): types 1/2/3 and 18/19 position reports, type 5
static/voyage data (name, IMO, callsign, destination), type 24
class-B static data (name), everything else as type + MMSI.

The pure parsing (parse_payload / parse_nmea / AisReassembler)
does not import pygame and is tested locally on the classic
gpsd AIVDM example sentences.  Vessel names learned from
type 5/24/19 are remembered per MMSI so position frames can
show the name instead of a bare number.
"""
import json
import os
import subprocess
import threading
import time
from datetime import datetime

try:                       # integrated into the bricksdr package
    from .config import BIN_DIR, rtl_block_size, tool_env
    from .decoderlog import DecoderLogger
    from .procs import TailReader, kill_tree, spawn
except ImportError:        # staging: package lives one level up
    from bricksdr.config import BIN_DIR, rtl_block_size, tool_env
    from bricksdr.decoderlog import DecoderLogger
    from bricksdr.procs import TailReader, kill_tree, spawn

AIS_CENTER = 162_000_000
AIS_RATE = 288_000         # both channels, 6x decimation to 48k
AIS_CHANNELS = {"A": 161_975_000, "B": 162_025_000}

# AIS 6-bit text charset (ITU-R M.1371 table 44)
_TEXT6 = ("@ABCDEFGHIJKLMNOPQRSTUVWXYZ[\\]^_"
          " !\"#$%&'()*+,-./0123456789:;<=>?")
_NAV_STATUS = {0: "under way (engine)", 1: "at anchor",
               2: "not under command", 3: "restricted manoeuvrability",
               4: "constrained by draught", 5: "moored",
               6: "aground", 7: "fishing", 8: "under way (sailing)",
               15: "undefined"}


def helper_path():
    """bricksdr_ais_acars binary: env override, app bin/, or the
    staging native/ folder next to this module (dev/tests)."""
    env = os.environ.get("BRICKSDR_AIS_ACARS_BIN")
    if env:
        return env
    cand = os.path.join(BIN_DIR, "bricksdr_ais_acars")
    if os.path.isfile(cand):
        return cand
    staging = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                           "native", "bricksdr_ais_acars")
    return staging if os.path.isfile(staging) else cand


class _Bits:
    """MSB-first bit reader over packed payload bytes."""

    def __init__(self, data, nbits=None):
        self.data = data
        self.nbits = len(data) * 8 if nbits is None else nbits
        self.pos = 0

    def u(self, n):
        val = 0
        for _ in range(n):
            bit = 0
            if self.pos < self.nbits and self.pos // 8 < len(self.data):
                bit = (self.data[self.pos // 8]
                       >> (7 - self.pos % 8)) & 1
            val = (val << 1) | bit
            self.pos += 1
        return val

    def s(self, n):
        val = self.u(n)
        return val - (1 << n) if val >> (n - 1) else val

    def text(self, chars):
        out = "".join(_TEXT6[self.u(6)] for _ in range(chars))
        return out.split("@")[0].strip()


def _latlon(bits):
    """28-bit lon / 27-bit lat, 1/10000 arc-min; None when the
    AIS "not available" sentinels (181/91 degrees) show up."""
    lon = bits.s(28) / 600000.0
    lat = bits.s(27) / 600000.0
    if abs(lat) > 90.0:
        lat = None
    if abs(lon) > 180.0:
        lon = None
    return lat, lon


def _sog_cog(bits):
    sog = bits.u(10)
    bits.u(1)                          # position accuracy
    lat, lon = _latlon(bits)
    cog = bits.u(12)
    heading = bits.u(9)
    return {
        "sog_kt": None if sog >= 1023 else sog / 10.0,
        "lat": lat, "lon": lon,
        "cog_deg": None if cog >= 3600 else cog / 10.0,
        "heading_deg": None if heading >= 511 else heading,
    }


def parse_payload(data, nbits=None):
    """AIS payload bytes (MSB-first packing) -> frame dict.

    Always returns a dict with msg_type/mmsi/title/detail; lat
    and lon are None when the message carries no position.
    Never raises on short/garbled payloads."""
    out = {"msg_type": 0, "mmsi": 0, "name": "", "lat": None,
           "lon": None, "sog_kt": None, "cog_deg": None,
           "heading_deg": None, "title": "AIS", "detail": ""}
    if not data:
        return out
    bits = _Bits(data, nbits)
    msg_type = bits.u(6)
    bits.u(2)                          # repeat indicator
    mmsi = bits.u(30)
    out["msg_type"] = msg_type
    out["mmsi"] = mmsi
    title = "MMSI %d" % mmsi
    detail = "type %d" % msg_type
    try:
        if msg_type in (1, 2, 3):
            nav = bits.u(4)
            bits.s(8)                  # rate of turn
            out.update(_sog_cog(bits))
            out["nav_status"] = _NAV_STATUS.get(nav, "status %d" % nav)
            detail = out["nav_status"]
        elif msg_type == 5:
            bits.u(2)                  # AIS version
            imo = bits.u(30)
            callsign = bits.text(7)
            name = bits.text(20)
            ship_type = bits.u(8)
            dim_bow, dim_stern = bits.u(9), bits.u(9)
            dim_port, dim_star = bits.u(6), bits.u(6)
            bits.u(4)                  # EPFD type
            eta = (bits.u(4), bits.u(5), bits.u(5), bits.u(6))
            draught = bits.u(8) / 10.0
            destination = bits.text(20)
            out.update({"name": name, "imo": imo or None,
                        "callsign": callsign, "ship_type": ship_type,
                        "length_m": dim_bow + dim_stern,
                        "beam_m": dim_port + dim_star,
                        "eta": eta, "draught_m": draught or None,
                        "destination": destination})
            title = name or title
            bits_txt = [b for b in (
                "IMO %d" % imo if imo else "",
                callsign,
                "-> %s" % destination if destination else "") if b]
            detail = "  ".join(bits_txt) or "static data"
        elif msg_type == 18:
            bits.u(8)                  # reserved
            out.update(_sog_cog(bits))
            detail = "class B position"
        elif msg_type == 19:
            bits.u(8)                  # reserved
            out.update(_sog_cog(bits))
            bits.u(6)                  # timestamp
            bits.u(4)                  # reserved
            name = bits.text(20)
            out["name"] = name
            out["ship_type"] = bits.u(8)
            title = name or title
            detail = "class B position"
        elif msg_type == 24:
            part = bits.u(2)
            out["part"] = part
            if part == 0:
                name = bits.text(20)
                out["name"] = name
                title = name or title
                detail = "class B name"
            else:
                out["ship_type"] = bits.u(8)
                out["vendor"] = bits.text(7)
                callsign = bits.text(7)
                out["callsign"] = callsign
                detail = "class B static  %s" % callsign
    except Exception:
        pass                           # truncated: keep what we have
    if out["lat"] is not None and out["lon"] is not None:
        pos = "%.5f, %.5f" % (out["lat"], out["lon"])
        speed = ""
        if out["sog_kt"] is not None:
            speed = "  %.1f kt" % out["sog_kt"]
            if out["cog_deg"] is not None:
                speed += " / %03.0f°" % out["cog_deg"]
        detail = "%s  %s%s" % (detail, pos, speed)
    out["title"] = title
    out["detail"] = detail
    return out


def _unarmour(payload, fill_bits):
    """NMEA 6-bit armour -> (bytes, nbits)."""
    acc, nbits = 0, 0
    out = bytearray()
    for ch in payload:
        val = ord(ch) - 48
        if val > 40:
            val -= 8
        acc = (acc << 6) | (val & 0x3F)
        nbits += 6
        while nbits >= 8:
            nbits -= 8
            out.append((acc >> nbits) & 0xFF)
    total = len(payload) * 6 - fill_bits
    return bytes(out), total


def payload_to_nmea(data, nbits, channel="A"):
    """Payload bytes -> !AIVDM sentence(s) for the log/detail.
    Single sentence; long payloads (type 5) exceed the 82-char
    NMEA limit, which is fine for a log line but noted by the
    caller if it ever feeds a real NMEA consumer."""
    fill = (6 - nbits % 6) % 6
    acc, have, chars = 0, 0, []
    for i in range(nbits + fill):
        bit = 0
        if i < nbits:
            bit = (data[i // 8] >> (7 - i % 8)) & 1
        acc = (acc << 1) | bit
        have += 1
        if have == 6:
            val = acc + 48
            if val > 87:
                val += 8
            chars.append(chr(val))
            acc, have = 0, 0
    body = "AIVDM,1,1,,%s,%s,%d" % (channel, "".join(chars), fill)
    csum = 0
    for ch in body:
        csum ^= ord(ch)
    return "!%s*%02X" % (body, csum)


class AisReassembler:
    """Feed !AIVDM/!AIVDO sentences (e.g. from rtl_ais, if that
    ever replaces the helper); returns a parse_payload dict
    when a (possibly multi-fragment) message completes."""

    def __init__(self):
        self._frag = {}

    def feed(self, sentence):
        sentence = sentence.strip()
        if not sentence.startswith("!") or "*" not in sentence:
            return None
        body, _, csum = sentence[1:].partition("*")
        calc = 0
        for ch in body:
            calc ^= ord(ch)
        try:
            if calc != int(csum[:2], 16):
                return None
        except ValueError:
            return None
        fields = body.split(",")
        if len(fields) < 7 or fields[0] not in (
                "AIVDM", "AIVDO", "BSVDM", "B1VDM", "B2VDM"):
            return None
        try:
            count, num = int(fields[1]), int(fields[2])
            fill = int(fields[6] or 0)
        except ValueError:
            return None
        channel = fields[4] or "A"
        payload = fields[5]
        if count == 1:
            data, nbits = _unarmour(payload, fill)
            frame = parse_payload(data, nbits)
            frame["channel"] = channel
            frame["freq_hz"] = AIS_CHANNELS.get(channel, AIS_CENTER)
            return frame
        key = (fields[3], channel)
        parts = self._frag.setdefault(key, {})
        parts[num] = (payload, fill)
        if len(parts) < count:
            return None
        del self._frag[key]
        joined = "".join(parts[i][0] for i in sorted(parts))
        data, nbits = _unarmour(joined, parts[count][1])
        frame = parse_payload(data, nbits)
        frame["channel"] = channel
        frame["freq_hz"] = AIS_CHANNELS.get(channel, AIS_CENTER)
        return frame


class AisDecoder:
    """rtl_sdr -> bricksdr_ais_acars ais -> frame list.
    Interface matches MeshcoreDecoder."""

    def __init__(self):
        self.rtl = None
        self.helper = None
        self.thread = None
        self.frames = []         # newest last, dicts for the UI
        self.count = 0           # FCS-ok frames
        self.crc_fail = 0
        self.started_at = 0.0
        self.error = ""
        self.tail = None
        self.gain_db = 40.2
        self.vessels = {}        # mmsi -> last known name
        self.logger = DecoderLogger("ais")

    @staticmethod
    def available():
        path = helper_path()
        return os.path.isfile(path) and os.access(path, os.X_OK)

    @property
    def elapsed(self):
        return int(time.time() - self.started_at) if self.started_at else 0

    def start(self, gain_db=40.2):
        self.stop()
        self.gain_db = gain_db
        self.frames = []
        self.count = 0
        self.crc_fail = 0
        if not self.available():
            self.error = "bricksdr_ais_acars binary missing in bin/"
            return False
        rtl_cmd = [os.path.join(BIN_DIR, "rtl_sdr"),
                   "-f", str(AIS_CENTER), "-s", str(AIS_RATE),
                   "-g", str(gain_db),
                   "-b", str(rtl_block_size(AIS_RATE)), "-"]
        try:
            self.rtl = spawn(rtl_cmd, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, env=tool_env())
            self.helper = spawn(
                [helper_path(), "ais"],
                stdin=self.rtl.stdout, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, env=tool_env())
        except OSError as e:
            self.error = str(e)
            self.stop()
            return False
        self.rtl.stdout.close()     # helper owns the read end now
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
                           (self.helper, "bricksdr_ais_acars")):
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

    def feed_event(self, ev):
        """One helper JSON event -> frame dict (or None).
        Split out of the reader thread for synthetic tests."""
        if ev.get("event") != "frame":
            return None
        try:
            data = bytes.fromhex(ev.get("hex", ""))
        except ValueError:
            return None
        frame = parse_payload(data, ev.get("nbits"))
        if frame["name"]:
            self.vessels[frame["mmsi"]] = frame["name"]
        elif frame["mmsi"] in self.vessels:
            frame["name"] = self.vessels[frame["mmsi"]]
            if frame["title"].startswith("MMSI "):
                frame["title"] = frame["name"]
        frame.update({
            "when": datetime.now().strftime("%H:%M:%S"),
            "channel": ev.get("channel", ""),
            "freq_hz": ev.get("freq_hz", AIS_CENTER),
            "crc_ok": bool(ev.get("crc_ok")),
            "fcs_variant": ev.get("fcs_variant", ""),
            "nbits": ev.get("nbits"),
            "level_dbfs": ev.get("level_dbfs"),
            "snr_db": ev.get("snr_db"),
            "hex": ev.get("hex", ""),
            "nmea": payload_to_nmea(data, ev.get("nbits") or
                                    len(data) * 8,
                                    ev.get("channel") or "A"),
        })
        self.frames.append(frame)
        del self.frames[:-100]
        self.logger.log(frame)
        if frame["crc_ok"]:
            self.count += 1
        else:
            self.crc_fail += 1
        return frame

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
                self.feed_event(ev)
        except Exception:
            pass
