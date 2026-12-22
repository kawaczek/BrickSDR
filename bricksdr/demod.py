# -*- coding: utf-8 -*-
"""BrickSDR — WFM/NFM/AM audio demodulation.

Main path: IqHelper — a single rtl_sdr stream feeds the C helper
(native/bricksdr_iq.c), which simultaneously computes the waterfall FFT
and demodulates audio with a channel filter of adjustable width.
AudioDemod (rtl_fm) remains only as an emergency fallback in case the
helper binary is missing; then the waterfall stalls in audio mode.
"""
import os
import subprocess
import threading
import time

from .config import BIN_DIR, rtl_block_size, tool_env
from .procs import TailReader, kill_tree, spawn


def _pcm_tee(src, dst, sink):
    """Copy PCM from the demodulator to aplay, tapping a copy
    for the recorder (sink). If aplay dies the copy to the
    recorder keeps draining so recording does not stall the
    demodulator; the caller reports the aplay error."""
    dst_broken = dst is None
    try:
        while True:
            data = src.read1(8192) if hasattr(src, "read1") \
                else src.read(8192)
            if not data:
                break
            if sink is not None:
                sink(data)
            if not dst_broken:
                try:
                    dst.write(data)
                    dst.flush()
                except (BrokenPipeError, OSError, ValueError):
                    dst_broken = True
    except (OSError, ValueError):
        pass
    finally:
        if dst is not None:
            try:
                dst.close()
            except (OSError, ValueError):
                pass


class AudioDemod:
    """rtl_fm process + aplay->ALSA. start(freq, gain, mode) / stop()."""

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
        self.tee_thread = None

    @staticmethod
    def rtl_fm_args(mode):
        if mode == "WFM":
            return ["-M", "wbfm", "-s", "200k", "-r", "48k"]
        if mode == "NFM":
            return ["-M", "fm", "-s", "24k", "-r", "48k", "-E", "deemp"]
        return ["-M", "am", "-s", "24k", "-r", "48k"]   # AM

    def start(self, freq_hz, gain_db, mode, pcm_sink=None):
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
            # aplay also with tool_env: XDG_RUNTIME_DIR=/var/run, otherwise
            # ALSA default (PipeWire) answers "Host is down" and silence
            self.ff_proc = spawn(
                ff_cmd, stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                env=tool_env())
            self.ff_tail = TailReader(self.ff_proc.stderr)
            self.tee_thread = threading.Thread(
                target=_pcm_tee,
                args=(self.fm_proc.stdout, self.ff_proc.stdin, pcm_sink),
                daemon=True)
            self.tee_thread.start()
            self.error = ""
            self.started_at = time.time()
            self.freq = freq_hz
            self.mode = mode
            self.status = "audio %s (rtl_fm)" % mode
            return True
        except OSError as e:
            self.error = "Failed to start audio: %s" % e
            self.status = self.error
            self.stop()
            return False

    def poll_error(self):
        """Detect rtl_fm/aplay dying (busy dongle, no ALSA)."""
        if self.error:
            return self.error
        for name, proc, tail in (("rtl_fm", self.fm_proc, self.fm_tail),
                                 ("aplay/ALSA", self.ff_proc, self.ff_tail)):
            if proc is not None and proc.poll() is not None:
                detail = tail.text() if tail else ""
                self.error = ("%s exited (code %s) — the dongle may be "
                              "busy or there is no audio output.%s"
                              % (name, proc.returncode,
                                 (" " + detail) if detail else ""))
                self.status = self.error
                self.stop()             # kill the other link + reap zombie
                break
        return self.error

    def stop(self):
        ff, fm = self.ff_proc, self.fm_proc
        self.ff_proc = None
        self.fm_proc = None
        kill_tree(ff)
        kill_tree(fm)
        if self.tee_thread is not None and self.tee_thread.is_alive():
            self.tee_thread.join(timeout=0.5)
        self.tee_thread = None


HELPER_PATH = os.path.join(BIN_DIR, "bricksdr_iq")


def helper_available():
    return os.path.isfile(HELPER_PATH) and os.access(HELPER_PATH, os.X_OK)


