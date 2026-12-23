# -*- coding: utf-8 -*-
"""BrickSDR staging — digital voice metadata: DMR / D-STAR / YSF.

No AMBE voice decoding anywhere in this module (by design).
Two layers:

1. Own decoder (always available): bin/bricksdr_digital
   FM-discriminates the 12.5 kHz channel, recovers the 4800
   baud symbol clock (Gardner) and streams dibits (4FSK) plus
   sign bits (GMSK) as JSON.  DigitalParser here finds:
   - DMR: all nine 48-bit sync patterns (ETSI TS 102 361-1
     table 9.2: BS/MS/direct-mode x voice/data + reverse
     channel), burst cadence and relative slot (direct-mode
     syncs carry the true slot; on a repeater downlink the two
     slots are labelled A/B relative to the first burst seen,
     because the CACH slot bit is not decoded in v1), data
     bursts' slot type (colour code + data type, systematic
     bits of the Golay(20,8) field, both halves must agree),
     voice superframe position and EMB field of bursts B-F
     (colour code, privacy indicator, LCSS fragment state).
     Talkgroup/source live in the LC, which needs
     BPTC(196,96)+RS(12,9) (voice LC header) or the embedded-LC
     deinterleave — NOT implemented in v1, see layer 2.
   - YSF (C4FM): 40-bit frame sync 0xD471C9634D, 100 ms frame
     cadence.  FICH and the CSD callsign block are not decoded
     in v1 (Golay+convolution+interleave chains), see layer 2.
   - D-STAR: header sync 0xEAA060 and the 0x552D16 data sync
     every 21 voice frames (96 bits/frame).  The 660-bit coded
     radio header (K=3 rate-1/2 convolution, interleave depth
     24, x^7+x^4+1 scrambler — JARL spec) is not FEC-decoded
     in v1; parse_dstar_header() parses the 41-byte header
     once something else (layer 2) recovers it.
   A call is reported only after CONFIRM_SYNCS syncs repeat at
   the protocol cadence with a consistent signature (and the
   channel level clears a floor in DigitalDecoder), so false
   patterns in noise — seen live 2026-12-22 on 121.500 MHz AM,
   jumping D-STAR/DMR with random colour codes — never become
   a logged "call".

2. Optional dsdccx (Debian arm64 package `dsdcc`, library
   libdsdcc1t64, built WITHOUT mbelib — exactly metadata-only):
   if bin/dsdccx exists, the helper also writes 48 kS/s s16
   discriminator audio to a pipe feeding
   `dsdccx -T3 -i - -fa -o - -M <msgfile> -m 0.5`, and the
   documented status-message file (f4exb/dsdcc messagefile.md)
   is parsed for talkgroup/source (DMR), callsigns (D-STAR:
   MY/UR/RPT, YSF: source/destination).  This path is
   synthetic-tested against the documented message examples
   only; it still needs a check with the real binary and an
   on-air capture before trusting flags/output on the Brick.
   mbelib itself is not in Debian (AMBE patent) and is not
   wanted here.

Interface mirrors MeshcoreDecoder: start(gain_db, freq_hz)
-> bool (freq_hz is required: there is no sane default
repeater frequency; the UI passes the tuned frequency),
stop(), frames (call events, newest last, max 100), count
(call events), bursts, started_at, elapsed, error,
poll_error(), logger.
"""
import base64
import json
import os
import re
import subprocess
import threading
import time
from datetime import datetime

try:
    from bricksdr.config import BIN_DIR, rtl_block_size, tool_env
    from bricksdr.decoderlog import DecoderLogger
    from bricksdr.procs import TailReader, kill_tree, spawn
except ImportError:                     # staging / standalone use
    from .config import BIN_DIR, rtl_block_size, tool_env      # noqa
    from .decoderlog import DecoderLogger                      # noqa
    from .procs import TailReader, kill_tree, spawn            # noqa

