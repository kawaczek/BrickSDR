# -*- coding: utf-8 -*-
"""BrickSDR — LoRaWAN (EU868/TTN) and Meshtastic decoders.

The DSP lives in the C helper bin/bricksdr_lora (generalized
from bricksdr_meshcore.c): rtl_sdr feeds it uint8 IQ at 2x the
channel bandwidth, it dechirps one configured SF/BW/sync-word
combination and prints one JSON line per frame.  Here we run
that pipeline and parse the protocol metadata.  LoRaWAN
FRMPayload and Meshtastic payloads are encrypted; the screen
shows metadata only (DevAddr, FCnt, FPort, MIC, node ids, hops),
never invented content.  JoinRequest EUIs/DevNonce are cleartext
by design.

Scanning strategy (LoRaWAN) — read this before expecting much:
one dongle hears one (channel, SF) pair at a time, and EU868
LoRaWAN spreads uplinks over 8 channels x SF7..SF12 (plus
SF7/BW250), chosen pseudo-randomly per frame.  A gateway hears
all of them at once with 8+ demodulators per channel; we have
one.  So "scan" mode hops a weighted schedule (build_scan_
schedule): the 3 default channels at SF7..SF9 (join traffic and
where ADR parks most devices) revisit ~4x as often as the
867.x channels / SF10 / RX2, and SF11/SF12 ~1x, with dwell
scaled to frame airtime (0.5 s at SF7..SF9 up to ~3 s at SF12)
and a hold extension when a preamble is seen.  A full weighted
cycle is ~95 s including rtl_sdr restarts, so any single SF7
frame has only a ~2% chance of being caught; with several
devices in earshot something turns up every few minutes, but
this is opportunistic listening, not a gateway.  For a known
device, park mode on its channel/SF (or rx2 mode: 869.525 MHz
SF9 inverted-IQ, TTN downlinks) catches essentially everything
in range.  RX1 downlinks (same frequency as the uplink,
inverted IQ, 1 s later) are not in the scan schedule; park
with invert=True to watch for them on one channel.

Meshtastic EU868 LongFast is a single frequency/SF
(869.525 MHz, SF11/BW250, sync 0x2B, preamble 16), so that
decoder simply parks and catches what is in range.  Note it
shares 869.525 MHz with LoRaWAN RX2 — different sync word and
SF, the helper separates them, but only one decoder can hold
the dongle at a time.

Interface mirrors MeshcoreDecoder: start(gain_db) -> bool,
stop(), frames (dicts, newest last, max 100), count, crc_fail,
preambles, started_at, elapsed, error, poll_error(), logger
(DecoderLogger, logs/lorawan-*.jsonl resp. meshtastic-*.jsonl).
Extra: current (combo being heard), hops, sync_fails,
status_text() for the UI header.
"""
import json
import os
import select
import subprocess
import sys
import threading
import time
from datetime import datetime

try:
    from .config import BIN_DIR, rtl_block_size, tool_env
    from .decoderlog import DecoderLogger
    from .procs import TailReader, kill_tree, spawn
except ImportError:                     # staging: not in the package yet
    sys.path.insert(0, os.path.join(os.path.dirname(
        os.path.abspath(__file__)), "..", ".."))
    from bricksdr.config import BIN_DIR, rtl_block_size, tool_env
    from bricksdr.decoderlog import DecoderLogger
    from bricksdr.procs import TailReader, kill_tree, spawn

HELPER_NAME = "bricksdr_lora"

# EU868 / TTN frequency plan
LORAWAN_DEFAULT_CHANNELS = [868_100_000, 868_300_000, 868_500_000]
LORAWAN_EXTRA_CHANNELS = [867_100_000, 867_300_000, 867_500_000,
                          867_700_000, 867_900_000]
LORAWAN_RX2_FREQ = 869_525_000
LORAWAN_SYNC = 0x34
LORAWAN_PREAMBLE = 8

