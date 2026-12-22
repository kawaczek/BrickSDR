# -*- coding: utf-8 -*-
"""BrickSDR — konfiguracja i stałe: ścieżki, zakres tunera, gainy, kroki,
tryby demodulacji, kolory motywu. Bez logiki, tylko dane."""
import os

SELFTEST = os.environ.get("BRICKSDR_SELFTEST") == "1"
if SELFTEST:
    os.environ.setdefault("SDL_AUDIODRIVER", "dummy")

# katalog aplikacji = rodzic pakietu bricksdr/ (tam leżą bin/, lib/, wyniki/)
APP_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BIN_DIR = os.path.join(APP_DIR, "bin")
LIB_DIR = os.path.join(APP_DIR, "lib")
OUT_DIR = os.path.join(APP_DIR, "wyniki")

W, H = 1024, 768

# --- kolory (ciemny motyw w stronę SDR#) ---
BG = (18, 20, 27)               # grafit tła
PANEL = (31, 35, 46)            # panele / paski narzędzi
PANEL_SEL = (0, 84, 150)        # zaznaczenie jak w SDR#
BORDER = (60, 68, 84)
TEXT = (235, 240, 248)
MUTED = (150, 160, 175)
ACCENT = (64, 170, 255)
GREEN = (63, 200, 90)
ORANGE = (255, 150, 40)         # marker / aktywna cyfra
RED = (248, 81, 73)
GRID = (54, 62, 78)
PEAK = (255, 210, 63)
SPEC_BG = (7, 9, 17)            # tło widma
TRACE = (130, 225, 255)         # linia widma
TRACE_FILL = (20, 90, 180, 150)  # wypełnienie pod krzywą (RGBA)
CENTER = (255, 64, 64)          # kreska środka jak w SDR#
DIGIT_BG = (12, 14, 20)         # okienka cyfr częstotliwości
DIGIT_DIM = (90, 100, 115)      # zera wiodące
CHAN_FILL = (120, 185, 255, 42)  # pasmo kanału (RGBA)

# --- tuner R820T ---
FREQ_MIN = 24_000_000
FREQ_MAX = 1_766_000_000
SAMPLE_RATE = 1_024_000          # Hz — okno widma ok. 1 MHz (USB 480)
SAMPLE_RATE_SLOW = 512_000       # Hz — USB 12 Mb/s: 1,024 MS/s = 16,4 Mb/s
                                 # nie mieści się w full-speed, 512k = 8,2
FFT_N = 512                      # FFT-1024 w Pythonie ~46 ms; 512 ~4x
                                 # mniej CPU, bin 1-2 kHz nadal wystarcza
GAINS = [0.0, 0.9, 1.4, 2.7, 3.7, 7.7, 8.7, 12.5, 14.4, 15.7, 16.6, 19.7,
         20.7, 22.9, 25.4, 28.0, 29.7, 32.8, 33.8, 36.4, 37.2, 38.6, 40.2,
         42.1, 43.4, 43.9, 44.5, 48.0, 49.6]
# kroki = miejsca dziesiętne wyświetlacza (9 cyfr): podkreślona cyfra
# w SDR# to dokładnie miejsce kroku, D-pad lewo/prawo przesuwa podkreślenie
STEPS = [1, 10, 100, 1_000, 10_000, 100_000, 1_000_000, 10_000_000,
         100_000_000]
MODES = ["brak", "WFM", "NFM", "AM"]


def tool_env():
    """Środowisko dla binarek rtl_*: biblioteki z lib/ aplikacji."""
    env = dict(os.environ)
    env["LD_LIBRARY_PATH"] = LIB_DIR + os.pathsep + env.get("LD_LIBRARY_PATH", "")
    # PipeWire/ALSA default na Knulli siedzi w /var/run; przez SSH
    # XDG_RUNTIME_DIR bywa puste i ffmpeg dostaje "Host is down"
    if not env.get("XDG_RUNTIME_DIR") and os.path.isdir("/var/run"):
        env["XDG_RUNTIME_DIR"] = "/var/run"
    return env


def dongle_usb_speed():
    """Prędkość USB dongla w Mb/s (480 = high-speed, 12 = full-speed)
    albo None, gdy dongla nie ma. Przy 12 Mb/s próbki nie lecą —
    zwykle luźne złącze/kabel, pomaga przepięcie dongla."""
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
    """Obecność dongla po USB (bez otwierania go). Zwraca (ok, tekst)."""
    speed = dongle_usb_speed()
    if speed is None:
        return False, "RTL-SDR NIE wykryty — podepnij dongle"
    if speed < 480:
        # działa, tylko wolniej (niższy sample rate) — nie blokujemy
        return False, "USB %d Mb/s (wolno) — przepnij dongle" % speed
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

# --- szerokość kanału demodulacji (filtr kanałowy helpera C) ---
# Wartości w Hz; L2/R2 przełącza w obrębie bieżącego trybu.
BANDWIDTHS = {
    "WFM": [80_000, 120_000, 160_000, 200_000, 240_000, 280_000, 320_000],
    "NFM": [5_000, 6_250, 8_000, 10_000, 12_500, 16_000, 20_000, 25_000],
    "AM": [3_000, 4_000, 5_000, 6_000, 8_000, 10_000, 12_000, 15_000],
}
BANDWIDTH_DEFAULT_IDX = {"WFM": 3, "NFM": 4, "AM": 5}  # 200k / 12,5k / 10k


def fmt_bandwidth(hz):
    if hz % 1000 == 0:
        return "%d kHz" % (hz // 1000)
    return ("%.2f kHz" % (hz / 1000.0)).replace(".", ",").rstrip("0").rstrip(",")
