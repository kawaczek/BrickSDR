# -*- coding: utf-8 -*-
"""BrickSDR staging — 137 MHz weather satellites: NOAA APT +
Meteor-M LRPT detection.

Honest status (2026-12): NOAA-15/18/19 were decommissioned in
2025 (NOAA-15, the last APT transmitter, on 2025-08-19), so no
APT signal is expected any more.  The APT chain below is kept
working and synthetic-tested — it costs nothing to listen, and
it would decode any APT-like signal — but the realistic target
on 137 MHz now is Meteor-M2-3 / M2-4 LRPT (OQPSK, 72 or
80 ksym/s, on 137.9 or 137.1 MHz, operator switches without
notice).  LRPT image decoding (OQPSK demod, Viterbi, CCSDS,
JPEG-like MSU-MR) is NOT implemented: this module detects the
pass (wideband ~120 kHz hump), logs level/duration and records
IQ-rate audio WAV only for APT.  For LRPT pictures use SatDump
on a PC with a recorded IQ file (not packaged in Debian).

APT format: FM carrier, 2400 Hz subcarrier AM-modulated by the
video, 4160 words/s, 2080 words/line, 2 lines/s; each line is
two 1040-word channels (sync 39 + space 47 + image 909 +
telemetry 45).  Sync A = 4 black + 7x(W W B B) + 7 black,
sync B = 4 black + 7x(W W W B B) + 7 black (approx. tail).
The C helper (bin/bricksdr_noaa) FM-demodulates, extracts the
2400 Hz envelope at 24 kS/s and reports level + subcarrier
ratio; AptDecoder here resamples the envelope to the 4160
word/s grid, finds the line phase from the folded sync-A
correlation, tracks it line by line and builds the image.
PNG is written with a small pure-Python encoder (no PIL on
the Brick).  WAV audio is written by the helper (--wav).

Interface mirrors MeshcoreDecoder: start(gain_db) -> bool,
stop(), frames (pass events, newest last, max 100), count
(APT lines decoded), passes, started_at, elapsed, error,
poll_error(), logger.  start(gain_db, freq_hz=None, mode=None)
scans the channel list by default; a fixed freq+mode
("apt"/"meteor") listens there only.
"""
import base64
import json
import math
import os
import struct
import subprocess
import threading
import time
import zlib
from datetime import datetime

try:
    from bricksdr.config import BIN_DIR, OUT_DIR, rtl_block_size, tool_env
    from bricksdr.decoderlog import DecoderLogger
    from bricksdr.procs import TailReader, kill_tree, spawn
except ImportError:                     # staging / standalone use
    from .config import BIN_DIR, OUT_DIR, rtl_block_size, tool_env  # noqa
    from .decoderlog import DecoderLogger                           # noqa
    from .procs import TailReader, kill_tree, spawn                 # noqa

SAMPLE_RATE = 240_000
ENVELOPE_RATE = 24_000
WORD_RATE = 4160
LINE_WORDS = 2080
DWELL_S = 8.0
LOSS_S = 25.0                    # signal gone this long -> pass ends

# (freq_hz, mode, label) — Meteor first: it is what still flies.
CHANNELS = [
    (137_900_000, "meteor", "Meteor-M LRPT 137.900"),
    (137_100_000, "meteor", "Meteor-M LRPT 137.100"),
    (137_620_000, "apt", "NOAA APT 137.620 (NOAA-15, retired 2025)"),
    (137_912_500, "apt", "NOAA APT 137.9125 (NOAA-18, retired 2025)"),
    (137_100_000, "apt", "NOAA APT 137.100 (NOAA-19, retired 2025)"),
]

SYNC_A = ([0] * 4 + [1, 1, 0, 0] * 7 + [0] * 7)          # 39 words
SYNC_B = ([0] * 4 + [1, 1, 1, 0, 0] * 7 + [0] * 7)      # 39 words


