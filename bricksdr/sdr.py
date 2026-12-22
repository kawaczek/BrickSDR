# -*- coding: utf-8 -*-
"""BrickSDR — warstwa SDR: paleta wodospadu i jeden strumień IQ.

Droga główna: rtl_sdr -> helper C (demod.IqHelper), który z tych
samych próbek liczy FFT-512 wodospadu i demoduluje audio WFM/NFM/AM
z filtrem kanałowym o regulowanej szerokości. Python odbiera tylko
gotowe linie widma co 60 ms (peak-hold z 2 -> ok. 8 linii/s), więc
nie dusi GIL-a jak dawny czytnik FFT w Pythonie. Ten dawny czytnik
zostaje jako fallback, gdyby binarki helpera zabrakło (wtedy audio
niedostępne, ale wodospad działa). Powierzchnię pygame dotyka
wyłącznie wątek UI (apply_pending).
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
                     dongle_usb_speed, tool_env)
from .demod import IqHelper, helper_available
from .rds import RdsState
from .procs import TailReader, kill_tree, spawn

# ---------- FFT iteracyjna, tablice prekomputowane ----------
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
    """IQ uint8 (I,Q,...) -> lista dB po FFT, fftshift, długość FFT_N."""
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


# paleta wodospadu jak w SDR#: granat -> niebieski -> cyjan -> zielony
# -> żółty -> pomarańczowy -> czerwony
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
    """Strumień rtl_sdr -> linie wodospadu na powierzchni pygame.

    Atrybuty publiczne: surface, spec_line (ostatnia linia dB), noise_db,
    lines (licznik), fps (linie/s), paused.
    """

    def __init__(self):
        self.proc = None            # rtl_sdr (fallback) albo alias helpera
        self.helper = IqHelper()
        self.mode = "brak"
        self.bandwidth = 0
        self.audio_error = ""
        self.audio_peak = 0         # szczyt PCM z ostatniego rekordu widma
        self.audio_peak_max = 0
        self.thread = None
        self.stop_event = threading.Event()
        self.surface = None
        self.spec_line = None
        self.noise_db = None
        self.lines = 0
        self.line_seq = 0          # rośnie z każdą linią (cache widma UI)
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
        self._pending = collections.deque(maxlen=6)   # linie dla wątku UI
        self.rds = RdsState()       # PS/RT z rekordów BRD1 helpera

    def ensure_surface(self, width, height):
        if self.surface is None or self.surface.get_size() != (width, height):
            old = self.surface
            self.surface = pygame.Surface((width, height))
            self.surface.fill((5, 5, 20))
            if old is not None:
                self.surface.blit(old, (0, 0))
        return self.surface

    def start(self, freq_hz, gain_db, mode="brak", bandwidth_hz=200000,
              sample_rate=None):
        self.stop()
        if sample_rate is None:
            speed = dongle_usb_speed()
            sample_rate = SAMPLE_RATE_SLOW if (speed and speed < 480) \
                else SAMPLE_RATE
        self.sample_rate = sample_rate
        self.freq = freq_hz
        self.rds.clear(freq_hz)
        self.mode = mode
        self.bandwidth = bandwidth_hz
        self.error = ""
        self.audio_error = ""
        self.audio_peak = 0
        self.audio_peak_max = 0
        self.started_at = time.time()
        self.last_line_at = 0.0
        self.stop_event.clear()

        if helper_available():
            if not self.helper.start(freq_hz, gain_db, mode,
                                     bandwidth_hz, sample_rate):
                self.error = self.helper.error
                return False
            self.proc = self.helper.rtl_proc
            self.stderr_tail = self.helper.rtl_tail
            self.thread = threading.Thread(target=self._spec_reader,
                                           daemon=True)
            self.thread.start()
            return True

        # Fallback bez helpera: wodospad FFT w Pythonie, bez audio.
        if mode != "brak":
            self.audio_error = ("Brak binarki bricksdr_iq — dźwięk %s "
                                "niedostępny, wodospad działa." % mode)
        cmd = [os.path.join(BIN_DIR, "rtl_sdr"), "-f", str(freq_hz),
               "-s", str(sample_rate), "-g", str(gain_db), "-"]
        try:
            self.proc = spawn(
                cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                env=tool_env())
        except OSError as e:
            self.error = "Nie udało się uruchomić rtl_sdr: %s" % e
            return False
        self.stderr_tail = TailReader(self.proc.stderr)
        self.thread = threading.Thread(target=self._reader, daemon=True)
        self.thread.start()
        return True

    def stop(self):
        """Wołane z wątku roboczego aplikacji, nie z pętli UI."""
        self.stop_event.set()
        self.helper.stop()
        proc, self.proc = self.proc, None
        # w trybie helpera rtl_sdr ubił już helper.stop(); kill_tree
        # na zebranym procesie jest bezpiecznym no-opem (reap)
        kill_tree(proc)
        if self.thread is not None and self.thread.is_alive():
            self.thread.join(timeout=0.3)
        self.thread = None
        self._pending.clear()

    def poll_error(self):
        """Wykryj martwy/zablokowany strumień; czytelny błąd dla UI.
        Śmierć aplay nie jest fatalna: audio_error, wodospad działa."""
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
            self.error = ("rtl_sdr zakończył się (kod %s). Dongle może być "
                          "zajęty przez inny proces albo odpięty.%s"
                          % (rc, (" " + detail) if detail else ""))
            self.proc = None            # poll() już zebrał status (reap)
        elif self.started_at and now - self.started_at > 4 and \
                self.last_line_at < self.started_at:
            detail = self.stderr_tail.text() if self.stderr_tail else ""
            speed = dongle_usb_speed()
            hint = ""
            if speed is not None and speed < 480:
                hint = (" USB tylko %d Mb/s (full-speed, ma być 480) — "
                        "przepnij dongle, luźne złącze." % speed)
            self.error = ("Brak próbek z rtl_sdr od %d s — dongle może być "
                          "zajęty przez inny proces.%s%s"
                          % (int(now - self.started_at), hint,
                             (" " + detail) if detail else ""))
        return self.error

    def _spec_reader(self):
        """Rekordy z helpera C pipe'em widma: BSP1 (widmo FFT-512 +
        szczyt PCM) oraz BRD1 (RDS: PS/RT/PI). Peak-hold z 2 rekordów
        widma -> ok. 8 linii/s jak wcześniej."""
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
                    # resynchronizacja po ewentualnym śmieciu w pipe:
                    # skocz do najbliższego znanego rekordu
                    idxs = [i for i in (buf.find(b"BSP1", 1),
                                        buf.find(b"BRD1", 1)) if i > 0]
                    if not idxs:
                        del buf[:-3]    # zostaw możliwy początek magii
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
                    acc = None
                    acc_n = 0

    def _reader(self):
        """Czytnik taktowany zegarem: FFT co 60 ms, reszta próbek
        wyrzucana. Bez tego FFT mieliła w kółko i dusiła UI (GIL)."""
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
                        self.error = ("Strumień rtl_sdr urwany — dongle "
                                      "zajęty albo odpięty.%s"
                                      % ((" " + detail) if detail else ""))
                    break
                if len(data) >= block:
                    buf = bytearray(data[-block * 2:])
                else:
                    buf += data
                    if len(buf) > 262144:   # trzymaj tylko świeży ogon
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
                acc = None
                acc_n = 0

    def apply_pending(self, width, height):
        """Wątek UI: przenieś gotowe linie na powierzchnię wodospadu.
        pygame nie jest thread-safe, więc czytnik powierzchni nie dotyka."""
        surface = self.ensure_surface(width, height)
        while self._pending:
            self._push_line(self._pending.popleft())
        return surface

    def _push_line(self, line_db):
        self.spec_line = line_db
        ordered = sorted(line_db)
        self.noise_db = ordered[len(ordered) // 2]
        self.line_seq += 1
        self.last_line_at = time.time()
        self.error = ""      # linie lecą = strumień żyje
        wf = self.surface
        if wf is not None:
            w, _h = wf.get_size()
            wf.scroll(0, 1)
            lo = self.noise_db - 3
            # auto-range: słaby sygnał (FM na antenie 868) też widać;
            # span wygładzany, żeby skala nie skakała co linię
            target = max(24.0, min(48.0, max(line_db) - self.noise_db + 14.0))
            self._span += (target - self._span) * 0.15
            span = self._span
            row = array.array("B", bytes(w * 3))
            per = FFT_N / float(w)
            for x in range(w):
                a = int(x * per)
                b = max(a + 1, int((x + 1) * per))
                v = max(line_db[a:b])
                t = int((v - lo) / span * 255)
                t = 0 if t < 0 else (255 if t > 255 else t)
                r, g, bl = PALETTE[t]
                row[x * 3] = r
                row[x * 3 + 1] = g
                row[x * 3 + 2] = bl
            wf.blit(pygame.image.frombuffer(row.tobytes(), (w, 1), "RGB"),
                    (0, 0))
        self.lines += 1
        now = time.time()
        self._times.append(now)
        self._times = [t for t in self._times if now - t < 3.0]
        if len(self._times) > 1:
            self.fps = (len(self._times) - 1) / (self._times[-1] - self._times[0])

def parse_rtl_power_csv(path):
    """CSV rtl_power -> (freqs_mhz, peak_db, noise_db) albo None.
    Peak-hold po binach — ruch pakietowy nie ginie w średniej."""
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
