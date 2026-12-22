# -*- coding: utf-8 -*-
"""BrickSDR — SDR layer: waterfall palette and a single IQ stream.

Main path: rtl_sdr -> C helper (demod.IqHelper), which uses the
same samples to compute the waterfall FFT-512 and demodulate
WFM/NFM/AM audio with a channel filter of adjustable width. Python
only receives finished spectrum lines every 60 ms (peak-hold of 2 ->
about 8 lines/s), so it does not choke the GIL like the old FFT
reader in Python. That old reader remains as a fallback in case the
helper binary is missing (then audio is unavailable, but the
waterfall works). Only the UI thread touches the pygame surface
(apply_pending).
"""
import array
import collections
import math
import os
import select
import struct
import subprocess
import threading
import time

import pygame

from .config import (BIN_DIR, FFT_N, SAMPLE_RATE, SAMPLE_RATE_SLOW,
                     WF_FLOOR_DEFAULT, WF_ROW_HEIGHTS,
                     dongle_usb_speed, rtl_block_size, tool_env)
from .demod import IqHelper, helper_available
from .rds import RdsState
from .procs import TailReader, kill_tree, spawn

# ---------- iterative FFT, precomputed tables ----------
_FFT_REV = []
_FFT_TW = []


def _fft_init(n):
    global _FFT_REV, _FFT_TW
    bits = n.bit_length() - 1
    _FFT_REV = [int(format(i, "0%db" % bits)[::-1], 2) for i in range(n)]
    _FFT_TW = []
    length = 2
    while length <= n:
        half = length // 2
        _FFT_TW.append([complex(math.cos(-2 * math.pi * k / length),
                                math.sin(-2 * math.pi * k / length))
                        for k in range(half)])
        length *= 2


_fft_init(FFT_N)
_WINDOW = [0.5 - 0.5 * math.cos(2 * math.pi * i / (FFT_N - 1))
           for i in range(FFT_N)]


def fft_mag_db(iq_bytes):
    """IQ uint8 (I,Q,...) -> list of dB values after FFT, fftshift, length FFT_N."""
    n = FFT_N
    a = [0j] * n
    rev = _FFT_REV
    win = _WINDOW
    for i in range(n):
        a[rev[i]] = complex((iq_bytes[2 * i] - 127.5) * win[i],
                            (iq_bytes[2 * i + 1] - 127.5) * win[i])
    length = 2
    stage = 0
    while length <= n:
        half = length // 2
        tw = _FFT_TW[stage]
        for base in range(0, n, length):
            for k in range(half):
                u = a[base + k]
                v = a[base + k + half] * tw[k]
                a[base + k] = u + v
                a[base + k + half] = u - v
        length *= 2
        stage += 1
    half = n // 2
    out = [0.0] * n
    for i in range(n):
        c = a[(i + half) % n]
        out[i] = 10.0 * math.log10(c.real * c.real + c.imag * c.imag + 1e-9)
    return out


# waterfall palette like SDR#: navy -> blue -> cyan -> green
# -> yellow -> orange -> red
def _build_palette():
    stops = [(0.0, (0, 0, 24)), (0.18, (0, 0, 110)), (0.35, (0, 70, 200)),
             (0.5, (0, 190, 220)), (0.65, (0, 210, 90)),
             (0.8, (240, 230, 40)), (0.92, (250, 130, 20)),
             (1.0, (255, 30, 20))]
    pal = []
    for i in range(256):
        t = i / 255.0
        for j in range(len(stops) - 1):
            if stops[j][0] <= t <= stops[j + 1][0]:
                f = (t - stops[j][0]) / (stops[j + 1][0] - stops[j][0])
                c0, c1 = stops[j][1], stops[j + 1][1]
                pal.append(tuple(int(c0[k] + (c1[k] - c0[k]) * f)
                                 for k in range(3)))
                break
    return pal


PALETTE = _build_palette()