MESHTASTIC_FREQ = 869_525_000           # EU868 LongFast
MESHTASTIC_SF = 11
MESHTASTIC_BW = 250_000
MESHTASTIC_SYNC = 0x2B
MESHTASTIC_PREAMBLE = 16

# (sf, bw) -> EU868 data rate
DR_BY_SF_BW = {(12, 125_000): 0, (11, 125_000): 1, (10, 125_000): 2,
               (9, 125_000): 3, (8, 125_000): 4, (7, 125_000): 5,
               (7, 250_000): 6}
# max PHYPayload bytes per SF (EU868 FRMPayload cap + overhead),
# used to bound the preamble hold extension
LORAWAN_MAX_PLEN = {12: 59, 11: 59, 10: 59, 9: 123, 8: 230, 7: 230}


def airtime_ms(sf, bw, plen, cr=1, preamble=8, crc=True, ldro=None):
    """LoRa time on air, standard Semtech formula."""
    if ldro is None:
        ldro = (1 << sf) / bw > 0.016
    sym_ms = (1 << sf) / bw * 1000.0
    num = 8 * plen - 4 * sf + 28 + (16 if crc else 0)
    den = 4 * (sf - 2 * (1 if ldro else 0))
    blocks = max(0, -(-num // den))
    return (preamble + 4.25 + 8 + blocks * (cr + 4)) * sym_ms


# ------------------------------------------------------------------
# LoRaWAN parser (metadata only; FRMPayload stays encrypted)
# ------------------------------------------------------------------
MTYPE_NAMES = {0: "JoinRequest", 1: "JoinAccept",
               2: "UnconfirmedUp", 3: "UnconfirmedDown",
               4: "ConfirmedUp", 5: "ConfirmedDown",
               6: "RFU", 7: "Proprietary"}


def _eui(data):
    """8-byte EUI on air is little-endian; display canonical."""
    return data[::-1].hex().upper()


def parse_lorawan(data, freq_hz=None, sf=None, bw=None):
    """Raw LoRaWAN PHYPayload -> metadata dict (never raises)."""
    out = {"protocol": "lorawan", "title": "LoRaWAN", "detail": "",
           "mtype": -1, "mtype_name": "?", "major": 0,
           "direction": "?", "devaddr": "", "nwk_id": None,
           "fcnt": None, "fctrl": None, "adr": False, "ack": False,
           "fpending": False, "adr_ack_req": False, "fopts_len": 0,
           "fopts_hex": "", "fport": None, "frm_payload_len": 0,
           "mic": "", "join_eui": "", "dev_eui": "",
           "dev_nonce": None, "cflist": False,
           "dr": DR_BY_SF_BW.get((sf, bw)),
           "payload_len": len(data),
           "airtime_ms": (airtime_ms(sf, bw, len(data))
                          if sf and bw else None)}
    if not data:
        out["detail"] = "empty frame"
        return out
    mhdr = data[0]
    mtype, major = mhdr >> 5, mhdr & 0x03
    out["mtype"], out["major"] = mtype, major
    out["mtype_name"] = MTYPE_NAMES.get(mtype, "MType%d" % mtype)
    if mtype in (2, 4):
        out["direction"] = "up"
    elif mtype in (3, 5):
        out["direction"] = "down"
    elif mtype in (0, 1):
        out["direction"] = "join"
    if major:
        out["detail"] = "major %d (not LoRaWAN 1.x?) " % major

    if mtype == 0:                              # JoinRequest
        out["title"] = "JoinRequest"
        if len(data) < 23:
            out["detail"] += "truncated (%d B, want 23)" % len(data)
            return out
        out["join_eui"] = _eui(data[1:9])
        out["dev_eui"] = _eui(data[9:17])
        out["dev_nonce"] = data[17] | (data[18] << 8)
        out["mic"] = data[19:23].hex()
        out["title"] = "JoinRequest %s" % out["dev_eui"]
        out["detail"] += ("JoinEUI %s · DevNonce %d · MIC %s"
                          % (out["join_eui"], out["dev_nonce"],
                             out["mic"]))
        return out

    if mtype == 1:                              # JoinAccept
        # body is encrypted with the AppKey/NwkKey; only the
        # length tells whether a CFList (extra channels) is in it
        out["title"] = "JoinAccept"
        out["cflist"] = len(data) >= 33
        if len(data) >= 5:
            out["mic"] = data[-4:].hex()
        out["detail"] += ("%d B enc%s · MIC %s"
                          % (len(data),
                             " · CFList" if out["cflist"] else "",
                             out["mic"]))
        return out

    if mtype in (2, 3, 4, 5):                   # data up/down
        down = mtype in (3, 5)
        if len(data) < 12:                      # MHDR+FHDR+MIC min
            out["title"] = "LoRaWAN %s" % out["direction"]
            out["detail"] += "truncated (%d B)" % len(data)
            return out
        devaddr = int.from_bytes(data[1:5], "little")
        out["devaddr"] = "%08X" % devaddr
        out["nwk_id"] = devaddr >> 25           # top 7 bits
        fctrl = data[5]
        out["fctrl"] = fctrl
        out["adr"] = bool(fctrl & 0x80)
        out["ack"] = bool(fctrl & 0x20)
        if down:
            out["fpending"] = bool(fctrl & 0x10)
        else:
            out["adr_ack_req"] = bool(fctrl & 0x40)
        fopts_len = fctrl & 0x0F
        out["fopts_len"] = fopts_len
        out["fcnt"] = data[6] | (data[7] << 8)
        pos = 8 + fopts_len
        if pos > len(data) - 4:
            out["title"] = "LoRaWAN %s %s" % (out["direction"],
                                              out["devaddr"])
            out["detail"] += "FOpts overrun (%d B frame)" % len(data)
            return out
        out["fopts_hex"] = data[8:pos].hex()
        out["mic"] = data[-4:].hex()
        body = data[pos:-4]
        if body:
            out["fport"] = body[0]
            out["frm_payload_len"] = len(body) - 1
        title = "LoRaWAN %s %s" % (out["direction"], out["devaddr"])
        if out["fport"] is not None:
            title += " FPort %d" % out["fport"]
        out["title"] = title
        bits = ["FCnt %d" % out["fcnt"]]
        if out["adr"]:
            bits.append("ADR")
        if out["ack"]:
            bits.append("ACK")
        if out["fpending"]:
            bits.append("FPending")
        if out["adr_ack_req"]:
            bits.append("ADRACKReq")
        if fopts_len:
            bits.append("FOpts %s" % out["fopts_hex"])
        if out["fport"] == 0:
            bits.append("%d B MAC enc" % out["frm_payload_len"])
        elif out["frm_payload_len"]:
            bits.append("%d B enc" % out["frm_payload_len"])
        bits.append("MIC %s" % out["mic"])
        out["detail"] += " · ".join(bits)
        return out

    out["title"] = "LoRaWAN %s" % out["mtype_name"]
    out["detail"] += "%d B" % len(data)
    if len(data) >= 5:
        out["mic"] = data[-4:].hex()
    return out


# ------------------------------------------------------------------
# Meshtastic parser (16-byte cleartext header, payload encrypted)
# ------------------------------------------------------------------
def _node_label(node):
    return "broadcast" if node == 0xFFFFFFFF else "!%08x" % node


def parse_meshtastic(data, freq_hz=None, sf=None, bw=None):
    """Raw Meshtastic packet -> metadata dict (never raises).

    Header (little-endian): to u32, from u32, id u32, flags u8
    (hop_limit 3b, want_ack 1b, via_mqtt 1b, hop_start 3b),
    channel_hash u8, next_hop u8, relay_node u8.  The payload is
    AES-CTR encrypted with the channel PSK; metadata only."""
    out = {"protocol": "meshtastic", "title": "Meshtastic",
           "detail": "", "to": None, "from": None,
           "to_label": "", "from_label": "", "packet_id": None,
           "hop_limit": None, "hop_start": None, "want_ack": False,
           "via_mqtt": False, "channel_hash": None,
           "next_hop": None, "relay_node": None,
           "payload_len": len(data), "frm_payload_len": 0,
           "airtime_ms": (airtime_ms(sf, bw, len(data), preamble=16)
                          if sf and bw else None)}
    if len(data) < 16:
        out["detail"] = "truncated header (%d B)" % len(data)
        return out
    to = int.from_bytes(data[0:4], "little")
    frm = int.from_bytes(data[4:8], "little")
    pid = int.from_bytes(data[8:12], "little")
    flags = data[12]
    out.update({
        "to": to, "from": frm, "packet_id": pid,
        "to_label": _node_label(to), "from_label": _node_label(frm),
        "hop_limit": flags & 0x07, "want_ack": bool(flags & 0x08),
        "via_mqtt": bool(flags & 0x10), "hop_start": flags >> 5,
        "channel_hash": data[13], "next_hop": data[14],
        "relay_node": data[15], "frm_payload_len": len(data) - 16,
    })
    out["title"] = "Meshtastic %s -> %s" % (out["from_label"],
                                            out["to_label"])
    bits = ["id %08x" % pid,
            "hop %d/%d" % (out["hop_limit"], out["hop_start"]),
            "ch %02x" % out["channel_hash"]]
    if out["want_ack"]:
        bits.append("want_ack")
    if out["via_mqtt"]:
        bits.append("via_mqtt")
    if out["relay_node"]:
        bits.append("relay ..%02x" % out["relay_node"])
    if out["next_hop"]:
        bits.append("next ..%02x" % out["next_hop"])
    bits.append("%d B enc" % out["frm_payload_len"])
    out["detail"] = " · ".join(bits)
    return out


# ------------------------------------------------------------------
# Scan schedule
# ------------------------------------------------------------------
def dwell_s(sf, bw):
    """Seconds to listen on one combo: at least 0.5 s (rtl_sdr
    restart overhead), else twice a typical 24-byte frame."""
    return max(0.5, 2.0 * airtime_ms(sf, bw, 24) / 1000.0)


def build_scan_schedule():
    """One weighted LoRaWAN scan cycle: list of
    (freq_hz, sf, bw, invert_iq) combos, most-likely first in
    proportion.  Tier A (default channels SF7-9) x4, tier B
    (867.x SF7-9, default SF10, DR6, RX2 SF9) x2, tier C
    (867.x SF10, SF11/SF12 everywhere, RX2 SF12) x1, interleaved A B A C
    A B A so tier A revisits evenly."""
    tier_a = [(f, sf, 125_000, False)
              for f in LORAWAN_DEFAULT_CHANNELS for sf in (7, 8, 9)]
    tier_b = ([(f, sf, 125_000, False)
               for f in LORAWAN_EXTRA_CHANNELS for sf in (7, 8, 9)]
              + [(f, 10, 125_000, False)
                 for f in LORAWAN_DEFAULT_CHANNELS]
              + [(868_300_000, 7, 250_000, False),
                 (LORAWAN_RX2_FREQ, 9, 125_000, True)])
    tier_c = ([(f, 10, 125_000, False)
               for f in LORAWAN_EXTRA_CHANNELS]
              + [(f, sf, 125_000, False)
                 for f in LORAWAN_DEFAULT_CHANNELS
                 + LORAWAN_EXTRA_CHANNELS for sf in (11, 12)]
              + [(LORAWAN_RX2_FREQ, 12, 125_000, True)])
    tiers = [(tier_a, 4), (tier_b, 2), (tier_c, 1)]
    remaining = [len(t) * w for t, w in tiers]
    idx = [0, 0, 0]
    pattern = [0, 1, 0, 2, 0, 1, 0]
    schedule = []
    while any(remaining):
        for t in pattern:
            if not remaining[t]:
                continue
            combos = tiers[t][0]
            schedule.append(combos[idx[t] % len(combos)])
            idx[t] += 1
            remaining[t] -= 1
    return schedule


# ------------------------------------------------------------------
# Decoder pipeline
# ------------------------------------------------------------------
class _LoraDecoderBase:
    """rtl_sdr -> bricksdr_lora pipeline, hopping per schedule."""

    protocol = "lora"
    sync = 0x12
    preamble = 8
    max_plen = 255

    def __init__(self, helper_path=None, rtl_path=None):
        self.helper_path = (helper_path or
                            os.environ.get("BRICKSDR_LORA_HELPER") or
                            os.path.join(BIN_DIR, HELPER_NAME))
        self.rtl_path = (rtl_path or
                         os.environ.get("BRICKSDR_RTL_SDR") or
                         os.path.join(BIN_DIR, "rtl_sdr"))
        self.frames = []         # newest last, dicts for the UI
        self.count = 0           # CRC-ok frames
        self.crc_fail = 0
        self.preambles = 0
        self.sync_fails = 0
        self.hops = 0
        self.started_at = 0.0
        self.error = ""
        self.gain_db = 40.2
        self.current = None      # combo dict being heard now
        self.logger = DecoderLogger(self.protocol)
        self._thread = None
        self._stop = threading.Event()
        self._rtl = None
        self._helper = None
        self._tail = None

    # -- subclass hooks --
    def _schedule(self):
        """Yield (freq_hz, sf, bw, invert_iq, dwell_s or None)."""
        raise NotImplementedError

    def _parse(self, data, freq_hz, sf, bw):
        raise NotImplementedError

    def _max_plen(self, sf):
        return self.max_plen

    def available(self):
        return (os.path.isfile(self.helper_path) and
                os.access(self.helper_path, os.X_OK) and
                os.path.isfile(self.rtl_path) and
                os.access(self.rtl_path, os.X_OK))

    @property
    def elapsed(self):
        return int(time.time() - self.started_at) if self.started_at else 0

    def status_text(self):
        cur = self.current
        if not cur:
            return "%s idle" % self.protocol
        return ("%s %.3f MHz SF%d%s · hop %d · %d frames"
                % (self.protocol, cur["freq_hz"] / 1e6, cur["sf"],
                   " inv" if cur["invert_iq"] else "",
                   self.hops, self.count))

    def start(self, gain_db=40.2):
        self.stop()
        self.gain_db = gain_db
        self.frames = []
        self.count = 0
        self.crc_fail = 0
        self.preambles = 0
        self.sync_fails = 0
        self.hops = 0
        self.current = None
        if not self.available():
            self.error = ("%s or rtl_sdr binary missing in bin/"
                          % HELPER_NAME)
            return False
        self.error = ""
        self._stop.clear()
        self.logger.start()
        self.started_at = time.time()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        return True

    def poll_error(self):
        if self.error:
            return self.error
        if (self.started_at and self._thread is not None
                and not self._thread.is_alive()
                and not self._stop.is_set()):
            self.error = "%s decoder thread stopped" % self.protocol
        return self.error

    def stop(self):
        self._stop.set()
        self._kill_pipeline()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=2)
        self._thread = None
        self.logger.close()
        self.current = None

    def _kill_pipeline(self):
        helper, self._helper = self._helper, None
        rtl, self._rtl = self._rtl, None
        kill_tree(helper)
        kill_tree(rtl)

    def _run(self):
        try:
            for combo in self._schedule():
                if self._stop.is_set() or self.error:
                    break
                self._run_combo(*combo)
        except Exception as e:                  # never die silently
            if not self._stop.is_set():
                self.error = "%s decoder: %s" % (self.protocol, e)
        finally:
            self._kill_pipeline()
            self.current = None

    def _run_combo(self, freq_hz, sf, bw, invert_iq, dwell):
        rate = 2 * bw                           # OS2
        self.current = {"freq_hz": freq_hz, "sf": sf, "bw": bw,
                        "invert_iq": invert_iq, "dwell_s": dwell}
        self.hops += 1
        rtl_cmd = [self.rtl_path, "-f", str(freq_hz), "-s", str(rate),
                   "-g", str(self.gain_db),
                   "-b", str(rtl_block_size(rate)), "-"]
        helper_cmd = [self.helper_path, "--sf", str(sf),
                      "--bw", str(bw), "--sync", "0x%02x" % self.sync,
                      "--preamble", str(self.preamble),
                      "--rate", str(rate)]
        if invert_iq:
            helper_cmd.append("--invert-iq")
        try:
            self._rtl = spawn(rtl_cmd, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, env=tool_env())
            self._helper = spawn(helper_cmd, stdin=self._rtl.stdout,
                                 stdout=subprocess.PIPE,
                                 stderr=subprocess.PIPE, env=tool_env())
        except OSError as e:
            self.error = str(e)
            self._kill_pipeline()
            return
        self._rtl.stdout.close()        # helper owns the read end
        self._tail = TailReader(self._rtl.stderr)
        helper = self._helper
        fd = helper.stdout.fileno()
        buf = b""
        deadline = None if dwell is None else time.time() + dwell
        hold_until = 0.0
        try:
            while not self._stop.is_set():
                now = time.time()
                if deadline is not None and now >= max(deadline,
                                                       hold_until):
                    break
                # pipeline died on its own: dongle busy/unplugged
                for proc, name in ((self._rtl, "rtl_sdr"),
                                   (helper, HELPER_NAME)):
                    if proc is not None and proc.poll() is not None:
                        detail = self._tail.text() if self._tail else ""
                        self.error = ("%s exited (code %s) — dongle "
                                      "in use or unplugged.%s"
                                      % (name, proc.returncode,
                                         (" " + detail) if detail
                                         else ""))
                        return
                timeout = 0.1
                if deadline is not None:
                    timeout = max(0.01, min(
                        timeout, max(deadline, hold_until) - now))
                ready, _, _ = select.select([fd], [], [], timeout)
                if not ready:
                    continue
                chunk = os.read(fd, 65536)
                if not chunk:
                    break
                buf += chunk
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    event = self._handle_line(
                        line.decode("utf-8", "replace").strip(),
                        freq_hz, sf, bw, invert_iq)
                    if event == "preamble" and deadline is not None:
                        # stay for the whole frame, however long
                        hold = (airtime_ms(
                                    sf, bw, self._max_plen(sf),
                                    preamble=self.preamble) / 1000.0
                                + 0.5)
                        hold_until = max(hold_until, time.time() + hold)
                    elif event in ("frame", "crc_fail", "sync_fail") \
                            and deadline is not None:
                        return          # hop on, save cycle time
        finally:
            self._kill_pipeline()

    def _handle_line(self, line, freq_hz, sf, bw, invert_iq):
        if not line.startswith("{"):
            return ""
        try:
            ev = json.loads(line)
        except ValueError:
            return ""
        kind = ev.get("event", "")
        if kind == "preamble":
            self.preambles += 1
            return kind
        if kind == "sync_fail":
            self.sync_fails += 1
            return kind
        if kind not in ("frame", "crc_fail"):
            return ""
        try:
            data = bytes.fromhex(ev.get("hex", ""))
        except ValueError:
            return ""
        frame = self._parse(data, freq_hz, sf, bw)
        frame.update({
            "when": datetime.now().strftime("%H:%M:%S"),
            "freq_hz": freq_hz, "sf": sf, "bw": bw,
            "invert_iq": invert_iq,
            "crc_ok": bool(ev.get("crc_ok")),
            "phy_crc": bool(ev.get("phy_crc", 1)),
            "len": ev.get("len", len(data)),
            "cr": ev.get("cr"), "symbols": ev.get("symbols"),
            "ldro": bool(ev.get("ldro", 0)),
            "snr_db": ev.get("snr_db"),
            "level_dbfs": ev.get("level_dbfs"),
            "cfo_hz": ev.get("cfo_hz"),
            "hex": ev.get("hex", ""),
        })
        self.frames.append(frame)
        del self.frames[:-100]
        self.logger.log(frame)
        if frame["crc_ok"]:
            self.count += 1
        else:
            self.crc_fail += 1
        return kind


class LorawanDecoder(_LoraDecoderBase):
    """LoRaWAN EU868: mode "scan" (weighted hop, see module
    docstring), "park" (one freq/SF; invert=True watches RX1
    downlinks), or "rx2" (869.525 MHz SF9 inverted, TTN
    downlinks; sf=12 for the spec default)."""

    protocol = "lorawan"
    sync = LORAWAN_SYNC
    preamble = LORAWAN_PREAMBLE

    def __init__(self, mode="scan", freq_hz=868_300_000, sf=7,
                 bw=125_000, invert_iq=False, rx2_sf=9, **kwargs):
        super().__init__(**kwargs)
        self.mode = mode
        self.rx2_sf = rx2_sf
        self.park_freq_hz = freq_hz
        self.park_sf = sf
        self.park_bw = bw
        self.park_invert_iq = invert_iq

    def configure(self, mode=None, freq_hz=None, sf=None, bw=None,
                  invert_iq=None):
        """Set mode/park combo before start() (UI menu hook)."""
        if mode is not None:
            self.mode = mode
        if freq_hz is not None:
            self.park_freq_hz = freq_hz
        if sf is not None:
            self.park_sf = sf
        if bw is not None:
            self.park_bw = bw
        if invert_iq is not None:
            self.park_invert_iq = invert_iq

    def _max_plen(self, sf):
        return LORAWAN_MAX_PLEN.get(sf, 230)

    def _parse(self, data, freq_hz, sf, bw):
        return parse_lorawan(data, freq_hz, sf, bw)

    def _schedule(self):
        if self.mode == "park":
            while True:
                yield (self.park_freq_hz, self.park_sf, self.park_bw,
                       self.park_invert_iq, None)
        elif self.mode == "rx2":
            while True:
                yield (LORAWAN_RX2_FREQ, self.rx2_sf,
                       125_000, True, None)
        else:                                   # scan
            schedule = build_scan_schedule()
            while True:
                for freq_hz, sf, bw, invert_iq in schedule:
                    yield (freq_hz, sf, bw, invert_iq,
                           dwell_s(sf, bw))


class MeshtasticDecoder(_LoraDecoderBase):
    """Meshtastic EU868 LongFast park decoder; freq/sf/bw are
    constructor parameters so other presets/regions can reuse
    it (sync 0x2B and preamble 16 are Meshtastic-wide)."""

    protocol = "meshtastic"
    sync = MESHTASTIC_SYNC
    preamble = MESHTASTIC_PREAMBLE
    max_plen = 237

    def __init__(self, freq_hz=MESHTASTIC_FREQ, sf=MESHTASTIC_SF,
                 bw=MESHTASTIC_BW, **kwargs):
        super().__init__(**kwargs)
        self.freq_hz = freq_hz
        self.sf = sf
        self.bw = bw

    def _parse(self, data, freq_hz, sf, bw):
        return parse_meshtastic(data, freq_hz, sf, bw)

    def _schedule(self):
        while True:
            yield (self.freq_hz, self.sf, self.bw, False, None)
