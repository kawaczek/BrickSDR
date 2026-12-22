# -*- coding: utf-8 -*-
"""BrickSDR — configuration and constants: paths, tuner range, gains,
steps, demodulation modes, theme colors. No logic, just data."""
import os

SELFTEST = os.environ.get("BRICKSDR_SELFTEST") == "1"
if SELFTEST:
    os.environ.setdefault("SDL_AUDIODRIVER", "dummy")

# app directory = parent of the bricksdr/ package (bin/, lib/, results/ live there)
APP_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BIN_DIR = os.path.join(APP_DIR, "bin")
LIB_DIR = os.path.join(APP_DIR, "lib")
OUT_DIR = os.path.join(APP_DIR, "results")

W, H = 1024, 768

# --- colors (dark SDR#-style theme) ---
BG = (18, 20, 27)               # graphite background
PANEL = (31, 35, 46)            # panels / toolbars
PANEL_SEL = (0, 84, 150)        # selection, as in SDR#
BORDER = (60, 68, 84)
TEXT = (235, 240, 248)
MUTED = (150, 160, 175)
ACCENT = (64, 170, 255)
GREEN = (63, 200, 90)
ORANGE = (255, 150, 40)         # marker / active digit
RED = (248, 81, 73)
GRID = (54, 62, 78)
PEAK = (255, 210, 63)
SPEC_BG = (7, 9, 17)            # spectrum background
TRACE = (130, 225, 255)         # spectrum trace
TRACE_FILL = (20, 90, 180, 150)  # fill under the curve (RGBA)
CENTER = (255, 64, 64)          # center line, as in SDR#
DIGIT_BG = (12, 14, 20)         # frequency digit boxes
DIGIT_DIM = (90, 100, 115)      # leading zeros
CHAN_FILL = (120, 185, 255, 42)  # channel band (RGBA)

# --- tuner R820T ---
FREQ_MIN = 24_000_000
FREQ_MAX = 1_766_000_000
SAMPLE_RATE = 1_024_000          # Hz — spectrum window of about 1 MHz (USB 480)
SAMPLE_RATE_SLOW = 512_000       # Hz — USB 12 Mb/s: 1.024 MS/s = 16.4 Mb/s
                                 # does not fit full-speed; 512k = 8.2
FFT_N = 512                      # FFT-1024 in Python ~46 ms; 512 is ~4x
                                 # less CPU, a 1-2 kHz bin is still enough
# --- spectrum zoom (hold B, D-pad left/right) ---
# Display window widths in Hz, widest first. The physical sample
# rate follows the window down to 256 kS/s (the lowest rate the
# R820T/rtl_sdr and the demodulator handle reliably), so the FFT
# bin really narrows: 2 kHz -> 1 kHz -> 500 Hz. The 100/50 kHz
# windows are a center crop of that 256 kS/s stream. WFM keeps a
# higher physical rate when its channel needs it (512 kS/s above
# 200 kHz bandwidth, 256 kS/s otherwise) — zoom then crops the
# display only and audio/RDS are untouched.
ZOOM_SPANS = [1_024_000, 512_000, 256_000, 100_000, 50_000]
ZOOM_SPANS_SLOW = [512_000, 256_000, 128_000, 100_000, 50_000]
ZOOM_MIN_RATE = 256_000          # lowest physical sample rate
# Waterfall floor/contrast: dB above the spectrum noise median.
# Bins below noise+floor draw as background, so the noise carpet
# disappears and stations stand out. D-pad up/down in zoom mode.
WF_FLOOR_DEFAULT = 5.0
WF_FLOOR_MIN = -6.0
WF_FLOOR_MAX = 24.0
# Waterfall row height / speed (hold X, D-pad up/down): pixels
# drawn for each spectrum line. Taller rows stretch short packets
# vertically so their shape in time is readable; fewer seconds of
# history fit on screen. Existing history is rescaled in place.
WF_ROW_HEIGHTS = [1, 2, 4, 8]
WF_ROW_HEIGHT_DEFAULT_IDX = 0


def zoom_spans_for_speed(speed):
    """Window widths for the dongle USB speed (12 Mb/s = slow)."""
    if speed is not None and speed < 480:
        return ZOOM_SPANS_SLOW
    return ZOOM_SPANS


def fmt_span(hz):
    if hz >= 1_000_000:
        return "%.3f MHz" % (hz / 1e6)
    return "%d kHz" % round(hz / 1000)
GAINS = [0.0, 0.9, 1.4, 2.7, 3.7, 7.7, 8.7, 12.5, 14.4, 15.7, 16.6, 19.7,
         20.7, 22.9, 25.4, 28.0, 29.7, 32.8, 33.8, 36.4, 37.2, 38.6, 40.2,
         42.1, 43.4, 43.9, 44.5, 48.0, 49.6]
# steps = decimal places of the display (9 digits): the underlined digit
# in SDR# is exactly the step place; D-pad left/right moves the underline
STEPS = [1, 10, 100, 1_000, 10_000, 100_000, 1_000_000, 10_000_000,
         100_000_000]
# "off" = spectrum only, no audio demodulation
MODES = ["off", "WFM", "NFM", "AM"]