class WaterfallStream:
    """rtl_sdr stream -> waterfall lines on a pygame surface.

    Public attributes: surface, spec_line (latest dB line), noise_db,
    lines (counter), fps (lines/s), paused.
    """

    def __init__(self):
        self.proc = None            # rtl_sdr (fallback) or helper alias
        self.helper = IqHelper()
        self.mode = "off"
        self.bandwidth = 0
        self.audio_error = ""
        self.audio_peak = 0         # PCM peak from the latest spectrum record
        self.audio_peak_max = 0
        self.channel_db = None      # filtered channel level, dBFS (BSQ1)
        self.squelch_open = True    # squelch gate state from the helper
        self.thread = None
        self.stop_event = threading.Event()
        self.surface = None
        self.spec_line = None
        self.noise_db = None        # median of the full FFT line (S-meter)
        self.display_noise_db = None  # median of the zoomed crop (UI scale)
        self.view_span = SAMPLE_RATE  # visible window width, Hz (zoom)
        self.floor_db = WF_FLOOR_DEFAULT  # waterfall floor above noise
        self.row_height = WF_ROW_HEIGHTS[0]  # px per spectrum line
        self.lines = 0
        self.line_seq = 0          # grows with every line (UI spectrum cache)
        self.queued_seq = 0        # grows when a line is queued for the UI
                                   # (lets the UI skip unchanged redraws)
        self.fps = 0.0
        self.paused = False
        self._times = []
        self.error = ""
        self.stderr_tail = None
        self.started_at = 0.0
        self.last_line_at = 0.0
        self._span = 42.0
        self.sample_rate = SAMPLE_RATE
        self.freq = 0
        self._pending = collections.deque(maxlen=6)   # lines for the UI thread
        self.rds = RdsState()       # PS/RT from the helper's BRD1 records

    def ensure_surface(self, width, height):
        if self.surface is None or self.surface.get_size() != (width, height):
            old = self.surface
            self.surface = pygame.Surface((width, height))
            self.surface.fill((5, 5, 20))
            if old is not None:
                self.surface.blit(old, (0, 0))
        return self.surface

    def clear_history(self):
        """Zoom change: old waterfall rows were drawn at the old
        window width, so drop them instead of stretching history."""
        self._pending.clear()
        self.spec_line = None
        self.noise_db = None
        self.display_noise_db = None
        self._times = []
        self.fps = 0.0
        self._span = 42.0
        self.line_seq += 1          # invalidate the UI spectrum cache
        if self.surface is not None:
            self.surface.fill((5, 5, 20))

    def rescale_history(self, ratio):
        """Zoom without a stream restart: rescale the existing
        waterfall rows to the new window (center crop when zooming
        in, shrink into the center when zooming out) instead of
        blanking the screen. One C-level scale, no per-pixel loop.
        The spectrum line stays valid — same stream, new crop."""
        self.line_seq += 1          # invalidate the UI spectrum cache
        wf = self.surface
        if wf is None or ratio <= 0 or abs(ratio - 1.0) < 0.01:
            return
        w, h = wf.get_size()
        if ratio < 1.0:             # zoom in: center crop, stretch
            cw = max(8, int(w * ratio))
            crop = wf.subsurface(((w - cw) // 2, 0, cw, h)).copy()
            wf.blit(pygame.transform.scale(crop, (w, h)), (0, 0))
        else:                       # zoom out: shrink into center
            nw = max(8, int(w / ratio))
            shrunk = pygame.transform.scale(wf.copy(), (nw, h))
            wf.fill((5, 5, 20))
            wf.blit(shrunk, ((w - nw) // 2, 0))

    def set_row_height(self, row_height):
        """Waterfall speed: pixels drawn for each spectrum line.

        Existing history is rescaled vertically in place (anchored
        at the newest row on top) instead of being cleared, so a
        packet already on screen stretches/shrinks with the new
        setting. One C-level surface scale, no per-pixel loop."""
        row_height = max(1, int(row_height))
        if row_height == self.row_height:
            return self.row_height
        old_height = self.row_height
        self.row_height = row_height
        self.line_seq += 1          # invalidate the UI spectrum cache
        wf = self.surface
        if wf is not None:
            w, h = wf.get_size()
            scaled_h = max(1, int(round(h * row_height
                                        / float(old_height))))
            scaled = pygame.transform.scale(wf.copy(), (w, scaled_h))
            wf.fill((5, 5, 20))
            wf.blit(scaled, (0, 0))  # crop bottom when stretching
        return self.row_height

    def crop_bounds(self):
        """(start_bin, bin_count) of the visible center crop."""
        frac = min(1.0, self.view_span / float(self.sample_rate)) \
            if self.sample_rate else 1.0
        count = max(8.0, FFT_N * frac)
        return (FFT_N - count) / 2.0, count

    def start(self, freq_hz, gain_db, mode="off", bandwidth_hz=200000,
              sample_rate=None, squelch_db=None, pcm_sink=None,
              view_span=None):
        self.stop()
        if sample_rate is None:
            speed = dongle_usb_speed()
            sample_rate = SAMPLE_RATE_SLOW if (speed and speed < 480) \
                else SAMPLE_RATE
        self.sample_rate = sample_rate
        # visible window can be narrower than the physical stream
        # (display crop), never wider
        self.view_span = min(view_span or sample_rate, sample_rate)
        self.freq = freq_hz
        self.rds.clear(freq_hz)
        self.mode = mode
        self.bandwidth = bandwidth_hz
        self.error = ""
        self.audio_error = ""
        self.audio_peak = 0
        self.audio_peak_max = 0
        self.channel_db = None
        self.squelch_open = True
        self.started_at = time.time()
        self.last_line_at = 0.0
        self.stop_event.clear()

        if helper_available():
            if not self.helper.start(freq_hz, gain_db, mode,
                                     bandwidth_hz, sample_rate,
                                     squelch_db=squelch_db,
                                     pcm_sink=pcm_sink):
                self.error = self.helper.error
                return False
            self.proc = self.helper.rtl_proc
            self.stderr_tail = self.helper.rtl_tail
            self.thread = threading.Thread(target=self._spec_reader,
                                           daemon=True)
            self.thread.start()
            return True

        # Fallback without the helper: Python FFT waterfall, no audio.
        if mode != "off":
            self.audio_error = ("Missing bricksdr_iq binary — %s audio "
                                "unavailable, waterfall works." % mode)
        cmd = [os.path.join(BIN_DIR, "rtl_sdr"), "-f", str(freq_hz),
               "-s", str(sample_rate), "-g", str(gain_db),
               "-b", str(rtl_block_size(sample_rate)), "-"]
        try:
            self.proc = spawn(
                cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                env=tool_env())
        except OSError as e:
            self.error = "Failed to start rtl_sdr: %s" % e
            return False
        self.stderr_tail = TailReader(self.proc.stderr)
        self.thread = threading.Thread(target=self._reader, daemon=True)
        self.thread.start()
        return True

    def stop(self):
        """Called from the application's worker thread, not the UI loop."""
        self.stop_event.set()
        self.helper.stop()
        proc, self.proc = self.proc, None
        # in helper mode rtl_sdr was already killed by helper.stop(); kill_tree
        # on the reaped process is a safe no-op (reap)
        kill_tree(proc)
        if self.thread is not None and self.thread.is_alive():
            self.thread.join(timeout=0.3)
        self.thread = None
        self._pending.clear()

    def poll_error(self):
        """Detect a dead/stalled stream; readable error for the UI.
        aplay dying is not fatal: audio_error, the waterfall keeps working."""
        if self.helper.helper_proc is not None or self.helper.error:
            self.helper.poll_error()
            if self.helper.audio_error:
                self.audio_error = self.helper.audio_error
            if self.helper.error and not self.error:
                self.error = self.helper.error
        if self.error or self.proc is None:
            return self.error
        rc = self.proc.poll()
        now = time.time()
        if rc is not None:
            detail = self.stderr_tail.text() if self.stderr_tail else ""
            self.error = ("rtl_sdr exited (code %s). The dongle may be "
                          "busy with another process or unplugged.%s"
                          % (rc, (" " + detail) if detail else ""))
            self.proc = None            # poll() already reaped the status
        elif self.started_at and now - self.started_at > 4 and \
                self.last_line_at < self.started_at:
            detail = self.stderr_tail.text() if self.stderr_tail else ""
            speed = dongle_usb_speed()
            hint = ""
            if speed is not None and speed < 480:
                hint = (" USB only %d Mb/s (full-speed, should be 480) — "
                        "replug the dongle, loose connector." % speed)
            self.error = ("No samples from rtl_sdr for %d s — the dongle may be "
                          "busy with another process.%s%s"
                          % (int(now - self.started_at), hint,
                             (" " + detail) if detail else ""))
        return self.error

    def _spec_reader(self):
        """Records from the C helper over the spectrum pipe: BSP1 (FFT-512
        spectrum + PCM peak) and BRD1 (RDS: PS/RT/PI). Peak-hold of 2
        spectrum records -> about 8 lines/s as before."""
        fd = self.helper.spec_r
        if fd is None:
            return
        record_len = 8 + FFT_N * 2
        buf = bytearray()
        acc = None
        acc_n = 0
        while not self.stop_event.is_set():
            try:
                ready, _, _ = select.select([fd], [], [], 0.2)
            except (OSError, ValueError):
                break
            if not ready:
                continue
            try:
                data = os.read(fd, 65536)
            except OSError:
                data = b""
            if not data:
                break
            buf += data
            while len(buf) >= 6:
                magic = bytes(buf[:4])
                if magic == b"BSQ1":
                    if len(buf) < 8:
                        break
                    self.channel_db = \
                        struct.unpack_from("<h", buf, 4)[0] / 10.0
                    self.squelch_open = bool(buf[6])
                    del buf[:8]
                    continue
                if magic == b"BRD1":
                    length = struct.unpack_from("<H", buf, 4)[0]
                    if length > 512:
                        del buf[:4]
                        continue
                    if len(buf) < 6 + length:
                        break
                    payload = bytes(buf[6:6 + length])
                    del buf[:6 + length]
                    self.rds.feed(payload)
                    continue
                if magic != b"BSP1":
                    # resync after any garbage in the pipe:
                    # jump to the nearest known record
                    idxs = [i for i in (buf.find(b"BSP1", 1),
                                        buf.find(b"BRD1", 1),
                                        buf.find(b"BSQ1", 1)) if i > 0]
                    if not idxs:
                        del buf[:-3]    # keep a possible start of the magic
                        break
                    del buf[:min(idxs)]
                    continue
                if len(buf) < record_len:
                    break
                record = bytes(buf[:record_len])
                del buf[:record_len]
                bins, peak = struct.unpack_from("<HH", record, 4)
                if bins != FFT_N:
                    continue
                self.audio_peak = peak
                if peak > self.audio_peak_max:
                    self.audio_peak_max = peak
                values = struct.unpack_from("<%dh" % FFT_N, record, 8)
                line = [v / 10.0 for v in values]
                if self.paused:
                    acc = None
                    acc_n = 0
                    continue
                if acc is None:
                    acc = line
                    acc_n = 1
                else:
                    for i in range(FFT_N):
                        if line[i] > acc[i]:
                            acc[i] = line[i]
                    acc_n += 1
                if acc_n >= 2:
                    self._pending.append(acc)
                    self.queued_seq += 1
                    acc = None
                    acc_n = 0

    def _reader(self):
        """Clock-paced reader: FFT every 60 ms, the rest of the samples
        discarded. Without this the FFT churned nonstop and choked
        the UI (GIL)."""
        proc = self.proc
        fd = proc.stdout.fileno()
        block = FFT_N * 2
        buf = bytearray()
        acc = None
        acc_n = 0
        next_fft = 0.0
        while not self.stop_event.is_set():
            timeout = max(0.0, min(0.05, next_fft - time.time()))
            try:
                ready, _, _ = select.select([fd], [], [], timeout)
            except (OSError, ValueError):
                break
            if ready:
                try:
                    data = os.read(fd, 65536)
                except OSError:
                    data = b""
                if not data:
                    if not self.stop_event.is_set() and not self.error:
                        detail = self.stderr_tail.text() \
                            if self.stderr_tail else ""
                        self.error = ("rtl_sdr stream broken — dongle "
                                      "busy or unplugged.%s"
                                      % ((" " + detail) if detail else ""))
                    break
                if len(data) >= block:
                    buf = bytearray(data[-block * 2:])
                else:
                    buf += data
                    if len(buf) > 262144:   # keep only the fresh tail
                        del buf[:-65536]
            now = time.time()
            if now < next_fft or len(buf) < block:
                continue
            next_fft = now + 0.06
            if self.paused:
                buf.clear()
                continue
            line = fft_mag_db(bytes(buf[-block:]))
            buf.clear()
            if acc is None:
                acc = line[:]
                acc_n = 1
            else:
                for i in range(FFT_N):
                    if line[i] > acc[i]:
                        acc[i] = line[i]
                acc_n += 1
            if acc_n >= 2:
                self._pending.append(acc)
                self.queued_seq += 1
                acc = None
                acc_n = 0

    def apply_pending(self, width, height):
        """UI thread: move finished lines onto the waterfall surface.
        pygame is not thread-safe, so the reader never touches the surface."""
        surface = self.ensure_surface(width, height)
        # Never let a backlog spiral: if the UI fell behind, drop
        # stale lines and draw only the newest two.
        while len(self._pending) > 2:
            self._pending.popleft()
        while self._pending:
            self._push_line(self._pending.popleft())
        return surface

    def _push_line(self, line_db):
        self.spec_line = line_db
        ordered = sorted(line_db)
        self.noise_db = ordered[len(ordered) // 2]
        start_bin, bin_count = self.crop_bounds()
        crop = line_db[int(start_bin):int(start_bin + bin_count) + 1]
        crop_ordered = sorted(crop)
        self.display_noise_db = crop_ordered[len(crop_ordered) // 2]
        self.line_seq += 1
        self.last_line_at = time.time()
        self.error = ""      # lines are flowing = stream is alive
        wf = self.surface
        if wf is not None:
            w, _h = wf.get_size()
            wf.scroll(0, self.row_height)
            # Floor/contrast: bins below noise median + floor_db
            # draw as background — no noise carpet, stations stand
            # out. Auto-range above the floor, span smoothed so the
            # scale does not jump every line.
            lo = self.display_noise_db + self.floor_db
            target = max(18.0, min(42.0, max(crop) - lo + 10.0))
            self._span += (target - self._span) * 0.15
            span = self._span
            # One pixel per FFT bin in the crop (<=512, far fewer
            # zoomed in), scaled to the surface width in C — the old
            # per-screen-pixel Python loop cost ~17 ms per line.
            n = len(crop)
            row = array.array("B", bytes(n * 3))
            pal = PALETTE
            for i, v in enumerate(crop):
                if v <= lo:
                    row[i * 3] = 5
                    row[i * 3 + 1] = 5
                    row[i * 3 + 2] = 20
                    continue
                t = int((v - lo) / span * 255)
                if t > 255:
                    t = 255
                r, g, bl = pal[t]
                row[i * 3] = r
                row[i * 3 + 1] = g
                row[i * 3 + 2] = bl
            img = pygame.image.frombuffer(row.tobytes(), (n, 1), "RGB")
            if n != w or self.row_height != 1:
                # C-level scale stretches the row vertically too,
                # so taller rows cost no Python pixel loop.
                img = pygame.transform.scale(img, (w, self.row_height))
            wf.blit(img, (0, 0))
        self.lines += 1
        now = time.time()
        self._times.append(now)
        self._times = [t for t in self._times if now - t < 3.0]
        if len(self._times) > 1:
            self.fps = (len(self._times) - 1) / (self._times[-1] - self._times[0])

def parse_rtl_power_csv(path):
    """rtl_power CSV -> (freqs_mhz, peak_db, noise_db) or None.
    Peak-hold across bins — packet traffic does not get lost in the average."""
    bins = {}
    try:
        with open(path) as f:
            for line in f:
                parts = [p.strip() for p in line.split(",")]
                if len(parts) < 7:
                    continue
                try:
                    low = float(parts[2])
                    step = float(parts[4])
                    values = [float(v) for v in parts[6:] if v]
                except ValueError:
                    continue
                for i, v in enumerate(values):
                    freq = low + i * step
                    if freq not in bins or v > bins[freq]:
                        bins[freq] = v
    except OSError:
        return None
    if not bins:
        return None
    freqs = sorted(bins)
    peak = [bins[f] for f in freqs]
    ordered = sorted(peak)
    noise = ordered[len(ordered) // 2]
    return [f / 1e6 for f in freqs], peak, noise
