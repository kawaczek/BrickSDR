# -*- coding: utf-8 -*-
"""BrickSDR — audio recording to WAV.

Records exactly what plays: demodulated mono S16_LE 48 kHz PCM,
tapped by the tee thread in demod.py. The file name carries the
date, time, frequency and mode, e.g.
recordings/20261222-173015-100.700MHz-WFM.wav. Recording keeps
going across retunes (the tee is re-created with every stream
restart, the WAV stays open); while paused no samples arrive,
so the recording simply has no gap of silence inserted.
"""
import os
import threading
import time
import wave
from datetime import datetime

SAMPLE_RATE = 48000
BYTES_PER_SEC = SAMPLE_RATE * 2        # mono S16_LE


class Recorder:
    def __init__(self, directory):
        self.directory = directory
        self._lock = threading.Lock()
        self._wav = None
        self.path = ""
        self.bytes_written = 0
        self.started_at = 0.0

    @property
    def active(self):
        return self._wav is not None

    @property
    def elapsed(self):
        """Recorded audio length in seconds (samples, not wall
        clock — pauses do not count)."""
        return self.bytes_written / float(BYTES_PER_SEC)

    def start(self, freq_hz, mode):
        with self._lock:
            if self._wav is not None:
                return self.path
            os.makedirs(self.directory, exist_ok=True)
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
            name = "%s-%.3fMHz-%s.wav" % (stamp, freq_hz / 1e6, mode)
            self.path = os.path.join(self.directory, name)
            wav = wave.open(self.path, "wb")
            wav.setnchannels(1)
            wav.setsampwidth(2)
            wav.setframerate(SAMPLE_RATE)
            self._wav = wav
            self.bytes_written = 0
            self.started_at = time.time()
            return self.path

    def write(self, pcm):
        """PCM sink for the demod tee thread; no-op when idle."""
        with self._lock:
            if self._wav is None or not pcm:
                return
            try:
                self._wav.writeframesraw(pcm)
                self.bytes_written += len(pcm)
            except (OSError, wave.Error):
                pass

    def stop(self):
        """Finalize the WAV header. Returns (path, seconds)."""
        with self._lock:
            if self._wav is None:
                return "", 0.0
            path, seconds = self.path, self.elapsed
            try:
                self._wav.close()
            except (OSError, wave.Error):
                pass
            self._wav = None
            self.path = ""
            return path, seconds