def write_png_gray(path, rows, width):
    """rows: list of bytes/bytearray, each `width` long."""
    def chunk(tag, data):
        c = struct.pack(">I", len(data)) + tag + data
        return c + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
    raw = b"".join(b"\x00" + bytes(r[:width]).ljust(width, b"\x00")
                   for r in rows)
    png = (b"\x89PNG\r\n\x1a\n"
           + chunk(b"IHDR", struct.pack(">IIBBBBB", width, len(rows),
                                        8, 0, 0, 0, 0))
           + chunk(b"IDAT", zlib.compress(raw, 6))
           + chunk(b"IEND", b""))
    with open(path, "wb") as f:
        f.write(png)
    return path


class AptDecoder:
    """2400 Hz envelope samples -> APT image lines.

    Feed envelope values (0..255 bytes or floats) at
    ENVELOPE_RATE.  Lines are extracted once the folded sync-A
    correlation gives a confident phase; the phase is then
    tracked per line (search +-10 words around the prediction),
    which absorbs satellite/receiver clock offsets."""

    def __init__(self, envelope_rate=ENVELOPE_RATE):
        self.rate = envelope_rate
        self._env = []               # float envelope, trimmed
        self._env_base = 0           # absolute index of _env[0]
        self._total = 0              # absolute samples received
        self.rows = []               # list of bytearray(LINE_WORDS)
        self.phase_words = None      # float, line start in words
        self._next_line_word = None
        self.sync_score = 0.0
        self._lo = None              # contrast tracking
        self._hi = None

    # envelope -> word-rate stream with linear interpolation
    def _words(self, start_word, count):
        ratio = self.rate / WORD_RATE
        out = []
        env, base = self._env, self._env_base
        for i in range(count):
            pos = (start_word + i) * ratio - base
            j = int(pos)
            if j < 0 or j + 1 >= len(env):
                out.append(0.0)
            else:
                frac = pos - j
                out.append(env[j] * (1 - frac) + env[j + 1] * frac)
        return out

    def _total_words(self):
        return self._total * WORD_RATE / self.rate

    def _find_phase(self):
        """Fold up to 40 lines and correlate sync A; returns
        (phase_words, score) or (None, score)."""
        total = self._total_words()
        lines = int(total // LINE_WORDS)
        if lines < 6:
            return None, 0.0
        use = min(lines, 40)
        start = int(total) - use * LINE_WORDS
        folded = [0.0] * LINE_WORDS
        for ln in range(use):
            words = self._words(start + ln * LINE_WORDS, LINE_WORDS)
            for i, v in enumerate(words):
                folded[i] += v
        mean = sum(folded) / LINE_WORDS
        folded = [v - mean for v in folded]
        tmpl = [1.0 if b else -1.0 for b in SYNC_A]
        best_phase, best = None, 0.0
        norm = sum(abs(v) for v in folded) / LINE_WORDS + 1e-9
        for phase in range(LINE_WORDS):
            s = 0.0
            for k in range(39):
                s += tmpl[k] * folded[(phase + k) % LINE_WORDS]
            s /= 39.0 * norm
            if s > best:
                best, best_phase = s, phase
        # phase is relative to `start`, itself a multiple of a line
        return best_phase, best

    def feed(self, samples):
        """samples: bytes (0..255) or iterable of floats.
        Returns number of new lines decoded."""
        if isinstance(samples, (bytes, bytearray)):
            vals = [float(b) for b in samples]
        else:
            vals = [float(v) for v in samples]
        self._env.extend(vals)
        self._total += len(vals)
        # keep at most ~90 s of envelope
        keep = self.rate * 90
        if len(self._env) > keep:
            drop = len(self._env) - keep
            del self._env[:drop]
            self._env_base += drop
        new_lines = 0
        if self.phase_words is None:
            phase, score = self._find_phase()
            self.sync_score = score
            if phase is None or score < 0.35:
                return 0
            total = self._total_words()
            # first line start at/after the oldest buffered word
            oldest = self._env_base * WORD_RATE / self.rate
            start = phase
            while start + LINE_WORDS < oldest:
                start += LINE_WORDS
            while start > total - LINE_WORDS and start >= LINE_WORDS:
                start -= LINE_WORDS
            self.phase_words = float(phase)
            self._next_line_word = float(start)
        while self._next_line_word + LINE_WORDS + 12 \
                <= self._total_words():
            line_start = self._next_line_word
            # per-line phase refinement around the prediction
            best_off, best = 0, None
            for off in range(-10, 11):
                words = self._words(int(line_start) + off, 39)
                s = sum((1.0 if b else -1.0) * w
                        for b, w in zip(SYNC_A, words))
                if best is None or s > best:
                    best, best_off = s, off
            line_start += best_off
            words = self._words(int(round(line_start)), LINE_WORDS)
            self.rows.append(self._to_gray(words))
            new_lines += 1
            # track drift: next line one period after this start,
            # phase nudged by the measured offset (smoothed)
            self._next_line_word = line_start + LINE_WORDS
            self.phase_words = (self.phase_words * 0.8
                                + (line_start % LINE_WORDS) * 0.2)
        return new_lines

    def _to_gray(self, words):
        lo, hi = min(words), max(words)
        # slow contrast tracking so lines do not flicker
        self._lo = lo if self._lo is None else \
            min(lo, self._lo + (lo - self._lo) * 0.02 + 0.5)
        self._hi = hi if self._hi is None else \
            max(hi, self._hi + (hi - self._hi) * 0.02 - 0.5)
        span = max(1.0, self._hi - self._lo)
        return bytearray(
            max(0, min(255, int((w - self._lo) * 255.0 / span)))
            for w in words)

    @property
    def lines(self):
        return len(self.rows)

    def save_png(self, path):
        if not self.rows:
            return None
        return write_png_gray(path, self.rows, LINE_WORDS)


def apt_detect(level_dbfs, subcarrier_ratio):
    """APT pass heuristic from helper level events."""
    return (level_dbfs is not None and level_dbfs > -55.0
            and subcarrier_ratio is not None
            and subcarrier_ratio > 0.22)


def meteor_detect(level_dbfs, occupied_bw_hz, center_edge_db):
    """LRPT pass heuristic: a wide (~120 kHz), flat-topped hump
    well above the band edges.  Detection only — no image."""
    return (level_dbfs is not None and level_dbfs > -55.0
            and occupied_bw_hz is not None and occupied_bw_hz > 60_000
            and center_edge_db is not None and center_edge_db > 6.0)


class NoaaDecoder:
    """Scan 137 MHz channels, lock a pass, log + record it."""

    def __init__(self, bin_dir=None, out_dir=None):
        self.bin_dir = bin_dir or BIN_DIR
        self.out_dir = out_dir or OUT_DIR
        self.frames = []
        self.count = 0               # APT lines decoded
        self.passes = 0
        self.started_at = 0.0
        self.error = ""
        self.gain_db = 40.2
        self.channel = None          # (freq, mode, label)
        self.level_dbfs = None
        self.apt = AptDecoder()
        self.logger = DecoderLogger("noaa")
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
                   for n in ("rtl_sdr", "bricksdr_noaa"))

    @property
    def elapsed(self):
        return int(time.time() - self.started_at) if self.started_at else 0

    def start(self, gain_db=40.2, freq_hz=None, mode=None):
        self.stop()
        self.gain_db = gain_db
        self.frames, self.count, self.passes = [], 0, 0
        self.apt = AptDecoder()
        if not self.available():
            self.error = "rtl_sdr / bricksdr_noaa binary missing in bin/"
            return False
        if freq_hz and mode not in ("apt", "meteor"):
            mode = "meteor" if freq_hz in (137_900_000, 137_100_000) \
                else "apt"
        self._fixed = (freq_hz, mode) if freq_hz else None
        self.error = ""
        self._stop.clear()
        self.logger.start()
        self.started_at = time.time()
        self._thread = threading.Thread(target=self._manager,
                                        daemon=True)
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
            self.logger.log(frame)

    def _run_channel(self, freq_hz, mode, label):
        """Dwell on one channel; if a pass is detected, stay
        until it fades.  Returns True if a pass was recorded."""
        self.channel = (freq_hz, mode, label)
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        wav_path = os.path.join(
            self.out_dir, "noaa-%s-%s.wav" % (mode, stamp))
        png_path = os.path.join(
            self.out_dir, "noaa-apt-%s.png" % stamp)
        detected_at = None
        last_seen = None
        pass_start_lines = self.apt.lines
        deadline = time.time() + DWELL_S
        rtl_cmd = [self._bin("rtl_sdr"), "-f", str(freq_hz),
                   "-s", str(SAMPLE_RATE), "-g", str(self.gain_db),
                   "-b", str(rtl_block_size(SAMPLE_RATE)), "-"]
        helper_cmd = [self._bin("bricksdr_noaa"), "--mode", mode]
        if mode == "apt":
            os.makedirs(self.out_dir, exist_ok=True)
            helper_cmd += ["--wav", wav_path]
        try:
            self._rtl = spawn(rtl_cmd, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, env=tool_env())
            self._helper = spawn(helper_cmd, stdin=self._rtl.stdout,
                                 stdout=subprocess.PIPE,
                                 stderr=subprocess.PIPE, env=tool_env())
            self._rtl.stdout.close()
            self._tail = TailReader(self._rtl.stderr)
            for raw in self._helper.stdout:
                if self._stop.is_set():
                    break
                now = time.time()
                if detected_at is None and now > deadline:
                    break
                if detected_at is not None \
                        and now - last_seen > LOSS_S:
                    break
                line = raw.decode("utf-8", "replace").strip()
                if not line.startswith("{"):
                    continue
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue
                if ev.get("event") == "envelope" and mode == "apt":
                    try:
                        env = base64.b64decode(ev.get("b64", ""))
                    except ValueError:
                        continue
                    new = self.apt.feed(env)
                    self.count += new
                    if new and self.apt.lines % 120 < new:
                        self.apt.save_png(png_path)
                    continue
                if ev.get("event") != "level":
                    continue
                self.level_dbfs = ev.get("level_dbfs")
                seen = apt_detect(ev.get("level_dbfs"),
                                  ev.get("subcarrier_ratio")) \
                    if mode == "apt" else meteor_detect(
                        ev.get("level_dbfs"),
                        ev.get("occupied_bw_hz"),
                        ev.get("center_edge_db"))
                if seen:
                    last_seen = now
                    if detected_at is None:
                        detected_at = now
                        self.passes += 1
                        self._emit({
                            "type": mode, "title": label + " — pass",
                            "detail": "level %.1f dBFS%s" % (
                                ev.get("level_dbfs") or 0,
                                "" if mode == "apt" else
                                ", occupied %.0f kHz (detection "
                                "only, no LRPT image)"
                                % ((ev.get("occupied_bw_hz") or 0)
                                   / 1000)),
                            "freq_hz": freq_hz,
                            "level_dbfs": ev.get("level_dbfs"),
                            "lat": None, "lon": None})
        except OSError as e:
            self.error = str(e)
        finally:
            kill_tree(self._helper)
            kill_tree(self._rtl)
            self._helper = self._rtl = None
        if detected_at is not None:
            lines = self.apt.lines - pass_start_lines
            if mode == "apt" and lines:
                self.apt.save_png(png_path)
            self._emit({
                "type": mode, "title": label + " — pass end",
                "detail": "%.0f s, %d APT lines%s" % (
                    (last_seen or detected_at) - detected_at, lines,
                    (", PNG " + os.path.basename(png_path))
                    if mode == "apt" and lines else ""),
                "freq_hz": freq_hz, "lat": None, "lon": None,
                "duration_s": round(
                    (last_seen or detected_at) - detected_at, 1),
                "lines": lines,
                "png": png_path if mode == "apt" and lines else "",
                "wav": wav_path if mode == "apt" else ""})
            return True
        if mode == "apt":
            try:
                os.remove(wav_path)      # dwell noise, not a pass
            except OSError:
                pass
        return False

    def _manager(self):
        while not self._stop.is_set():
            if self._fixed:
                freq, mode = self._fixed
                self._run_channel(freq, mode, "%.4f MHz %s"
                                  % (freq / 1e6, mode.upper()))
                if not self._stop.is_set():
                    self._stop.wait(2.0)
                continue
            for freq, mode, label in CHANNELS:
                if self._stop.is_set():
                    break
                self._run_channel(freq, mode, label)