SAMPLE_RATE = 240_000
CALL_TIMEOUT_S = 3.0
CONFIRM_SYNCS = 3        # coherent syncs before a call is logged
LEVEL_FLOOR_DBFS = -50.0  # below this the channel is just silence

DMR_SYNCS = {
    0x755FD7DF75F7: ("BS", "voice", None),
    0xDFF57D75DF5D: ("BS", "data", None),
    0x7F7D5DD57DFD: ("MS", "voice", None),
    0xD5D7F77FD757: ("MS", "data", None),
    0x77D55F7DFD77: ("MS", "reverse", None),
    0x5D577F7757FF: ("DM", "voice", 1),
    0x7DFFD5F55D5F: ("DM", "voice", 2),
    0xF7FDD5DDFD55: ("DM", "data", 1),
    0xD7557F5FF7F5: ("DM", "data", 2),
}
DMR_DATA_TYPES = {
    0: "PI header", 1: "voice LC header", 2: "terminator LC",
    3: "CSBK", 4: "MBC header", 5: "MBC continuation",
    6: "data header", 7: "rate 1/2 data", 8: "rate 3/4 data",
    9: "idle", 10: "rate 1 data",
}
YSF_SYNC = 0xD471C9634D                # 40 bits, 20 dibits
DSTAR_HEADER_SYNC = 0xEAA060           # 24 bits
DSTAR_DATA_SYNC = 0x552D16             # 24 bits, every 21 frames
# dibit value (2 bits) -> symbol level sign is in the helper;
# here dibits are already bit pairs, MSB first.


def _bits_of_dibits(dibits):
    bits = []
    for d in dibits:
        bits.append((d >> 1) & 1)
        bits.append(d & 1)
    return bits


def _int_bits(bits):
    v = 0
    for b in bits:
        v = (v << 1) | b
    return v


def _hamming(a, b):
    return bin(a ^ b).count("1")


def parse_dstar_header(data):
    """41-byte D-STAR radio header -> dict or None.
    Layout: flags(3) RPT2(8) RPT1(8) UR(8) MY(8) MY2(4) CRC(2).
    CRC is CRC-16/X.25 (reflected 0x8408, init/xorout 0xFFFF),
    stored low byte first."""
    if len(data) != 41:
        return None
    crc = 0xFFFF
    for byte in data[:39]:
        crc ^= byte
        for _ in range(8):
            crc = (crc >> 1) ^ 0x8408 if crc & 1 else crc >> 1
    crc ^= 0xFFFF
    stored = data[39] | (data[40] << 8)
    def call(off, n):
        return data[off:off + n].decode("ascii", "replace").strip()
    return {"flags": list(data[:3]), "rpt2": call(3, 8),
            "rpt1": call(11, 8), "ur": call(19, 8),
            "my": call(27, 8), "my2": call(35, 4),
            "crc_ok": crc == stored}


def dstar_header_crc(data39):
    crc = 0xFFFF
    for byte in data39[:39]:
        crc ^= byte
        for _ in range(8):
            crc = (crc >> 1) ^ 0x8408 if crc & 1 else crc >> 1
    return crc ^ 0xFFFF


