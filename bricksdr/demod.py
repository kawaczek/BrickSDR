# -*- coding: utf-8 -*-
"""BrickSDR — demodulacja audio WFM/NFM/AM.

Droga główna: IqHelper — jeden strumień rtl_sdr zasila helper w C
(native/bricksdr_iq.c), który jednocześnie liczy FFT wodospadu
i demoduluje audio z filtrem kanałowym o regulowanej szerokości.
AudioDemod (rtl_fm) zostaje tylko jako awaryjny fallback, gdyby
binarki helpera zabrakło; wtedy wodospad w trybie audio stoi.
"""
import os
import subprocess
import time

from .config import BIN_DIR, tool_env
from .procs import TailReader, kill_tree, spawn


class AudioDemod:
    """Proces rtl_fm + aplay->ALSA. start(freq, gain, mode) / stop()."""

    def __init__(self):
        self.fm_proc = None
        self.ff_proc = None
        self.status = ""
        self.error = ""
        self.fm_tail = None
        self.ff_tail = None
        self.started_at = 0.0
        self.freq = 0
        self.mode = ""

    @staticmethod
    def rtl_fm_args(mode):
        if mode == "WFM":
            return ["-M", "wbfm", "-s", "200k", "-r", "48k"]
        if mode == "NFM":
            return ["-M", "fm", "-s", "24k", "-r", "48k", "-E", "deemp"]
        return ["-M", "am", "-s", "24k", "-r", "48k"]   # AM

    def start(self, freq_hz, gain_db, mode):
        self.stop()
        fm_cmd = [os.path.join(BIN_DIR, "rtl_fm"), "-f", str(freq_hz),
                  "-g", str(gain_db)] + self.rtl_fm_args(mode) + ["-"]
        ff_cmd = ["aplay", "-q", "-f", "S16_LE", "-r", "48000",
                  "-c", "1", "-D", "default"]
        try:
            self.fm_proc = spawn(
                fm_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                env=tool_env())
            self.fm_tail = TailReader(self.fm_proc.stderr)
            # aplay też z tool_env: XDG_RUNTIME_DIR=/var/run, inaczej
            # ALSA default (PipeWire) odpowiada "Host is down" i cisza
            self.ff_proc = spawn(
                ff_cmd, stdin=self.fm_proc.stdout,
                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                env=tool_env())
            self.ff_tail = TailReader(self.ff_proc.stderr)
            self.fm_proc.stdout.close()
            self.error = ""
            self.started_at = time.time()
            self.freq = freq_hz
            self.mode = mode
            self.status = "audio %s (rtl_fm)" % mode
            return True
        except OSError as e:
            self.error = "Nie udało się uruchomić audio: %s" % e
            self.status = self.error
            self.stop()
            return False

    def poll_error(self):
        """Wykryj śmierć rtl_fm/aplay (zajęty dongle, brak ALSA)."""
        if self.error:
            return self.error
        for name, proc, tail in (("rtl_fm", self.fm_proc, self.fm_tail),
                                 ("aplay/ALSA", self.ff_proc, self.ff_tail)):
            if proc is not None and proc.poll() is not None:
                detail = tail.text() if tail else ""
                self.error = ("%s zakończył się (kod %s) — dongle może być "
                              "zajęty albo brak wyjścia audio.%s"
                              % (name, proc.returncode,
                                 (" " + detail) if detail else ""))
                self.status = self.error
                self.stop()             # ubij drugie ogniwo + reap zombie
                break
        return self.error

    def stop(self):
        ff, fm = self.ff_proc, self.fm_proc
        self.ff_proc = None
        self.fm_proc = None
        kill_tree(ff)
        kill_tree(fm)


HELPER_PATH = os.path.join(BIN_DIR, "bricksdr_iq")


def helper_available():
    return os.path.isfile(HELPER_PATH) and os.access(HELPER_PATH, os.X_OK)