class IqHelper:
    """Single IQ stream: rtl_sdr -> bricksdr_iq (C) -> aplay + spectrum.

    The helper simultaneously computes the waterfall FFT and demodulates
    WFM/NFM/AM with a channel filter of the given bandwidth. The spectrum
    returns to Python over a separate pipe (fd passed via pass_fds), PCM
    goes straight to aplay. Thanks to this the waterfall does not stall
    in audio mode.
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
        self.mode = "off"
        self.bandwidth = 0
        self.sample_rate = 0
        self.squelch_db = None
        self.tee_thread = None

    def start(self, freq_hz, gain_db, mode, bandwidth_hz, sample_rate,
              squelch_db=None, pcm_sink=None):
        self.stop()
        self.freq = freq_hz
        self.mode = mode
        self.bandwidth = bandwidth_hz
        self.sample_rate = sample_rate
        self.squelch_db = squelch_db
        self.error = ""
        self.audio_error = ""
        spec_r = spec_w = None
        try:
            spec_r, spec_w = os.pipe()
            os.set_inheritable(spec_w, True)
            rtl_cmd = [os.path.join(BIN_DIR, "rtl_sdr"), "-f", str(freq_hz),
                       "-s", str(sample_rate), "-g", str(gain_db),
                       "-b", str(rtl_block_size(sample_rate)), "-"]
            self.rtl_proc = spawn(
                rtl_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                env=tool_env())
            self.rtl_tail = TailReader(self.rtl_proc.stderr)

            if mode != "off":
                # aplay with tool_env: XDG_RUNTIME_DIR=/var/run, otherwise
                # ALSA default (PipeWire) answers "Host is down".
                self.aplay_proc = spawn(
                    ["aplay", "-q", "-f", "S16_LE", "-r", "48000",
                     "-c", "1", "-D", "default"],
                    stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                    stderr=subprocess.PIPE, env=tool_env())
                self.aplay_tail = TailReader(self.aplay_proc.stderr)
                helper_stdout = subprocess.PIPE
            else:
                helper_stdout = subprocess.DEVNULL

            helper_cmd = [HELPER_PATH, "--mode", mode,
                          "--rate", str(sample_rate),
                          "--bandwidth", str(bandwidth_hz),
                          "--spec-fd", str(spec_w),
                          "--squelch-db",
                          str(squelch_db if squelch_db is not None
                              else -999)]
            self.helper_proc = spawn(
                helper_cmd, stdin=self.rtl_proc.stdout,
                stdout=helper_stdout, stderr=subprocess.PIPE,
                env=tool_env(), pass_fds=(spec_w,))
            self.helper_tail = TailReader(self.helper_proc.stderr)
            self.rtl_proc.stdout.close()
            if self.aplay_proc is not None:
                # PCM tee: helper -> aplay, with a copy for the
                # recorder, so the WAV is exactly what plays.
                self.tee_thread = threading.Thread(
                    target=_pcm_tee,
                    args=(self.helper_proc.stdout,
                          self.aplay_proc.stdin, pcm_sink),
                    daemon=True)
                self.tee_thread.start()
            os.close(spec_w)
            spec_w = None
            self.spec_r = spec_r
            spec_r = None
            self.started_at = time.time()
            return True
        except OSError as e:
            self.error = "Failed to start the IQ stream: %s" % e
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
        """Fatal: rtl_sdr/helper. aplay dying = only no sound,
        the waterfall must keep working (the helper ignores SIGPIPE)."""
        if self.aplay_proc is not None and not self.audio_error and \
                self.aplay_proc.poll() is not None:
            detail = self.aplay_tail.text() if self.aplay_tail else ""
            self.audio_error = (
                "aplay/ALSA exited (code %s) — waterfall works, "
                "no sound.%s" % (self.aplay_proc.returncode,
                                     (" " + detail) if detail else ""))
        if self.error:
            return self.error
        for name, proc, tail in (
                ("rtl_sdr", self.rtl_proc, self.rtl_tail),
                ("bricksdr_iq", self.helper_proc, self.helper_tail)):
            if proc is not None and proc.poll() is not None:
                detail = tail.text() if tail else ""
                self.error = ("%s exited (code %s). The dongle may be "
                              "busy with another process or unplugged.%s"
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
        if self.tee_thread is not None and self.tee_thread.is_alive():
            self.tee_thread.join(timeout=0.5)
        self.tee_thread = None
        if self.spec_r is not None:
            try:
                os.close(self.spec_r)
            except OSError:
                pass
            self.spec_r = None