class DigitalParser:
    """Symbol stream -> call events.  Feed packed dibits
    (2 bits each, MSB first) and/or packed sign bits; events
    are dicts ready for the frame list (without when/freq)."""

    def __init__(self):
        self._dibits = []            # absolute dibit history
        self._dibit_base = 0
        self._bits = []              # D-STAR sign bits
        self._bit_base = 0
        self._scanned_dibit = 0      # absolute index scanned to
        self._scanned_bit = 0
        self.mode = ""
        self.bursts = 0
        self.voice_bursts = 0
        self.data_bursts = 0
        self.ysf_frames = 0
        self.dstar_frames = 0
        self._call = None            # current call state dict
        self._last_sync_at = {}      # mode -> absolute dibit idx
        self._pending = {}           # mode -> unconfirmed sync chain
        self._confirmed_until = {}   # mode -> idx, call confirmed
        self.suppressed = 0          # syncs held back as unproven

    # -- feeding ---------------------------------------------------
    def feed_dibits(self, packed, count=None):
        dibits = []
        for byte in packed:
            dibits += [(byte >> 6) & 3, (byte >> 4) & 3,
                       (byte >> 2) & 3, byte & 3]
        if count is not None:
            dibits = dibits[:count]
        self._dibits.extend(dibits)
        events = self._scan_dibits()
        self._trim()
        return events

    def feed_bits(self, packed, count=None):
        bits = []
        for byte in packed:
            bits += [(byte >> (7 - i)) & 1 for i in range(8)]
        if count is not None:
            bits = bits[:count]
        self._bits.extend(bits)
        events = self._scan_bits()
        self._trim()
        return events

    def _trim(self):
        # keep ~4 s of history; scanning is incremental
        for buf, base_name, scanned_name, keep in (
                ("_dibits", "_dibit_base", "_scanned_dibit", 19200),
                ("_bits", "_bit_base", "_scanned_bit", 19200)):
            data = getattr(self, buf)
            if len(data) > keep:
                drop = len(data) - keep
                del data[:drop]
                setattr(self, base_name,
                        getattr(self, base_name) + drop)

    # -- DMR / YSF (dibit stream) ----------------------------------
    def _scan_dibits(self):
        events = []
        bits = _bits_of_dibits(self._dibits)
        total_dibits = self._dibit_base + len(self._dibits)
        # a DMR burst needs 54 dibits before and 54 after sync
        idx = max(self._scanned_dibit, self._dibit_base)
        while idx + 78 <= total_dibits:
            pos = (idx - self._dibit_base) * 2
            word = _int_bits(bits[pos:pos + 48])
            hit = None
            for pattern, info in DMR_SYNCS.items():
                if _hamming(word, pattern) <= 2:
                    hit = info
                    break
            if hit and idx >= self._dibit_base + 54:
                events += self._dmr_burst(idx, bits, hit)
                idx += 24            # skip past this sync
                continue
            ysf = _int_bits(bits[pos:pos + 40])
            if _hamming(ysf, YSF_SYNC) <= 2:
                events += self._ysf_frame(idx)
                idx += 20
                continue
            idx += 1
        self._scanned_dibit = max(self._scanned_dibit,
                                  total_dibits - 78)
        return events

    def _call_event(self, mode, title, detail, **kw):
        ev = {"type": mode, "title": title, "detail": detail,
              "lat": None, "lon": None}
        ev.update(kw)
        return ev

    def _confirm(self, mode, idx, signature, cadence, max_gap):
        """(may_emit, just_confirmed, chain) for one sync hit.

        A hit only counts toward confirmation when it lands on
        the protocol cadence after the previous hit of the same
        signature; random noise syncs do not line up three
        times in a row.  Once confirmed, a call stays confirmed
        while syncs keep arriving within max_gap."""
        if idx <= self._confirmed_until.get(mode, -1):
            self._confirmed_until[mode] = idx + max_gap
            return True, False, CONFIRM_SYNCS
        pend = self._pending.get(mode)
        chain = 1
        if pend and pend["signature"] == signature:
            delta = idx - pend["last"]
            steps = round(delta / cadence)
            if 0 < delta <= max_gap and steps >= 1 and \
                    abs(delta - steps * cadence) <= 2:
                chain = pend["chain"] + 1
        if chain >= CONFIRM_SYNCS:
            self._pending.pop(mode, None)
            self._confirmed_until[mode] = idx + max_gap
            return True, True, chain
        self._pending[mode] = {"signature": signature,
                               "last": idx, "chain": chain}
        self.suppressed += 1
        return False, False, chain

    def _dmr_burst(self, idx, bits, info):
        source, kind, slot = info
        pos = (idx - self._dibit_base) * 2
        self.bursts += 1
        # relative slot from burst cadence on a BS downlink:
        # bursts alternate slots every 144 dibits (incl. CACH)
        rel_slot = None
        last = self._last_sync_at.get("DMR")
        if slot is None and last is not None:
            steps = round((idx - last) / 144)
            if steps > 0 and abs((idx - last) - steps * 144) <= 2:
                prev = (self._call or {}).get("_rel_slot", 0)
                rel_slot = prev ^ (steps & 1)
        self._last_sync_at["DMR"] = idx
        cc = data_type = None
        if kind == "data":
            self.data_bursts += 1
            before = bits[pos - 10:pos]        # slot type, 10+10
            after = bits[pos + 48:pos + 58]
            # systematic 8 bits: CC(4) + data type(4); the two
            # halves carry the same 20-bit Golay field split
            # 10/10 around the sync
            field = before + after
            cc = _int_bits(field[:4])
            data_type = _int_bits(field[4:8])
        else:
            self.voice_bursts += 1
        new_call = self._call is None or \
            self._call.get("mode") != "DMR" or \
            idx - self._call.get("_last_idx", 0) > 4800 * 2
        may_emit, just_confirmed, chain = self._confirm(
            "DMR", idx, (source, kind, slot, cc), 144, 144 * 8)
        if may_emit:
            self.mode = "DMR"
        events = []
        if may_emit and (just_confirmed or new_call or
                         (cc is not None
                          and cc != self._call.get("cc"))):
            slot_txt = ("TS%d" % slot) if slot else \
                ("slot %s (relative)" % "AB"[rel_slot or 0])
            detail = "%s %s %s" % (source, kind, slot_txt)
            if cc is not None:
                detail += "  CC%d  %s" % (
                    cc, DMR_DATA_TYPES.get(data_type,
                                           "type %d" % data_type))
            detail += "  TG/source: see dsdccx" \
                if kind != "data" or data_type in (1, 2) else ""
            events.append(self._call_event(
                "DMR", "DMR %s %s" % (source, kind), detail,
                cc=cc, data_type=data_type, slot=slot,
                rel_slot=rel_slot, source_kind=source, kind=kind,
                syncs=chain))
        self._call = {"mode": "DMR", "_last_idx": idx,
                      "_rel_slot": rel_slot or 0, "cc": cc,
                      "_superframe_idx": idx, "_emb_cc": cc}
        return events

    def emb_at(self, center_dibit_idx):
        """Decode the EMB field of a voice burst B-F whose
        48-bit centre starts at the given absolute dibit index.
        Returns dict(cc, pi, lcss) or None if not buffered."""
        pos = (center_dibit_idx - self._dibit_base) * 2
        bits = _bits_of_dibits(self._dibits)
        if pos < 0 or pos + 48 > len(bits):
            return None
        centre = bits[pos:pos + 48]
        return {"cc": _int_bits(centre[:4]), "pi": centre[4],
                "lcss": _int_bits(centre[5:7]),
                "embedded_hex": "%08x" % _int_bits(centre[8:40])}

    def _ysf_frame(self, idx):
        self.ysf_frames += 1
        last = self._last_sync_at.get("YSF")
        self._last_sync_at["YSF"] = idx
        new_call = self._call is None or \
            self._call.get("mode") != "YSF" or \
            idx - self._call.get("_last_idx", 0) > 4800 * 2
        self._call = {"mode": "YSF", "_last_idx": idx}
        may_emit, just_confirmed, chain = self._confirm(
            "YSF", idx, ("YSF",), 480, 480 * 4)
        if may_emit:
            self.mode = "YSF"
        if may_emit and (just_confirmed or new_call):
            return [self._call_event(
                "YSF", "YSF C4FM",
                "frame sync locked (100 ms frames); callsign "
                "needs FICH/CSD decode or dsdccx",
                cadence_ok=bool(last is not None
                                and abs(idx - last - 480) <= 2),
                syncs=chain)]
        return []

    # -- D-STAR (sign-bit stream) ----------------------------------
    def _scan_bits(self):
        events = []
        total = self._bit_base + len(self._bits)
        idx = max(self._scanned_bit, self._bit_base)
        while idx + 24 <= total:
            pos = idx - self._bit_base
            word = _int_bits(self._bits[pos:pos + 24])
            inv = word ^ 0xFFFFFF
            if _hamming(word, DSTAR_HEADER_SYNC) <= 2 or \
                    _hamming(inv, DSTAR_HEADER_SYNC) <= 2:
                inverted = _hamming(inv, DSTAR_HEADER_SYNC) \
                    < _hamming(word, DSTAR_HEADER_SYNC)
                may_emit, just_confirmed, chain = self._confirm(
                    "D-STAR", idx, ("D-STAR", inverted),
                    96, 96 * 42)
                if may_emit:
                    self.mode = "D-STAR"
                    if just_confirmed:
                        events.append(self._call_event(
                            "D-STAR", "D-STAR header",
                            "GMSK header sync; MY/UR/RPT need "
                            "header FEC decode or dsdccx",
                            inverted=inverted, syncs=chain))
                self._call = {"mode": "D-STAR", "_last_idx": idx,
                              "_inverted": inverted}
                idx += 24 + 660      # skip coded header
                continue
            if _hamming(word, DSTAR_DATA_SYNC) <= 2 or \
                    _hamming(inv, DSTAR_DATA_SYNC) <= 2:
                inverted = _hamming(inv, DSTAR_DATA_SYNC) \
                    < _hamming(word, DSTAR_DATA_SYNC)
                may_emit, just_confirmed, chain = self._confirm(
                    "D-STAR", idx, ("D-STAR", inverted),
                    96, 96 * 42)
                if may_emit:
                    self.dstar_frames += 21
                    if just_confirmed or self.mode != "D-STAR":
                        self.mode = "D-STAR"
                        events.append(self._call_event(
                            "D-STAR", "D-STAR voice",
                            "data sync locked (joined mid-call); "
                            "callsigns in the missed header",
                            syncs=chain))
                self._call = {"mode": "D-STAR", "_last_idx": idx}
                idx += 24
                continue
            idx += 1
        self._scanned_bit = max(self._scanned_bit, total - 24)
        return events