class IqHelper:
    """Jeden strumień IQ: rtl_sdr -> bricksdr_iq (C) -> aplay + widmo.

    Helper jednocześnie liczy FFT wodospadu i demoduluje WFM/NFM/AM
    z filtrem kanałowym o zadanej szerokości pasma. Widmo wraca do
    Pythona osobnym pipe'em (fd przekazany przez pass_fds), PCM idzie
    prosto do aplay. Dzięki temu wodospad nie stoi w trybie audio.
    """

    def __init__(self):
        self.rtl_proc = None
        self.helper_proc = None
        self.aplay_proc = None
        self.spec_r = None
        self.rtl_tail = None
        self.helper_tail = None
        self.aplay_tail = None
        self.error = ""
        self.audio_error = ""
        self.started_at = 0.0
        self.freq = 0
        self.mode = "brak"
        self.bandwidth = 0
        self.sample_rate = 0

    def start(self, freq_hz, gain_db, mode, bandwidth_hz, sample_rate):
        self.stop()
        self.freq = freq_hz
        self.mode = mode
        self.bandwidth = bandwidth_hz
        self.sample_rate = sample_rate
        self.error = ""
        self.audio_error = ""
        spec_r = spec_w = None
        try:
            spec_r, spec_w = os.pipe()
            os.set_inheritable(spec_w, True)
            rtl_cmd = [os.path.join(BIN_DIR, "rtl_sdr"), "-f", str(freq_hz),
                       "-s", str(sample_rate), "-g", str(gain_db), "-"]
            self.rtl_proc = spawn(
                rtl_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                env=tool_env())
            self.rtl_tail = TailReader(self.rtl_proc.stderr)

            if mode != "brak":
                # aplay z tool_env: XDG_RUNTIME_DIR=/var/run, inaczej
                # ALSA default (PipeWire) odpowiada "Host is down".
                self.aplay_proc = spawn(
                    ["aplay", "-q", "-f", "S16_LE", "-r", "48000",
                     "-c", "1", "-D", "default"],
                    stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                    stderr=subprocess.PIPE, env=tool_env())
                self.aplay_tail = TailReader(self.aplay_proc.stderr)
                helper_stdout = self.aplay_proc.stdin
            else:
                helper_stdout = subprocess.DEVNULL

            helper_cmd = [HELPER_PATH, "--mode", mode,
                          "--rate", str(sample_rate),
                          "--bandwidth", str(bandwidth_hz),
                          "--spec-fd", str(spec_w)]
            self.helper_proc = spawn(
                helper_cmd, stdin=self.rtl_proc.stdout,
                stdout=helper_stdout, stderr=subprocess.PIPE,
                env=tool_env(), pass_fds=(spec_w,))
            self.helper_tail = TailReader(self.helper_proc.stderr)
            self.rtl_proc.stdout.close()
            if self.aplay_proc is not None:
                self.aplay_proc.stdin.close()
            os.close(spec_w)
            spec_w = None
            self.spec_r = spec_r
            spec_r = None
            self.started_at = time.time()
            return True
        except OSError as e:
            self.error = "Nie udało się uruchomić strumienia IQ: %s" % e
            self.stop()
            return False
        finally:
            for fd in (spec_r, spec_w):
                if fd is not None:
                    try:
                        os.close(fd)
                    except OSError:
                        pass

    def poll_error(self):
        """Fatalne: rtl_sdr/helper. Śmierć aplay = tylko brak dźwięku,
        wodospad ma działać dalej (helper ignoruje SIGPIPE)."""
        if self.aplay_proc is not None and not self.audio_error and \
                self.aplay_proc.poll() is not None:
            detail = self.aplay_tail.text() if self.aplay_tail else ""
            self.audio_error = (
                "aplay/ALSA zakończył się (kod %s) — wodospad działa, "
                "dźwięku brak.%s" % (self.aplay_proc.returncode,
                                     (" " + detail) if detail else ""))
        if self.error:
            return self.error
        for name, proc, tail in (
                ("rtl_sdr", self.rtl_proc, self.rtl_tail),
                ("bricksdr_iq", self.helper_proc, self.helper_tail)):
            if proc is not None and proc.poll() is not None:
                detail = tail.text() if tail else ""
                self.error = ("%s zakończył się (kod %s). Dongle może być "
                              "zajęty przez inny proces albo odpięty.%s"
                              % (name, proc.returncode,
                                 (" " + detail) if detail else ""))
                break
        return self.error

    def stop(self):
        procs = (self.aplay_proc, self.helper_proc, self.rtl_proc)
        self.aplay_proc = None
        self.helper_proc = None
        self.rtl_proc = None
        for proc in procs:
            kill_tree(proc)
        if self.spec_r is not None:
            try:
                os.close(self.spec_r)
            except OSError:
                pass
            self.spec_r = None
