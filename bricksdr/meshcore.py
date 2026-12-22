# -*- coding: utf-8 -*-
"""BrickSDR — MeshCore decoder (LoRa SF8 / BW 62.5 kHz / CR 4/8).

The DSP lives in the C helper bin/bricksdr_meshcore (the Brick has
no numpy): rtl_sdr at 250 kS/s (exactly 4x the bandwidth) feeds it
uint8 IQ, it dechirps, synchronizes on the 32-symbol preamble and
the private sync word 0x12, and prints one JSON line per frame.
Here we run that pipeline and parse the MeshCore packet metadata:
route type, payload type, path hops/hashes, and for ADVERT the
node name/type.  Channel and direct messages are encrypted — the
screen shows their metadata only, never invented content.  With a
ContactBook (contacts.py, local meshcore-contacts.json) sender,
destination and path hashes resolve to node names where the hash
is unambiguous; 1-byte dest/src hashes often are not, and then
the label says so ("73 x4") instead of guessing.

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
from .channels import ChannelBook
from .framelog import FrameLogger
from .procs import TailReader, kill_tree, spawn

MESHCORE_FREQ = 869_618_000
MESHCORE_RATE = 250_000          # 4x BW 62.5 kHz, 1024 samples/symbol

ROUTE_NAMES = {0: "TRANSPORT_FLOOD", 1: "FLOOD", 2: "DIRECT",
               3: "TRANSPORT_DIRECT"}
PAYLOAD_NAMES = {0: "REQ", 1: "RESPONSE", 2: "TXT_MSG", 3: "ACK",
                 4: "ADVERT", 5: "GRP_TXT", 6: "GRP_DATA",
                 7: "ANON_REQ", 8: "PATH", 9: "TRACE",
                 10: "MULTIPART", 11: "CONTROL", 15: "RAW_CUSTOM"}
NODE_TYPES = {0: "node", 1: "companion", 2: "repeater", 3: "room",
              4: "sensor"}


def airtime_ms(length):
    """Estimated LoRa time on air for a packet: SF8, BW 62.5 kHz
    (symbol 4.096 ms), CR 4/8, explicit header, CRC on,
    32-symbol preamble.  Standard Semtech formula; an estimate,
    shown with a ~ on the frame detail screen."""
    sf, bw = 8, 62_500
    sym_ms = (1 << sf) / bw * 1000.0
    payload_syms = 8 + max(
        0, -(-(8 * length - 4 * sf + 28 + 16) // (4 * sf)) * 8)
    return (32 + 4.25 + payload_syms) * sym_ms


def _parse_advert(payload):
    """ADVERT payload -> dict(pubkey, name, node_type, lat, lon)
    or None."""
    if len(payload) < 100:
        return None
    out = {"pubkey": payload[:32].hex(), "name": "",
           "node_type": "", "lat": None, "lon": None}
    if len(payload) > 100:
        flags = payload[100]
        out["node_type"] = NODE_TYPES.get(
            flags & 0x0F, "type %d" % (flags & 0x0F))
        pos = 101
        if flags & 0x10 and pos + 8 <= len(payload):
            lat, lon = struct.unpack_from("<ii", payload, pos)
            out["lat"], out["lon"] = lat / 1e6, lon / 1e6
            pos += 8
        if flags & 0x20:
            pos += 2
        if flags & 0x40:
            pos += 2
        if flags & 0x80 and pos < len(payload):
            name = payload[pos:].decode("utf-8", "replace").strip()
            # no emoji glyphs in the Brick font: drop tofu ranges
            out["name"] = " ".join("".join(
                c for c in name
                if (ord(c) < 0x2600 or 0x27C0 <= ord(c) < 0x1F000)
                and not 0xFE00 <= ord(c) <= 0xFE0F
                and ord(c) != 0x200D).split())
    return out


def parse_packet(data, contacts=None, channels=None):
    """Raw MeshCore packet bytes -> metadata dict (never raises).

    With a ContactBook, sender/destination/path hashes resolve to
    node names (sender_label/dest_label/path_labels); ambiguous
    1-byte hashes stay labelled as such, never guessed."""
    out = {"route": "?", "type": "?", "version": 0, "hops": 0,
           "hash_size": 1, "path": [], "path_labels": [],
           "payload_len": 0, "title": "packet", "detail": "",
           "transport": None, "sender_label": "", "dest_label": "",
           "sender_key": "", "dest_hash": "", "src_hash": "",
           "header": data[0] if data else 0, "ptype": -1,
           "route_code": -1, "payload_offset": 0,
           "channel_hash": "", "advert": None,
           "channel_name": "", "channel_sender": "",
           "channel_text": "", "channel_ts": None,
           "airtime_ms": airtime_ms(len(data)) if data else 0}
    if not data:
        return out
    header = data[0]
    route = header & 0x03
    ptype = (header >> 2) & 0x0F
    out["route"] = ROUTE_NAMES.get(route, "ROUTE_%d" % route)
    out["type"] = PAYLOAD_NAMES.get(ptype, "TYPE_%d" % ptype)
    out["ptype"], out["route_code"] = ptype, route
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
    # path hops are relay nodes: repeaters (rooms can relay too)
    if contacts is not None and len(contacts):
        out["path_labels"] = [contacts.label(h, types=(2, 3))
                              for h in out["path"]]
    else:
        out["path_labels"] = list(out["path"])
    payload = data[pos:]
    out["payload_len"] = len(payload)
    out["payload_offset"] = pos

    def label(prefix, types=None):
        if contacts is not None and len(contacts):
            return contacts.label(prefix, types=types)
        return prefix

    def describe(prefix, types=None):
        """' (repeater, 1.2 km)' for a uniquely resolved contact."""
        if contacts is None or not len(contacts):
            return ""
        contact, _n = contacts.resolve(prefix, types=types)
        return " (%s)" % contacts.describe(contact) if contact else ""

    def ambiguous(prefix, what):
        """'dest: gorzow / DSW Repeater' when a 1-byte hash
        matches several contacts (nearest first), else ''."""
        if contacts is None or not len(contacts):
            return ""
        found = contacts.candidates(prefix)
        if len(found) < 2:
            return ""
        return "%s: %s" % (what, " / ".join(c["name"]
                                            for c in found[:4]))

    title = out["type"]
    detail_parts = []
    if ptype == 4:
        advert = _parse_advert(payload)
        out["advert"] = advert
        if advert:
            out["sender_key"] = advert["pubkey"]
            contact = None
            if contacts is not None and len(contacts):
                contact, _n = contacts.resolve(advert["pubkey"])
            name = advert["name"] or (contact["name"] if contact
                                      else "")
            out["sender_label"] = name or advert["pubkey"][:8]
            title = out["sender_label"]
            if advert["node_type"]:
                title += "  (%s)" % advert["node_type"]
            detail = "key %s" % advert["pubkey"][:8]
            if contact is not None:
                detail += "  " + contacts.describe(contact)
            elif advert["lat"] is not None:
                detail += "  %.5f, %.5f" % (advert["lat"],
                                             advert["lon"])
            detail_parts.append(detail)
    elif ptype in (0, 1, 2, 8) and len(payload) >= 2:
        # REQ/RESPONSE/TXT_MSG/PATH: dest + src 1-byte key hashes,
        # then MAC + cipher. 1 byte often matches several contacts.
        out["dest_hash"] = "%02x" % payload[0]
        out["src_hash"] = "%02x" % payload[1]
        out["dest_label"] = label(out["dest_hash"])
        out["sender_label"] = label(out["src_hash"])
        bits = [b for b in (ambiguous(out["src_hash"], "src"),
                            ambiguous(out["dest_hash"], "dest"))
                if b]
        detail_parts.append(" · ".join(bits + ["enc"]))
    elif ptype in (5, 6) and len(payload) >= 1:
        out["channel_hash"] = "%02x" % payload[0]
        decoded = channels.try_decrypt(payload) \
            if channels is not None else None
        if decoded:
            out["channel_name"] = decoded["channel"]
            out["channel_sender"] = decoded["sender"]
            out["channel_text"] = decoded["text"]
            out["channel_ts"] = decoded["timestamp"]
            out["sender_label"] = decoded["sender"]
            title = decoded["channel"]
            detail_parts.append("%s: %s" % (decoded["sender"],
                                            decoded["text"]))
        else:
            detail_parts.append("channel %02x  enc" % payload[0])
    elif ptype == 7 and len(payload) >= 1:
        # ANON_REQ: dest hash, then the sender's full public key
        # (so a node not in the contact list can still be answered)
        out["dest_hash"] = "%02x" % payload[0]
        out["dest_label"] = label(out["dest_hash"])
        if len(payload) >= 33:
            out["sender_key"] = payload[1:33].hex()
            out["sender_label"] = label(out["sender_key"])
            bits = [b for b in (describe(out["sender_key"]).strip(" ()"),
                                describe(out["dest_hash"]).strip(" ()"),
                                ambiguous(out["dest_hash"], "dest"))
                    if b]
            detail_parts.append(" · ".join(bits + ["enc"]))
        else:
            detail_parts.append("dest %s  enc" % out["dest_label"])
    elif ptype == 3:
        detail_parts.append("ack %s" % payload[:4].hex())
    if out["transport"]:
        detail_parts.append("scope %04x/%04x" % out["transport"])
    out["title"] = title
    out["detail"] = "  ".join(detail_parts)
    return out


class MeshcoreDecoder:
    """rtl_sdr -> bricksdr_meshcore pipeline -> frame list."""

    def __init__(self, contacts=None, channels=None):
        self.contacts = contacts   # ContactBook or None
        self.channels = channels or ChannelBook()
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
        self.logger = FrameLogger()   # logs/meshcore-*.jsonl

    @staticmethod
    def available():
        path = os.path.join(BIN_DIR, "bricksdr_meshcore")
        return os.path.isfile(path) and os.access(path, os.X_OK)

    @property
    def elapsed(self):
        return int(time.time() - self.started_at) if self.started_at else 0

    def start(self, gain_db=40.2):
        self.stop()
        if self.contacts is not None:
            self.contacts.reload()   # pick up a refreshed export
        self.channels.reload()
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
        self.logger.start()     # append to today's frame log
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
        self.logger.close()     # flush/fsync done per frame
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
                frame = parse_packet(data, self.contacts,
                                     self.channels)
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
                self.logger.log(frame, self.contacts)
                if frame["crc_ok"]:
                    self.count += 1
                else:
                    self.crc_fail += 1
        except Exception:
            pass