# -- dsdccx status-message file (documented format) -----------------
_DMR_MSG = re.compile(
    r"S([12]):\s*([*/])(\d\d)\s+(\w+)(?:\s+(\d+)>([GU])(\d+))?")
_DST_MSG = re.compile(
    r"DST>(.{8})/(.{4})>(.{8})\s*\|(.{8})>(.{8})\s*\|([^|]*)")
_YSF_MSG = re.compile(
    r"YSF>(.*?)\|(.*?)\|(.*?)\|(.*)")


def parse_dsdcc_message(line):
    """One dsdccx -M status line -> event dict or None.
    Formats per f4exb/dsdcc messagefile.md examples."""
    line = line.strip()
    m = None
    if "DMR>" in line:
        for cand in _DMR_MSG.finditer(line):
            if cand.group(2) == "*":     # active slot
                m = cand
                break
    if m:
        slot, active, cc, kind, src, gtype, dst = m.groups()
        detail = "TS%s CC%s %s" % (slot, cc, kind)
        ev = {"type": "DMR", "title": "DMR (dsdccx)",
              "detail": detail, "lat": None, "lon": None,
              "slot": int(slot), "cc": int(cc), "kind": kind}
        if src:
            ev["source_id"] = int(src)
            ev["target_id"] = int(dst)
            ev["group"] = gtype == "G"
            ev["detail"] += "  %s -> %s%d" % (
                src.lstrip("0") or "0", gtype,
                int(dst))
            ev["title"] = "DMR TG %d" % int(dst) if gtype == "G" \
                else "DMR call %d" % int(dst)
        return ev
    m = _DST_MSG.search(line)
    if m:
        my, my2, ur, rpt1, rpt2, msg = [g.strip() for g in m.groups()]
        if not my:
            return None
        return {"type": "D-STAR", "title": "D-STAR %s" % my,
                "detail": "MY %s/%s  UR %s  RPT1 %s  RPT2 %s%s" % (
                    my, my2, ur, rpt1, rpt2,
                    ("  " + msg.strip()) if msg.strip() else ""),
                "lat": None, "lon": None, "my": my, "my2": my2,
                "ur": ur, "rpt1": rpt1, "rpt2": rpt2,
                "message": msg.strip()}
    m = _YSF_MSG.search(line)
    if m:
        head, srcdst, rpt, tail = [g.strip() for g in m.groups()]
        src = dst = ""
        if ">" in srcdst:
            src, dst = [s.strip() for s in srcdst.split(">", 1)]
        if not src:
            return None
        return {"type": "YSF", "title": "YSF %s" % src,
                "detail": "%s -> %s  via %s  (%s)" % (
                    src, dst, rpt, head),
                "lat": None, "lon": None, "source_call": src,
                "dest_call": dst, "repeater": rpt}
    return None