def rtl_block_size(sample_rate):
    """rtl_sdr output block size (-b), scaled to the sample rate.

    The rtl_sdr default is 16*16384 = 262144 bytes per async
    callback. At the zoomed 256 kS/s that is one burst every
    512 ms: the helper then emits ~8 spectrum records at once,
    the UI drops all but the newest 2 waterfall lines, and the
    waterfall crawls at ~4 lines/s in 0.5 s jumps (audio also
    arrives in half-second lumps). ~32 ms blocks keep the stream
    smooth at every rate: 16 KiB at 256 kS/s, 32 KiB at 512 kS/s,
    64 KiB at 1.024 MS/s."""
    if sample_rate >= 1_000_000:
        return 65536
    if sample_rate >= 512_000:
        return 32768
    return 16384


def tool_env():
    """Environment for the rtl_* binaries: libraries from the app lib/."""
    env = dict(os.environ)
    env["LD_LIBRARY_PATH"] = LIB_DIR + os.pathsep + env.get("LD_LIBRARY_PATH", "")
    # The PipeWire/ALSA default on Knulli lives in /var/run; over SSH
    # XDG_RUNTIME_DIR is often empty and ffmpeg gets "Host is down"
    if not env.get("XDG_RUNTIME_DIR") and os.path.isdir("/var/run"):
        env["XDG_RUNTIME_DIR"] = "/var/run"
    return env


def dongle_usb_speed():
    """Dongle USB speed in Mb/s (480 = high-speed, 12 = full-speed),
    or None when there is no dongle. At 12 Mb/s samples do not flow —
    usually a loose connector/cable; replugging the dongle helps."""
    try:
        for name in os.listdir("/sys/bus/usb/devices"):
            base = os.path.join("/sys/bus/usb/devices", name)
            try:
                with open(os.path.join(base, "idVendor")) as f:
                    vid = f.read().strip().lower()
                with open(os.path.join(base, "idProduct")) as f:
                    pid = f.read().strip().lower()
                if vid == "0bda" and pid in ("2838", "2832"):
                    with open(os.path.join(base, "speed")) as f:
                        return int(float(f.read().strip()))
            except (OSError, ValueError):
                continue
    except OSError:
        pass
    return None


def dongle_status():
    """Dongle presence over USB (without opening it). Returns (ok, text)."""
    speed = dongle_usb_speed()
    if speed is None:
        return False, "RTL-SDR not detected — plug in the dongle"
    if speed < 480:
        # it works, just slower (lower sample rate) — do not block
        return False, "USB %d Mb/s (slow) — replug the dongle" % speed
    return True, "RTL-SDR USB %d Mb/s" % speed


def fmt_freq(hz):
    if hz >= 100_000_000:
        return "%.3f MHz" % (hz / 1e6)
    return "%.4f MHz" % (hz / 1e6)


def fmt_step(hz):
    if hz >= 1_000_000:
        return "%d MHz" % (hz // 1_000_000)
    if hz >= 1_000:
        return "%d kHz" % (hz // 1_000)
    return "%d Hz" % hz

# --- demodulation channel bandwidth (the C helper's channel filter) ---
# Values in Hz; L2/R2 cycles within the current mode.
BANDWIDTHS = {
    "WFM": [80_000, 120_000, 160_000, 200_000, 240_000, 280_000, 320_000],
    "NFM": [5_000, 6_250, 8_000, 10_000, 12_500, 16_000, 20_000, 25_000],
    "AM": [3_000, 4_000, 5_000, 6_000, 8_000, 10_000, 12_000, 15_000],
}
BANDWIDTH_DEFAULT_IDX = {"WFM": 3, "NFM": 4, "AM": 5}  # 200k / 12.5k / 10k


def fmt_bandwidth(hz):
    if hz % 1000 == 0:
        return "%d kHz" % (hz // 1000)
    return ("%.2f kHz" % (hz / 1000.0)).rstrip("0").rstrip(".")

# --- squelch (channel-power threshold in the C helper) ---
# Levels in dBFS of the filtered channel; None = off (always open).
# Hold Y (or the Squelch menu item) adjusts the current mode.
# Defaults: off for WFM
# (broadcast FM is always there), -40 dBFS for NFM/AM so band
# noise stays silent until a signal opens the gate. Synthetic
# calibration: receiver noise alone sits near -45 dBFS in a
# 12.5 kHz channel, a weak carrier near -39 dBFS.
SQUELCH_LEVELS = [None, -60, -55, -50, -45, -40, -35, -30, -25,
                  -20, -15, -10]
SQUELCH_DEFAULT_IDX = {"WFM": 0, "NFM": 5, "AM": 5}   # off / -40 / -40

RECORDINGS_DIR = os.environ.get(
    "BRICKSDR_RECORDINGS", os.path.join(APP_DIR, "recordings"))
# Last-settings memory; the selftest must never overwrite the
# user's real state, so it gets its own file.
STATE_PATH = os.environ.get(
    "BRICKSDR_STATE",
    "/tmp/bricksdr-selftest-state.json" if SELFTEST
    else os.path.join(APP_DIR, "state.json"))


def fmt_squelch(idx):
    level = SQUELCH_LEVELS[idx]
    return "OFF" if level is None else "%d dB" % level
