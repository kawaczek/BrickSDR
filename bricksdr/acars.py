# -*- coding: utf-8 -*-
"""BrickSDR — VHF ACARS decoder (staging).

Classic ACARS is 2400-baud MSK (1200/2400 Hz tones) amplitude
modulated onto VHF airband carriers.  Frequencies, verified
2026-12-22 against Airframes/UDXF/SigidWiki lists: Europe
(SITA) 131.725 MHz primary, 131.525 secondary, 131.825 and
131.850 additional; 131.550 is the worldwide/ARINC primary
(mainly Americas, kept because it costs one more channelizer
tap set and aircraft do show up there).  All five fit in one
960 kS/s capture centred on 131.6875 MHz.

The DSP lives in the C helper bin/bricksdr_ais_acars (mode
"acars"): channelize, AM envelope, sliding Goertzel tone
detection, differential bit recovery, + * SYN SYN SOH sync
hunt, BCS gate; one JSON line per block with the raw bytes
(mode character .. DEL suffix, parity bits included).  Here we
run that pipeline and parse the block (ARINC 618): mode,
aircraft address, ack, label, block id, and for downlinks
(block id is a digit) the message sequence number + flight id
prefix of the text.  Parity and the BCS (CRC-16/KERMIT over
mode..suffix including parity bits) are re-checked here, so
crc_ok in the frame dict is this parser's verdict, not just
the helper's.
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

ACARS_CENTER = 131_687_500
ACARS_RATE = 960_000
# Europe first (131.725 primary), then the world primary.
ACARS_FREQS = [131_525_000, 131_550_000, 131_725_000,
               131_825_000, 131_850_000]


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


def bcs_crc(data):
    """ACARS block check sequence: CRC-16/KERMIT (reflected
    poly 0x1021, init 0, no final XOR).  Check value for
    b"123456789" is 0x2189."""
    crc = 0
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = (crc >> 1) ^ 0x8408 if crc & 1 else crc >> 1
    return crc


def _clean(raw):
    """Raw block bytes -> text with parity stripped; non-printable
    becomes '.' so the UI never sees control glyphs."""
    return "".join(chr(b & 0x7F) if 0x20 <= (b & 0x7F) < 0x7F
                   else "." for b in raw)


def parse_block(data):
    """Raw ACARS block bytes (mode .. DEL, parity included)
    -> frame dict.  Never raises; crc_ok/parity_errors say how
    much to trust the fields."""
    out = {"mode": "", "address": "", "ack": "", "label": "",
           "block_id": "", "downlink": False, "msn": "",
           "flight_id": "", "text": "", "raw_text": "",
           "suffix": "", "parity_errors": 0, "crc_ok": False,
           "title": "ACARS", "detail": ""}
    if len(data) < 16:
        return out
    # suffix = first ETX/ETB at or after the block-id position
    suffix = None
    for i in range(12, len(data)):
        if (data[i] & 0x7F) in (0x03, 0x17):
            suffix = i
            break
    if suffix is None or suffix + 3 >= len(data):
        suffix = len(data) - 4
        if suffix < 12:
            return out
    out["parity_errors"] = sum(
        1 for b in data[:suffix + 1] if bin(b).count("1") % 2 == 0)
    crc = bcs_crc(data[:suffix + 1])
    out["crc_ok"] = (data[suffix + 1] == (crc & 0xFF)
                     and data[suffix + 2] == (crc >> 8))
    out["suffix"] = "ETB" if (data[suffix] & 0x7F) == 0x17 else "ETX"
    out["mode"] = _clean(data[0:1])
    out["address"] = _clean(data[1:8]).strip(". ")
    ack = data[8] & 0x7F
    out["ack"] = {0x06: "ACK", 0x15: "NAK"}.get(ack, _clean(data[8:9]))
    out["label"] = _clean(data[9:11])
    out["block_id"] = _clean(data[11:12])
    # downlink (air -> ground): block id is a digit and the text
    # starts with message sequence number (4) + flight id (6);
    # uplink block ids are letters and the text is bare.
    out["downlink"] = out["block_id"].isdigit()
    text_raw = data[12:suffix]
    if text_raw and (text_raw[0] & 0x7F) == 0x02:      # STX
        text_raw = text_raw[1:]
    out["raw_text"] = _clean(text_raw)
    text = out["raw_text"]
    if out["downlink"] and len(text) >= 10:
        out["msn"] = text[:4].strip()
        out["flight_id"] = text[4:10].strip()
        text = text[10:]
    out["text"] = text.strip()
    title = out["flight_id"] or out["address"] or "ACARS"
    if out["label"]:
        title += "  [%s]" % out["label"]
    out["title"] = title
    detail = out["text"] or "(no text)"
    if out["address"] and out["flight_id"]:
        detail = "%s  %s" % (out["address"], detail)
    if not out["crc_ok"]:
        detail += "  [BCS FAIL]"
    out["detail"] = detail
    return out


class AcarsDecoder:
    """rtl_sdr -> bricksdr_ais_acars acars -> frame list.
    Interface matches MeshcoreDecoder."""

    def __init__(self):
        self.rtl = None
        self.helper = None
        self.thread = None
        self.frames = []         # newest last, dicts for the UI
        self.count = 0           # BCS-ok blocks
        self.crc_fail = 0
        self.started_at = 0.0
        self.error = ""
        self.tail = None
        self.gain_db = 40.2
        self.logger = DecoderLogger("acars")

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
                   "-f", str(ACARS_CENTER), "-s", str(ACARS_RATE),
                   "-g", str(gain_db),
                   "-b", str(rtl_block_size(ACARS_RATE)), "-"]
        try:
            self.rtl = spawn(rtl_cmd, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, env=tool_env())
            self.helper = spawn(
                [helper_path(), "acars"],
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
        frame = parse_block(data)
        frame.update({
            "when": datetime.now().strftime("%H:%M:%S"),
            "freq_hz": ev.get("freq_hz", ACARS_CENTER),
            "level_dbfs": ev.get("level_dbfs"),
            "snr_db": ev.get("snr_db"),
            "hex": ev.get("hex", ""),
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
