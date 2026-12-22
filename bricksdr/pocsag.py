# -*- coding: utf-8 -*-
"""BrickSDR — POCSAG decoder (512/1200/2400 baud, BCH(31,21)).

The DSP lives in the C helper bin/bricksdr_afsk (mode "pocsag"):
rtl_sdr at 250 kS/s feeds it uint8 IQ, it FM-demodulates, slices
the FSK baseband with CFO tracking, recovers the bit clock at
all three baud rates, hunts the sync codeword in both
polarities and prints one JSON line per batch of 16 codewords
(BCH-corrected, up to 2 bit errors each).  Here we run that
pipeline and assemble pages: RIC + function + numeric (BCD) or
alphanumeric (7-bit ASCII) text.

Frequencies: the only POCSAG channel verified for Poland is
the amateur DAPNET network on 439.9875 MHz.  The often-quoted
466.075/466.175/466.231 MHz channels are French Alphapage /
German public paging, not Polish (see CHANNELS) — they stay in
the scan list as labelled candidates for border areas, and
start(freq_hz=...) accepts any channel.  Poland's 1990s
commercial POCSAG networks (Metro-Bip, Telepage, EasyCall)
are long gone; no current Polish commercial channel was found.

Privacy: POCSAG paging content can be private correspondence
in some jurisdictions.  DAPNET is amateur traffic sent in the
clear for anyone to receive; for other channels the operator
is responsible for local law.  Logs stay local (logs/ is
gitignored), like the MeshCore frame log.
"""
import json
import os
import select
import subprocess
import threading
import time
from datetime import datetime

try:                                    # integrated: bricksdr/pocsag.py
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

POCSAG_RATE = 250_000
HELPER = os.environ.get("BRICKSDR_AFSK_BIN",
                        os.path.join(BIN_DIR, "bricksdr_afsk"))
IDLE_CW = 0x7A89C197
NUMERIC_CHARS = "0123456789*U -)("     # CCIR 584 numeric charset

# (freq_hz, label, verified_for_poland)
CHANNELS = [
    (439_987_500, "DAPNET amateur paging (PL)", True),
    (466_075_000, "466.075 public paging DE / Alphapage FR", False),
    (465_970_000, "465.970 public paging DE", False),
    (466_175_000, "466.175 Alphapage FR", False),
    (466_231_250, "466.231 Alphapage FR", False),
]
DEFAULT_FREQ = CHANNELS[0][0]


def _rev(value, bits):
    out = 0
    for _ in range(bits):
        out = (out << 1) | (value & 1)
        value >>= 1
    return out


def decode_numeric(data_bits):
    """Concatenated 20-bit message fields -> numeric text.
    4-bit BCD symbols, LSB first within each symbol."""
    chars = []
    for i in range(0, len(data_bits) - 3, 4):
        nibble = 0
        for b in data_bits[i:i + 4]:
            nibble = (nibble << 1) | b
        chars.append(NUMERIC_CHARS[_rev(nibble, 4)])
    return "".join(chars).rstrip(" ")


def decode_alpha(data_bits):
    """Concatenated 20-bit message fields -> alphanumeric text.
    7-bit ASCII, LSB first, chars may straddle codewords."""
    chars = []
    for i in range(0, len(data_bits) - 6, 7):
        value = 0
        for b in data_bits[i:i + 7]:
            value = (value << 1) | b
        chars.append(chr(_rev(value, 7)))
    return "".join(chars).rstrip(" \x00")


