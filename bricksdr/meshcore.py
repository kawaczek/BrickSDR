# -*- coding: utf-8 -*-
"""BrickSDR — MeshCore decoder (LoRa SF8 / BW 62.5 kHz / CR 4/8).

The DSP lives in the C helper bin/bricksdr_meshcore (the Brick has
no numpy): rtl_sdr at 250 kS/s (exactly 4x the bandwidth) feeds it
uint8 IQ, it dechirps, synchronizes on the 32-symbol preamble and
the private sync word 0x12, and prints one JSON line per frame.
Here we run that pipeline and parse the MeshCore packet metadata:
route type, payload type, path hops/hashes, and for ADVERT the
node name/type.  Channel and direct messages are encrypted — the
screen shows their metadata only, never invented content.

Packet format (MeshCore v1): [header][transport codes?]
[path_length][path][payload]; header = 0bVVPPPPRR (version,
payload type, route type); path_length packs hop count (bits 0-5)
and hash size minus 1 (bits 6-7).
"""
import json
import os
import struct
import subprocess
import threading
import time
from datetime import datetime

from .config import BIN_DIR, rtl_block_size, tool_env
from .procs import TailReader, kill_tree, spawn

MESHCORE_FREQ = 869_618_000
MESHCORE_RATE = 250_000          # 4x BW 62.5 kHz, 1024 samples/symbol

ROUTE_NAMES = {0: "TRANSPORT_FLOOD", 1: "FLOOD", 2: "DIRECT",
               3: "TRANSPORT_DIRECT"}
PAYLOAD_NAMES = {0: "REQ", 1: "RESPONSE", 2: "TXT_MSG", 3: "ACK",
                 4: "ADVERT", 5: "GRP_TXT", 6: "GRP_DATA",
                 7: "ANON_REQ", 8: "PATH", 9: "TRACE",
                 10: "MULTIPART", 11: "CONTROL", 15: "RAW_CUSTOM"}
NODE_TYPES = {0: "node", 1: "chat", 2: "repeater", 3: "room",
              4: "sensor"}


def _parse_advert(payload):
    """ADVERT payload -> (title detail, info detail) or None."""
    if len(payload) < 100:
        return None
    pubkey = payload[:32].hex()
    detail = "key %s…" % pubkey[:8]
    name = ""
    node_type = ""
    if len(payload) > 100:
        flags = payload[100]
        node_type = NODE_TYPES.get(flags & 0x0F, "type %d" % (flags & 0x0F))
        pos = 101
        if flags & 0x10 and pos + 8 <= len(payload):
            lat, lon = struct.unpack_from("<ii", payload, pos)
            detail += "  %.5f, %.5f" % (lat / 1e6, lon / 1e6)
            pos += 8
        if flags & 0x20:
            pos += 2
        if flags & 0x40:
            pos += 2
        if flags & 0x80 and pos < len(payload):
            name = payload[pos:].decode("utf-8", "replace").strip()
    title = name or ("advert %s" % pubkey[:8])
    if node_type:
        title += "  (%s)" % node_type
    return title, detail