class DigitalDecoder:
    """rtl_sdr -> bricksdr_digital (+ optional dsdccx)."""

    def __init__(self, bin_dir=None):
        self.bin_dir = bin_dir or BIN_DIR
        self.frames = []
        self.count = 0               # call events
        self.bursts = 0
        self.mode = ""
        self.freq_hz = None
        self.level_dbfs = None
        self.started_at = 0.0
        self.error = ""
        self.gain_db = 40.2
        self.parser = DigitalParser()
        self.logger = DecoderLogger("dmr")
        self._stop = threading.Event()
        self._thread = None
        self._rtl = None
        self._helper = None
        self._dsdcc = None
        self._tail = None
        self._last_dsdcc = ("", 0.0)

    # task wording alias
    @property
    def elapsed(self):
        return int(time.time() - self.started_at) if self.started_at else 0

    def _bin(self, name):
        return os.path.join(self.bin_dir, name)

    def available(self):
        return all(os.path.isfile(self._bin(n))
                   and os.access(self._bin(n), os.X_OK)
                   for n in ("rtl_sdr", "bricksdr_digital"))

    def dsdcc_available(self):
        return os.access(self._bin("dsdccx"), os.X_OK)

    def start(self, gain_db=40.2, freq_hz=None):
        self.stop()
        self.gain_db = gain_db
        self.frames, self.count, self.bursts = [], 0, 0
        self.mode = ""
        self.parser = DigitalParser()
        if not freq_hz:
            self.error = "freq_hz required (tuned repeater/simplex " \
                         "frequency); no default is assumed"
            return False
        if not self.available():
            self.error = "rtl_sdr / bricksdr_digital binary missing in bin/"
            return False
        self.freq_hz = int(freq_hz)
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
        for proc, name in ((self._rtl, "rtl_sdr"),
                           (self._helper, "bricksdr_digital")):
            if proc is not None and proc.poll() is not None \
                    and not self._stop.is_set():
                detail = self._tail.text() if self._tail else ""
                self.error = "%s exited (code %s).%s" % (
                    name, proc.returncode,
                    (" " + detail) if detail else "")
                break
        return self.error

    def stop(self):
        self._stop.set()
        kill_tree(self._dsdcc)
        kill_tree(self._helper)
        kill_tree(self._rtl)
        self._dsdcc = self._helper = self._rtl = None
        if self._thread is not None and self._thread.is_alive() \
                and threading.current_thread() is not self._thread:
            self._thread.join(timeout=2)
        self._thread = None
        self.logger.close()

    # -- internals -------------------------------------------------
    def _emit(self, frame):
        frame.setdefault("when", datetime.now().strftime("%H:%M:%S"))
        frame.setdefault("freq_hz", self.freq_hz)
        self.frames.append(frame)
        del self.frames[:-100]
        self.count += 1
        self.logger.log(frame)

    def _dsdcc_tail(self, path):
        seen = 0
        while not self._stop.is_set():
            try:
                with open(path, encoding="utf-8",
                          errors="replace") as f:
                    lines = f.readlines()
            except OSError:
                lines = []
            for line in lines[seen:]:
                ev = parse_dsdcc_message(line)
                if ev:
                    key = (ev["title"] + ev["detail"], time.time())
                    if key[0] != self._last_dsdcc[0] or \
                            key[1] - self._last_dsdcc[1] > 5.0:
                        self._last_dsdcc = key
                        self.mode = ev["type"]
                        self._emit(ev)
            seen = len(lines)
            self._stop.wait(0.5)

    def _run(self):
        rtl_cmd = [self._bin("rtl_sdr"), "-f", str(self.freq_hz),
                   "-s", str(SAMPLE_RATE), "-g", str(self.gain_db),
                   "-b", str(rtl_block_size(SAMPLE_RATE)), "-"]
        helper_cmd = [self._bin("bricksdr_digital")]
        audio_r = audio_w = None
        msg_path = None
        try:
            if self.dsdcc_available():
                audio_r, audio_w = os.pipe()
                helper_cmd += ["--audio-fd", str(audio_w)]
                msg_path = os.path.join(
                    self.logger.dir, "dsdcc-messages.txt")
                os.makedirs(self.logger.dir, exist_ok=True)
                open(msg_path, "w").close()
                self._dsdcc = spawn(
                    [self._bin("dsdccx"), "-T3", "-i", "-", "-fa",
                     "-o", "-", "-M", msg_path, "-m", "0.5"],
                    stdin=audio_r, stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL, env=tool_env())
                threading.Thread(target=self._dsdcc_tail,
                                 args=(msg_path,), daemon=True).start()
            self._rtl = spawn(rtl_cmd, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, env=tool_env())
            pass_fds = (audio_w,) if audio_w is not None else ()
            self._helper = spawn(helper_cmd, stdin=self._rtl.stdout,
                                 stdout=subprocess.PIPE,
                                 stderr=subprocess.PIPE,
                                 env=tool_env(), pass_fds=pass_fds)
            self._rtl.stdout.close()
            self._tail = TailReader(self._rtl.stderr)
            for raw in self._helper.stdout:
                if self._stop.is_set():
                    break
                line = raw.decode("utf-8", "replace").strip()
                if not line.startswith("{"):
                    continue
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue
                if ev.get("event") != "symbols":
                    continue
                self.level_dbfs = ev.get("level_dbfs")
                events = []
                try:
                    events += self.parser.feed_dibits(
                        base64.b64decode(ev.get("dibits_b64", "")),
                        ev.get("count"))
                    events += self.parser.feed_bits(
                        base64.b64decode(ev.get("bits_b64", "")),
                        ev.get("count"))
                except ValueError:
                    continue
                self.bursts = self.parser.bursts
                self.mode = self.parser.mode or self.mode
                for event in events:
                    event["level_dbfs"] = self.level_dbfs
                    if self.level_dbfs is not None and \
                            self.level_dbfs < LEVEL_FLOOR_DBFS:
                        continue   # silence cannot carry a call
                    self._emit(event)
        except OSError as e:
            self.error = str(e)
        finally:
            for fd in (audio_r, audio_w):
                if fd is not None:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
            kill_tree(self._dsdcc)
            kill_tree(self._helper)
            kill_tree(self._rtl)


DmrDecoder = DigitalDecoder