class PocsagAssembler:
    """Codeword batches -> completed pages.

    A page starts at an address codeword, collects following
    message codewords (possibly across batches) and ends at an
    idle codeword, the next address, or flush() (timeout/stop).
    Function bits: 0 = numeric, 3 = alphanumeric per CCIR 584;
    1/2 are tone-only in the standard but some networks send
    text anyway, so those get a printable-text heuristic."""

    def __init__(self, force_type=None):
        self.force_type = force_type    # "numeric" / "alpha" / None
        self.pending = None

    def _finish(self):
        page, self.pending = self.pending, None
        if page is None:
            return None
        bits = page.pop("bits")
        if not bits:
            page["msg_type"] = "tone"
            page["text"] = ""
        elif self.force_type == "numeric" or (
                self.force_type is None and page["function"] == 0):
            page["msg_type"] = "numeric"
            page["text"] = decode_numeric(bits)
        elif self.force_type == "alpha" or page["function"] == 3:
            page["msg_type"] = "alpha"
            page["text"] = decode_alpha(bits)
        else:                           # function 1/2 with payload
            alpha = decode_alpha(bits)
            printable = sum(32 <= ord(c) < 127 for c in alpha)
            if alpha and printable >= 0.9 * len(alpha):
                page["msg_type"], page["text"] = "alpha", alpha
            else:
                page["msg_type"] = "numeric"
                page["text"] = decode_numeric(bits)
        page["title"] = "RIC %d" % page["ric"]
        page["detail"] = page["text"] or "(tone only)"
        return page

    def flush(self):
        page = self._finish()
        return [page] if page else []

    def feed_batch(self, codewords, errors=None, baud=None,
                   freq_hz=None, level_dbfs=None):
        """One batch of 16 codewords -> list of completed pages."""
        done = []
        errors = errors or [0] * len(codewords)
        for idx, cw in enumerate(codewords):
            if errors[idx] < 0:
                continue                # uncorrectable: skip word
            if cw == IDLE_CW:
                done += self.flush()
            elif cw >> 31 == 0:         # address codeword
                done += self.flush()
                frame = idx // 2        # 8 frames of 2 codewords
                self.pending = {
                    "ric": (((cw >> 13) & 0x3FFFF) << 3) | frame,
                    "function": (cw >> 11) & 0x03,
                    "baud": baud, "freq_hz": freq_hz,
                    "level_dbfs": level_dbfs,
                    "errors_corrected": max(errors[idx], 0),
                    "bits": [],
                }
            elif self.pending is not None:      # message codeword
                data = (cw >> 11) & 0xFFFFF
                self.pending["bits"] += [
                    (data >> (19 - i)) & 1 for i in range(20)]
                self.pending["errors_corrected"] += max(errors[idx], 0)
        return done