def parse_packet(data):
    """Raw MeshCore packet bytes -> metadata dict (never raises)."""
    out = {"route": "?", "type": "?", "version": 0, "hops": 0,
           "hash_size": 1, "path": [], "payload_len": 0,
           "title": "packet", "detail": "", "transport": None}
    if not data:
        return out
    header = data[0]
    route = header & 0x03
    ptype = (header >> 2) & 0x0F
    out["route"] = ROUTE_NAMES.get(route, "ROUTE_%d" % route)
    out["type"] = PAYLOAD_NAMES.get(ptype, "TYPE_%d" % ptype)
    out["version"] = header >> 6
    pos = 1
    if route in (0, 3):                     # transport codes present
        if len(data) < pos + 4:
            out["detail"] = "truncated transport codes"
            return out
        codes = struct.unpack_from("<HH", data, pos)
        out["transport"] = codes
        pos += 4
    if len(data) < pos + 1:
        out["detail"] = "truncated path length"
        return out
    path_len = data[pos]
    pos += 1
    hops = path_len & 0x3F
    hash_size = (path_len >> 6) + 1
    out["hops"] = hops
    out["hash_size"] = hash_size
    path_bytes = hops * hash_size
    path = data[pos:pos + path_bytes]
    pos += path_bytes
    out["path"] = [path[i:i + hash_size].hex()
                   for i in range(0, len(path), hash_size)]
    payload = data[pos:]
    out["payload_len"] = len(payload)

    title = out["type"]
    detail_parts = []
    if ptype == 4:
        advert = _parse_advert(payload)
        if advert:
            title, detail = advert
            detail_parts.append(detail)
    elif ptype in (0, 1, 2, 8) and len(payload) >= 2:
        # REQ/RESPONSE/TXT_MSG/PATH: dest + src hash, then MAC + cipher
        detail_parts.append("dest %02x  src %02x  enc"
                            % (payload[0], payload[1]))
    elif ptype == 5 and len(payload) >= 1:
        detail_parts.append("channel %02x  enc" % payload[0])
    elif ptype == 6 and len(payload) >= 1:
        detail_parts.append("channel %02x  enc" % payload[0])
    elif ptype == 7 and len(payload) >= 1:
        detail_parts.append("dest %02x  enc" % payload[0])
    elif ptype == 3:
        detail_parts.append("ack %s" % payload[:4].hex())
    if out["transport"]:
        detail_parts.append("scope %04x/%04x" % out["transport"])
    out["title"] = title
    out["detail"] = "  ".join(detail_parts)
    return out


class MeshcoreDecoder:
    """rtl_sdr -> bricksdr_meshcore pipeline -> frame list."""

    def __init__(self):
        self.rtl = None
        self.helper = None
        self.thread = None
        self.frames = []         # newest last, dicts for the UI
        self.count = 0           # CRC-ok frames
        self.crc_fail = 0
        self.preambles = 0
        self.started_at = 0.0
        self.error = ""
        self.tail = None
        self.gain_db = 40.2

    @staticmethod
    def available():
        path = os.path.join(BIN_DIR, "bricksdr_meshcore")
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
        self.preambles = 0
        if not self.available():
            self.error = "bricksdr_meshcore binary missing in bin/"
            return False
        rtl_cmd = [os.path.join(BIN_DIR, "rtl_sdr"),
                   "-f", str(MESHCORE_FREQ), "-s", str(MESHCORE_RATE),
                   "-g", str(gain_db),
                   "-b", str(rtl_block_size(MESHCORE_RATE)), "-"]
        try:
            self.rtl = spawn(rtl_cmd, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, env=tool_env())
            self.helper = spawn(
                [os.path.join(BIN_DIR, "bricksdr_meshcore")],
                stdin=self.rtl.stdout, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, env=tool_env())
        except OSError as e:
            self.error = str(e)
            self.stop()
            return False
        self.rtl.stdout.close()     # helper owns the read end now
        self.tail = TailReader(self.rtl.stderr)
        self.error = ""
        self.started_at = time.time()
        self.thread = threading.Thread(target=self._reader, daemon=True)
        self.thread.start()
        return True

    def poll_error(self):
        if self.error:
            return self.error
        for proc, name in ((self.rtl, "rtl_sdr"),
                           (self.helper, "bricksdr_meshcore")):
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
                if ev.get("event") == "preamble":
                    self.preambles += 1
                    continue
                if ev.get("event") not in ("frame", "crc_fail"):
                    continue
                try:
                    data = bytes.fromhex(ev.get("hex", ""))
                except ValueError:
                    continue
                frame = parse_packet(data)
                frame.update({
                    "when": datetime.now().strftime("%H:%M:%S"),
                    "crc_ok": bool(ev.get("crc_ok")),
                    "len": ev.get("len", len(data)),
                    "snr_db": ev.get("snr_db"),
                    "level_dbfs": ev.get("level_dbfs"),
                    "cfo_hz": ev.get("cfo_hz"),
                    "hex": ev.get("hex", ""),
                })
                self.frames.append(frame)
                del self.frames[:-100]
                if frame["crc_ok"]:
                    self.count += 1
                else:
                    self.crc_fail += 1
        except Exception:
            pass