class PocsagDecoder:
    """rtl_sdr -> bricksdr_afsk pocsag pipeline -> page list.
    Same interface as MeshcoreDecoder, plus optional channel
    scanning.  Scanning restarts rtl_sdr per channel and will
    miss bursts on other channels (a 512-baud preamble alone
    is 1.1 s); a fixed channel is the reliable mode."""

    def __init__(self):
        self.rtl = None
        self.helper = None
        self.thread = None
        self.frames = []         # newest last, dicts for the UI
        self.count = 0           # completed pages
        self.batches = 0
        self.started_at = 0.0
        self.error = ""
        self.tail = None
        self.gain_db = 40.2
        self.freq_hz = DEFAULT_FREQ
        self.scanning = False
        self.logger = DecoderLogger("pocsag")
        self._stop = threading.Event()
        self._assembler = PocsagAssembler()

    @staticmethod
    def available():
        return os.path.isfile(HELPER) and os.access(HELPER, os.X_OK)

    @property
    def elapsed(self):
        return int(time.time() - self.started_at) if self.started_at else 0

    def start(self, gain_db=40.2, freq_hz=None, scan=False,
              dwell_s=30.0, channels=None):
        """freq_hz=None -> DAPNET 439.9875 MHz.  scan=True cycles
        CHANNELS (or `channels`, a list of freq_hz) with dwell_s
        per channel."""
        self.stop()
        self.gain_db = gain_db
        self.scanning = bool(scan)
        self.frames = []
        self.count = 0
        self.batches = 0
        self._assembler = PocsagAssembler()
        if not self.available():
            self.error = "bricksdr_afsk binary missing in bin/"
            return False
        if scan:
            freqs = channels or [c[0] for c in CHANNELS]
        else:
            freqs = [freq_hz or DEFAULT_FREQ]
        self.freq_hz = freqs[0]
        self._stop.clear()
        self.error = ""
        self.logger.start()
        self.started_at = time.time()
        self.thread = threading.Thread(
            target=self._run, args=(freqs, dwell_s), daemon=True)
        self.thread.start()
        return True

    def poll_error(self):
        if self.error:
            return self.error
        if not self.scanning:
            for proc, name in ((self.rtl, "rtl_sdr"),
                               (self.helper, "bricksdr_afsk")):
                if proc is not None and proc.poll() is not None:
                    detail = self.tail.text() if self.tail else ""
                    self.error = ("%s exited (code %s) — dongle in "
                                  "use or unplugged.%s"
                                  % (name, proc.returncode,
                                     (" " + detail) if detail else ""))
                    break
        return self.error

    def stop(self):
        self._stop.set()
        helper, self.helper = self.helper, None
        rtl, self.rtl = self.rtl, None
        kill_tree(helper)
        kill_tree(rtl)
        self.logger.close()
        if self.thread is not None and self.thread.is_alive():
            self.thread.join(timeout=1.5)
        self.thread = None

    # -- pipeline ------------------------------------------------

    def _spawn_pipeline(self, freq_hz):
        rtl_cmd = [os.path.join(BIN_DIR, "rtl_sdr"),
                   "-f", str(freq_hz), "-s", str(POCSAG_RATE),
                   "-g", str(self.gain_db),
                   "-b", str(rtl_block_size(POCSAG_RATE)), "-"]
        self.rtl = spawn(rtl_cmd, stdout=subprocess.PIPE,
                         stderr=subprocess.PIPE, env=tool_env())
        self.helper = spawn([HELPER, "pocsag"],
                            stdin=self.rtl.stdout,
                            stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, env=tool_env())
        self.rtl.stdout.close()
        self.tail = TailReader(self.rtl.stderr)
        self.freq_hz = freq_hz

    def _kill_pipeline(self):
        helper, self.helper = self.helper, None
        rtl, self.rtl = self.rtl, None
        kill_tree(helper)
        kill_tree(rtl)

    def _emit(self, pages):
        for page in pages:
            page["when"] = datetime.now().strftime("%H:%M:%S")
            self.frames.append(page)
            del self.frames[:-100]
            self.logger.log(page)
            self.count += 1

    def _run(self, freqs, dwell_s):
        idx = 0
        while not self._stop.is_set():
            freq = freqs[idx % len(freqs)]
            idx += 1
            try:
                self._spawn_pipeline(freq)
            except OSError as e:
                self.error = str(e)
                return
            deadline = time.time() + dwell_s if self.scanning else None
            self._read_helper(freq, deadline)
            self._emit(self._assembler.flush())
            self._kill_pipeline()
            if not self.scanning:
                return

    def _read_helper(self, freq, deadline):
        """Read helper JSON lines; flush a pending page after
        2 s without a batch (transmitter went quiet)."""
        fd = self.helper.stdout.fileno()
        buf = b""
        last_batch = time.time()
        while not self._stop.is_set():
            if deadline and time.time() >= deadline:
                return
            if self.helper.poll() is not None:
                return
            ready, _, _ = select.select([fd], [], [], 0.25)
            if not ready:
                if time.time() - last_batch > 2.0:
                    self._emit(self._assembler.flush())
                    last_batch = time.time()
                continue
            chunk = os.read(fd, 65536)
            if not chunk:
                return
            buf += chunk
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                self._handle_line(line, freq)
                last_batch = time.time()

    def _handle_line(self, raw, freq):
        line = raw.decode("utf-8", "replace").strip()
        if not line.startswith("{"):
            return
        try:
            ev = json.loads(line)
        except ValueError:
            return
        if ev.get("event") != "batch":
            return
        self.batches += 1
        pages = self._assembler.feed_batch(
            ev.get("codewords", []), ev.get("errors"),
            baud=ev.get("baud"), freq_hz=freq,
            level_dbfs=ev.get("level_dbfs"))
        for page in pages:
            page["inverted"] = ev.get("inverted")
            page["cfo_hz"] = ev.get("cfo_hz")
            page["dev_hz"] = ev.get("dev_hz")
        self._emit(pages)
