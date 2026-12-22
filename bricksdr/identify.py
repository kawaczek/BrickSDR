# -*- coding: utf-8 -*-
"""BrickSDR — signal identifier ("what is that?").

Tools -> Signal identifier captures a few seconds of IQ at the
tuned frequency and tries to work out what is transmitting there:
occupied bandwidth and centre offset from an averaged spectrum,
duty cycle / burstiness over time, envelope and FM-discriminator
statistics on a decimated segment (AM vs ASK/OOK vs FM vs FSK),
LoRa chirp detection from the instantaneous-frequency ramps, and
a symbol-rate estimate from discriminator/envelope run lengths.
The measurements are scored against the signatures of the
protocols BrickSDR already decodes (MeshCore, LoRaWAN, Meshtastic,
APRS, POCSAG, AIS, ACARS, radiosondes, NOAA/Meteor, DMR family,
433 MHz devices, ADS-B) plus plain WFM/NFM/AM voice, and the
verdict comes with a confidence, the runner-up candidates and a
suggested decoder the user can open with A.

Pure Python, no numpy (the Brick has none): spectrum blocks are
sparse FFT-1024s across the capture, the time-domain segment is
block-averaged down to a few times the occupied bandwidth, so a
5 s capture analyzes in a couple of seconds on the console.
"""
import math
import os
import select
import subprocess
import threading
import time

try:
    from .config import BIN_DIR, dongle_usb_speed, rtl_block_size, tool_env
    from .procs import TailReader, kill_tree, spawn
except ImportError:                      # direct module use in tests
    from bricksdr.config import (BIN_DIR, dongle_usb_speed,
                                 rtl_block_size, tool_env)
    from bricksdr.procs import TailReader, kill_tree, spawn

CAPTURE_SECONDS = 5.0
FFT_N = 1024

# ---------- small FFT (tables cached, like sdr.py) ----------
_FFT_REV = []
_FFT_TW = []
_WINDOW = [0.5 - 0.5 * math.cos(2 * math.pi * i / (FFT_N - 1))
           for i in range(FFT_N)]


def _fft_init(n):
    global _FFT_REV, _FFT_TW
    bits = n.bit_length() - 1
    _FFT_REV = [int(format(i, "0%db" % bits)[::-1], 2)
                for i in range(n)]
    _FFT_TW = []
    length = 2
    while length <= n:
        half = length // 2
        _FFT_TW.append([complex(math.cos(-2 * math.pi * k / length),
                                math.sin(-2 * math.pi * k / length))
                        for k in range(half)])
        length *= 2


_fft_init(FFT_N)


def _fft_power(data, start_sample):
    """One Hann-windowed FFT block of uint8 IQ -> power list,
    fftshifted (bin FFT_N//2 = tuned frequency)."""
    n = FFT_N
    a = [0j] * n
    rev, win = _FFT_REV, _WINDOW
    base = start_sample * 2
    for i in range(n):
        j = base + 2 * i
        a[rev[i]] = complex((data[j] - 127.5) * win[i],
                            (data[j + 1] - 127.5) * win[i])
    length = 2
    stage = 0
    while length <= n:
        half = length // 2
        tw = _FFT_TW[stage]
        for b0 in range(0, n, length):
            for k in range(half):
                u = a[b0 + k]
                v = a[b0 + k + half] * tw[k]
                a[b0 + k] = u + v
                a[b0 + k + half] = u - v
        length *= 2
        stage += 1
    half = n // 2
    return [(a[(i + half) % n].real ** 2
             + a[(i + half) % n].imag ** 2) for i in range(n)]


def _median(values):
    if len(values) > 30000:      # statistics do not need every sample
        values = values[::(len(values) + 29999) // 30000]
    ordered = sorted(values)
    m = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[m]
    return 0.5 * (ordered[m - 1] + ordered[m])


def _percentile(values, pct):
    if not values:
        return 0.0
    if len(values) > 30000:
        values = values[::(len(values) + 29999) // 30000]
    ordered = sorted(values)
    idx = max(0, min(len(ordered) - 1,
                     int(round(pct / 100.0 * (len(ordered) - 1)))))
    return ordered[idx]


def _fmt_hz(hz):
    if hz >= 100_000:
        return "%.2f MHz" % (hz / 1e6)
    if hz >= 1_000:
        return "%.1f kHz" % (hz / 1e3)
    return "%.0f Hz" % hz


# ---------- protocol signatures ----------
# freq: (lo, hi) Hz window the protocol lives in (None = anywhere)
# bw:   (lo, hi) occupied bandwidth Hz
# mod:  modulation tags that fit (see _classify_modulation)
# duty: (lo, hi) active fraction of the capture
# baud: expected symbol rate or None
# action: what A opens — ("item", menu item id) or ("tune", mode)
SIGNATURES = [
    {"name": "MeshCore (LoRa SF8/BW62.5)",
     "freq": (869_600_000, 869_636_000), "bw": (35_000, 95_000),
     "mod": ("LoRa", "FSK"), "duty": (0.0, 0.9), "baud": None,
     "action": ("item", "meshcore_decoder"),
     "action_title": "Open MeshCore decoder"},
    {"name": "Meshtastic (LoRa SF11/BW250)",
     "freq": (869_400_000, 869_650_000), "bw": (150_000, 340_000),
     "mod": ("LoRa", "FSK"), "duty": (0.0, 0.9), "baud": None,
     "action": ("item", "meshtastic"),
     "action_title": "Open Meshtastic decoder"},
    {"name": "LoRaWAN / TTN (EU868)",
     "freq": (867_000_000, 869_000_000), "bw": (60_000, 340_000),
     "mod": ("LoRa", "FSK"), "duty": (0.0, 0.7), "baud": None,
     "action": ("item", "lorawan"),
     "action_title": "Open LoRaWAN decoder"},
    {"name": "LoRa (generic chirp)",
     "freq": None, "bw": (20_000, 600_000),
     "mod": ("LoRa",), "duty": (0.0, 0.95), "baud": None,
     "action": ("item", "lorawan"),
     "action_title": "Open LoRaWAN decoder"},
    {"name": "APRS (AFSK1200)",
     "freq": (144_790_000, 144_810_000), "bw": (6_000, 20_000),
     "mod": ("FM", "FSK", "NFM"), "duty": (0.0, 0.8), "baud": 1200,
     "action": ("item", "aprs"), "action_title": "Open APRS decoder"},
    {"name": "POCSAG paging (DAPNET)",
     "freq": (439_975_000, 440_000_000), "bw": (8_000, 25_000),
     "mod": ("FSK", "FM"), "duty": (0.0, 0.8), "baud": None,
     "action": ("item", "pocsag"),
     "action_title": "Open POCSAG decoder"},
    {"name": "AIS (ships, GMSK9600)",
     "freq": (161_960_000, 162_040_000), "bw": (12_000, 35_000),
     "mod": ("FSK", "FM"), "duty": (0.0, 0.9), "baud": 9600,
     "action": ("item", "ais"), "action_title": "Open AIS decoder"},
    {"name": "ACARS (aircraft, AM-MSK)",
     "freq": (129_000_000, 137_000_000), "bw": (4_000, 16_000),
     "mod": ("AM", "ASK"), "duty": (0.0, 0.9), "baud": 2400,
     "action": ("item", "acars"),
     "action_title": "Open ACARS decoder"},
    {"name": "Radiosonde (RS41 etc.)",
     "freq": (400_000_000, 406_000_000), "bw": (6_000, 30_000),
     "mod": ("FSK", "FM"), "duty": (0.3, 1.0), "baud": None,
     "action": ("item", "sonde"),
     "action_title": "Open radiosonde decoder"},
    {"name": "NOAA / Meteor satellite",
     "freq": (137_000_000, 138_000_000), "bw": (25_000, 160_000),
     "mod": ("FM", "FSK", "WFM"), "duty": (0.3, 1.0), "baud": None,
     "action": ("item", "noaa"),
     "action_title": "Open NOAA/Meteor decoder"},
    {"name": "DMR / D-STAR / YSF (4FSK)",
     "freq": None, "bw": (7_000, 18_000),
     "mod": ("FSK",), "duty": (0.15, 1.0), "baud": 4800,
     "action": ("item", "dmr"),
     "action_title": "Open DMR/D-STAR/YSF decoder"},
    {"name": "433 MHz device (sensors/remotes)",
     "freq": (433_050_000, 434_790_000), "bw": (2_000, 120_000),
     "mod": ("ASK", "FSK"), "duty": (0.0, 0.7), "baud": None,
     "action": ("item", "decoder433"),
     "action_title": "Open 433 MHz decoder"},
    {"name": "ADS-B (Mode S pulses)",
     "freq": (1_089_000_000, 1_091_000_000), "bw": (200_000, 2_500_000),
     "mod": ("ASK", "pulse"), "duty": (0.0, 0.3), "baud": None,
     "action": ("item", "adsb"), "action_title": "Open ADS-B decoder"},
    {"name": "WFM broadcast radio",
     "freq": (87_500_000, 108_000_000), "bw": (60_000, 340_000),
     "mod": ("WFM", "FM"), "duty": (0.8, 1.0), "baud": None,
     "action": ("tune", "WFM"), "action_title": "Listen in WFM"},
    {"name": "NFM voice / data",
     "freq": None, "bw": (5_000, 30_000),
     "mod": ("NFM", "FM"), "duty": (0.0, 1.0), "baud": None,
     "action": ("tune", "NFM"), "action_title": "Listen in NFM"},
    {"name": "AM voice / carrier",
     "freq": None, "bw": (2_000, 16_000),
     "mod": ("AM",), "duty": (0.2, 1.0), "baud": None,
     "action": ("tune", "AM"), "action_title": "Listen in AM"},
    {"name": "ASK/OOK bursts (remote/sensor)",
     "freq": None, "bw": (1_000, 150_000),
     "mod": ("ASK", "pulse"), "duty": (0.0, 0.8), "baud": None,
     "action": ("item", "decoder433"),
     "action_title": "Open 433 MHz decoder"},
    {"name": "FSK data bursts",
     "freq": None, "bw": (3_000, 200_000),
     "mod": ("FSK",), "duty": (0.0, 1.0), "baud": None,
     "action": ("item", "dmr"),
     "action_title": "Open DMR/D-STAR/YSF decoder"},
]

_STANDARD_BAUDS = (50, 100, 300, 512, 600, 1200, 2400, 4800, 9600,
                   19200, 38400, 57600, 115200)


def _spectrum(data, sample_rate):
    """Averaged spectrum + per-block spectra across the capture."""
    n_samples = len(data) // 2
    if n_samples < FFT_N * 4:
        return None
    blocks_wanted = 96
    hop = max(FFT_N, (n_samples - FFT_N) // blocks_wanted)
    spectra = []
    start = 0
    while start + FFT_N <= n_samples and len(spectra) < 220:
        spectra.append(_fft_power(data, start))
        start += hop
    avg = [0.0] * FFT_N
    for spec in spectra:
        for i, v in enumerate(spec):
            avg[i] += v
    avg = [v / len(spectra) for v in avg]
    return spectra, avg, hop


def _occupied(avg, sample_rate):
    """Noise, peak SNR, occupied region (bins), centre offset."""
    center = FFT_N // 2
    # DC spike from the RTL2832 sits in the middle bins; the
    # signal search ignores +-2 bins around it, the noise median
    # ignores the strongest quarter so a wide signal (WFM) does
    # not raise its own noise floor.
    usable = [avg[i] for i in range(FFT_N)
              if abs(i - center) > 2]
    usable_sorted = sorted(usable)
    noise = _median(usable_sorted[:len(usable_sorted) * 3 // 4])
    peak_bin = max((i for i in range(FFT_N)
                    if abs(i - center) > 2), key=lambda i: avg[i])
    peak = avg[peak_bin]
    snr_db = 10.0 * math.log10(peak / noise) if noise > 0 else 0.0
    bin_hz = sample_rate / FFT_N
    if snr_db < 6.0:
        return {"noise": noise, "snr_db": snr_db, "peak_bin": peak_bin,
                "lo_bin": peak_bin, "hi_bin": peak_bin,
                "bw_hz": bin_hz, "offset_hz": (peak_bin - center) * bin_hz}
    thresh = noise * (10.0 ** (max(4.0, snr_db * 0.22) / 10.0))
    lo = peak_bin
    gap = 0
    while lo > 0:
        if avg[lo - 1] > thresh:
            lo -= 1
            gap = 0
        elif gap < 2 and lo > 2 and avg[lo - 3] > thresh:
            lo -= 1
            gap += 1
        else:
            break
    hi = peak_bin
    gap = 0
    while hi < FFT_N - 1:
        if avg[hi + 1] > thresh:
            hi += 1
            gap = 0
        elif gap < 2 and hi < FFT_N - 3 and avg[hi + 3] > thresh:
            hi += 1
            gap += 1
        else:
            break
    # power-weighted centroid of the region, noise subtracted
    total = 0.0
    weighted = 0.0
    for i in range(lo, hi + 1):
        w = max(0.0, avg[i] - noise)
        total += w
        weighted += w * (i - center)
    offset = (weighted / total * bin_hz) if total > 0 else \
        (peak_bin - center) * bin_hz
    return {"noise": noise, "snr_db": snr_db, "peak_bin": peak_bin,
            "lo_bin": lo, "hi_bin": hi,
            "bw_hz": max(bin_hz, (hi - lo + 1) * bin_hz),
            "offset_hz": offset}


def _duty(spectra, occ):
    """Active fraction + burst count from per-block channel power."""
    lo, hi, noise = occ["lo_bin"], occ["hi_bin"], occ["noise"]
    width = hi - lo + 1
    thresh = noise * width * 4.0        # channel 6 dB over noise
    active = []
    powers = []
    for spec in spectra:
        power = sum(spec[lo:hi + 1])
        powers.append(power)
        active.append(power > thresh)
    duty = sum(active) / float(len(active)) if active else 0.0
    bursts = sum(1 for i, a in enumerate(active)
                 if a and (i == 0 or not active[i - 1]))
    best = max(range(len(powers)), key=lambda i: powers[i]) \
        if powers else 0
    return duty, bursts, best


def _segment(data, sample_rate, center_sample, bw_hz, offset_hz):
    """Decimated complex segment around the strongest block,
    shifted so the signal sits at DC. Block averaging is the
    low-pass; the rate stays a few times the occupied bandwidth."""
    seconds = 0.35 if bw_hz < 80_000 else 0.25
    length = int(sample_rate * seconds)
    n_samples = len(data) // 2
    start = max(0, min(n_samples - length, center_sample - length // 2))
    # block averaging low-passes around DC, so the decimated rate
    # must still cover the signal where it sits (off DC by the
    # capture offset) or the average would cancel it
    decim = 1
    while decim < 16 and sample_rate / (decim * 2) >= \
            max(2.2 * bw_hz, 48_000,
                2.2 * (abs(offset_hz) + bw_hz / 2.0)):
        decim *= 2
    rate = sample_rate / decim
    z = []
    # bytes slicing + built-in sum keeps this C-fast enough
    for block in range(length // decim):
        off = (start + block * decim) * 2
        i_sum = sum(data[off:off + 2 * decim:2]) - 127.5 * decim
        q_sum = sum(data[off + 1:off + 2 * decim:2]) - 127.5 * decim
        z.append(complex(i_sum, q_sum) / decim)
    if abs(offset_hz) > 200 and z:
        step = -2.0 * math.pi * offset_hz / rate
        phasor = 1.0 + 0.0j
        rot = complex(math.cos(step), math.sin(step))
        shifted = []
        for v in z:
            shifted.append(v * phasor)
            phasor *= rot
            if len(shifted) % 4096 == 0:    # renormalize drift
                phasor /= abs(phasor)
        z = shifted
    if len(z) > 60000:
        # cap the time-domain work: the signal is at DC now and
        # its bandwidth fits the lower rate with room to spare
        stride = (len(z) + 59999) // 60000
        z = z[::stride]
        rate = rate / stride
    return z, rate


def _run_length_baud(series, rate):
    """Symbol-rate estimate from threshold run lengths: the short
    runs cluster at one symbol (random data gives geometric run
    lengths, so a low percentile is the honest estimator)."""
    if len(series) < 64:
        return None
    win = max(1, int(rate / 30000))
    if win > 1:
        smoothed = []
        acc = 0.0
        for i, v in enumerate(series):
            acc += v
            if i >= win:
                acc -= series[i - win]
            smoothed.append(acc / min(i + 1, win))
        series = smoothed
    # hysteresis thresholds: noise wobbling around the median
    # inside one symbol must not fake extra transitions
    center = _median(series)
    hi = center + 0.25 * (_percentile(series, 90) - center)
    lo = center - 0.25 * (center - _percentile(series, 10))
    runs = []
    cur = series[0] > center
    count = 1
    for v in series[1:]:
        state = cur
        if cur and v < lo:
            state = False
        elif not cur and v > hi:
            state = True
        if state == cur:
            count += 1
        else:
            runs.append(count)
            cur = state
            count = 1
    runs.append(count)
    runs = [r for r in runs if max(2, rate / 40000.0) <= r <= rate / 40.0]
    if len(runs) < 8:
        return None
    symbol_samples = _percentile(runs, 12)
    if symbol_samples <= 0:
        return None
    baud = rate / symbol_samples
    for std in _STANDARD_BAUDS:
        if abs(baud - std) / std < 0.18:
            return float(std)
    return baud


def _chirp(inst_freq, rate, bw_hz):
    """LoRa chirp score from instantaneous frequency: a linear
    ramp from -BW/2 to +BW/2 repeating every symbol. Returns
    (score 0..1, estimated SF or None, slope Hz/s)."""
    if len(inst_freq) < 256 or bw_hz < 15_000:
        return 0.0, None, 0.0
    # light smoothing (moving average, ~1/64 of a symbol at SF8)
    win = max(1, int(rate / 4000))
    smooth = []
    acc = 0.0
    for i, v in enumerate(inst_freq):
        acc += v
        if i >= win:
            acc -= inst_freq[i - win]
        smooth.append(acc / min(i + 1, win))
    lag = max(8, int(rate * 0.001))
    if len(smooth) <= lag + 16:
        return 0.0, None, 0.0
    diffs = [smooth[i + lag] - smooth[i]
             for i in range(len(smooth) - lag)]
    if not diffs:
        return 0.0, None, 0.0
    rising = sum(1 for d in diffs if d > 0) / float(len(diffs))
    resets = sum(1 for d in diffs if d < -0.45 * bw_hz)
    slope_samples = [d * rate / lag for d in diffs if d > 0]
    if not slope_samples:
        return 0.0, None, 0.0
    slope = _median(slope_samples)
    sf = None
    if slope > 0:
        sf_est = math.log2(bw_hz * bw_hz / slope)
        if 5.0 <= sf_est <= 13.0:
            sf = int(round(sf_est))
    score = 0.0
    if rising > 0.72:
        score += 0.45
    elif rising > 0.6:
        score += 0.25
    if resets >= 3:
        score += 0.3
    elif resets >= 1:
        score += 0.15
    if sf is not None and abs(math.log2(bw_hz * bw_hz / slope)
                              - sf) < 0.35:
        score += 0.25
    return min(1.0, score), sf, slope


def _classify_modulation(bw_hz, duty, amp_cv, amp_ratio,
                         freq_std, deviation, chirp_score):
    """Generic modulation tag from the measurements."""
    if chirp_score >= 0.55:
        return "LoRa"
    if bw_hz >= 60_000 and duty > 0.75 and amp_cv < 0.55:
        return "WFM"
    if amp_cv > 0.4 and duty > 0.8 and bw_hz <= 20_000:
        return "AM"       # continuous carrier, envelope does the work
    if deviation > 800 and bw_hz <= 30_000 \
            and deviation < 0.45 * bw_hz and amp_cv < 0.9:
        return "FSK"      # gated discriminator humps beat burstiness
    if amp_ratio > 4.0 and duty < 0.75:
        return "ASK" if bw_hz > 3_000 else "pulse"
    if deviation > 800 and amp_cv < 0.6:
        # two discriminator humps = FSK; a smooth wide swing = FM
        if bw_hz <= 30_000 and deviation < 0.45 * bw_hz:
            return "FSK"
        return "FM" if bw_hz > 30_000 else "NFM"
    if amp_cv > 0.32:
        return "AM"
    if freq_std > 0.12 * bw_hz and bw_hz > 30_000:
        return "FM"
    if bw_hz <= 30_000:
        return "NFM"
    return "FM"


def _score_signatures(freq_hz, bw_hz, modulation, duty, baud,
                      chirp_score, snr_db):
    scored = []
    for sig in SIGNATURES:
        score = 0.0
        reasons = []
        if sig["freq"] is not None:
            lo, hi = sig["freq"]
            if lo <= freq_hz <= hi:
                score += 34
                reasons.append("frequency matches")
            elif lo - 60_000 <= freq_hz <= hi + 60_000:
                score += 12
                reasons.append("frequency close")
            else:
                continue        # wrong band: not this protocol
        lo, hi = sig["bw"]
        if lo <= bw_hz <= hi:
            score += 26
            reasons.append("bandwidth %s fits" % _fmt_hz(bw_hz))
        elif lo * 0.55 <= bw_hz <= hi * 1.8:
            score += 11
            reasons.append("bandwidth roughly fits")
        else:
            score -= 18
        if modulation in sig["mod"]:
            score += 24
            reasons.append("%s modulation" % modulation)
        elif modulation == "LoRa" and "FSK" in sig["mod"]:
            score += 10
        else:
            score -= 10
        lo, hi = sig["duty"]
        if lo <= duty <= hi:
            score += 8
        if sig["baud"] and baud:
            if abs(baud - sig["baud"]) / sig["baud"] < 0.2:
                score += 14
                reasons.append("~%d baud" % round(baud))
            else:
                score -= 6
        if "LoRa" in sig["mod"] and chirp_score >= 0.55:
            score += 16
            reasons.append("chirp ramps seen")
        if snr_db >= 18:
            score += 4
        scored.append((score, sig, reasons))
    scored.sort(key=lambda item: -item[0])
    return scored


def analyze_iq(data, sample_rate, freq_hz, capture_offset_hz=0):
    """Full identification from raw uint8 IQ. Returns a result
    dict the UI renders verbatim (verdict/confidence/lines)."""
    spec = _spectrum(data, sample_rate)
    if spec is None:
        return {"verdict": "Capture too short", "confidence": 0,
                "modulation": "?", "bw_hz": 0, "offset_hz": 0,
                "snr_db": 0.0, "duty": 0.0, "baud": None,
                "candidates": [], "suggestion": None,
                "lines": ["Not enough samples to analyze."]}
    spectra, avg, hop = spec
    occ = _occupied(avg, sample_rate)
    duty, bursts, best_block = _duty(spectra, occ)
    bw_hz = occ["bw_hz"]
    # measured against the capture centre (tuned off-frequency to
    # dodge the RTL DC spike); display offset is vs the tuned freq
    offset_hz = occ["offset_hz"] + capture_offset_hz
    snr_db = occ["snr_db"]

    # time-domain segment around the strongest block
    center_sample = best_block * hop + FFT_N // 2
    z, rate = _segment(data, sample_rate, center_sample,
                       bw_hz, occ["offset_hz"])
    amps = [abs(v) for v in z]
    # discriminator only where the signal is actually present:
    # during silence the phase is noise and would fake a huge
    # deviation / symbol rate
    amp_gate = 0.45 * _percentile(amps, 90) if amps else 0.0
    inst_freq = []
    for i in range(1, len(z)):
        a, b = z[i - 1], z[i]
        if abs(a) < amp_gate or abs(b) < amp_gate:
            continue
        cross = b * a.conjugate()
        inst_freq.append(math.atan2(cross.imag, cross.real)
                         * rate / (2.0 * math.pi))
    # low-pass the discriminator to ~the channel bandwidth:
    # raw sample-to-sample phase noise at 512 kS/s fakes several
    # kHz of deviation on a clean carrier
    win = max(1, min(64, int(rate / (4.0 * max(bw_hz, 4000)))))
    if win > 1 and inst_freq:
        smoothed = []
        acc = 0.0
        for i, v in enumerate(inst_freq):
            acc += v
            if i >= win:
                acc -= inst_freq[i - win]
            smoothed.append(acc / min(i + 1, win))
        inst_freq = smoothed
    amp_mean = sum(amps) / len(amps) if amps else 0.0
    amp_var = (sum((a - amp_mean) ** 2 for a in amps) / len(amps)
               if amps else 0.0)
    amp_cv = math.sqrt(amp_var) / amp_mean if amp_mean > 0 else 0.0
    amp_p10 = _percentile(amps, 10)
    amp_p90 = _percentile(amps, 90)
    amp_ratio = amp_p90 / amp_p10 if amp_p10 > 1e-6 else 1.0
    if inst_freq:
        f_mean = sum(inst_freq) / len(inst_freq)
        f_var = sum((v - f_mean) ** 2 for v in inst_freq) \
            / len(inst_freq)
        freq_std = math.sqrt(f_var)
        deviation = (_percentile(inst_freq, 85)
                     - _percentile(inst_freq, 15)) / 2.0
    else:
        freq_std = 0.0
        deviation = 0.0
    chirp_score, chirp_sf, _slope = _chirp(inst_freq, rate, bw_hz)
    modulation = _classify_modulation(
        bw_hz, duty, amp_cv, amp_ratio, freq_std, deviation,
        chirp_score)
    baud = None
    if modulation in ("FSK", "FM", "NFM"):
        baud = _run_length_baud(inst_freq, rate)
    elif modulation in ("ASK", "pulse"):
        baud = _run_length_baud(amps, rate)
    if baud and baud > 2.5 * bw_hz + 2000:
        baud = None       # faster than the channel allows: noise

    scored = _score_signatures(freq_hz, bw_hz, modulation, duty,
                               baud, chirp_score, snr_db)
    candidates = [{"name": sig["name"], "score": round(score),
                   "reasons": reasons}
                  for score, sig, reasons in scored[:4]]

    lines = [
        "Occupied bandwidth: %s (centre offset %+.1f kHz)"
        % (_fmt_hz(bw_hz), offset_hz / 1000.0),
        "Peak SNR: %.0f dB · active %.0f%% of capture · %d burst%s"
        % (snr_db, duty * 100.0, bursts, "" if bursts == 1 else "s"),
        "Modulation: %s (envelope CV %.2f, deviation %s)"
        % (modulation, amp_cv, _fmt_hz(deviation)),
    ]
    if baud and snr_db >= 8.0:
        lines.append("Symbol rate estimate: ~%d baud" % round(baud))
    if chirp_score >= 0.4 and snr_db >= 8.0:
        lines.append("LoRa chirp score: %.0f%%%s"
                     % (chirp_score * 100.0,
                        " · SF%d fits" % chirp_sf if chirp_sf else ""))

    if snr_db < 8.0 or duty < 0.02:
        # nothing convincing on air during the capture; still say
        # what this frequency usually is, so the verdict is useful
        known = candidates[0]["name"] if candidates else None
        verdict = "No clear signal heard"
        confidence = 70 if snr_db < 5 else 55
        suggestion = None
        if scored and scored[0][1]["freq"] is not None:
            sig = scored[0][1]
            lines.append("This frequency is %s territory — traffic "
                         "may just be quiet right now." % sig["name"])
            suggestion = {"title": sig["action_title"],
                          "action": sig["action"]}
        lines.append("Try again while it transmits, or check the "
                     "antenna/gain (L1/R1).")
        return {"verdict": verdict, "confidence": confidence,
                "modulation": modulation, "bw_hz": bw_hz,
                "offset_hz": offset_hz, "snr_db": snr_db,
                "duty": duty, "baud": baud, "candidates": candidates,
                "suggestion": suggestion, "lines": lines,
                "known": known}

    best_score, best_sig, best_reasons = scored[0] if scored else \
        (0, None, [])
    if best_sig is not None and best_score >= 42:
        verdict = best_sig["name"]
        confidence = int(max(35, min(95, best_score)))
        suggestion = {"title": best_sig["action_title"],
                      "action": best_sig["action"]}
        lines.append("Why: " + ", ".join(best_reasons) + ".")
    else:
        verdict = "Unknown %s signal" % modulation
        confidence = 40
        suggestion = {"title": "Watch it on the waterfall",
                      "action": ("waterfall", None)}
        lines.append("No known signature fits well — watch the "
                     "waterfall shape and try a band scan.")
    if len(candidates) > 1:
        lines.append("Also possible: " + "; ".join(
            "%s (%d)" % (c["name"], c["score"])
            for c in candidates[1:3]))
    return {"verdict": verdict, "confidence": confidence,
            "modulation": modulation, "bw_hz": bw_hz,
            "offset_hz": offset_hz, "snr_db": snr_db, "duty": duty,
            "baud": baud, "candidates": candidates,
            "suggestion": suggestion, "lines": lines}


class SignalIdentifier:
    """Capture + analyze in a worker thread; UI polls phase."""

    def __init__(self):
        self.phase = "idle"      # idle|capturing|analyzing|done|error
        self.freq_hz = 0
        self.gain_db = 40.2
        self.result = None
        self.error = ""
        self.started_at = 0.0
        self._thread = None
        self._proc = None
        self._tail = None
        self._cancel = threading.Event()

    @property
    def running(self):
        return self.phase in ("capturing", "analyzing")

    @property
    def elapsed(self):
        return time.time() - self.started_at if self.started_at else 0.0

    def start(self, freq_hz, gain_db=40.2):
        self.stop()
        rtl = os.path.join(BIN_DIR, "rtl_sdr")
        if not (os.path.isfile(rtl) and os.access(rtl, os.X_OK)):
            self.phase = "error"
            self.error = "rtl_sdr binary missing in bin/"
            return False
        self.freq_hz = int(freq_hz)
        self.gain_db = gain_db
        self.result = None
        self.error = ""
        self._cancel.clear()
        self.phase = "capturing"
        self.started_at = time.time()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        return True

    def stop(self):
        self._cancel.set()
        proc, self._proc = self._proc, None
        kill_tree(proc)
        if self._thread is not None and self._thread.is_alive() \
                and threading.current_thread() is not self._thread:
            self._thread.join(timeout=2)
        self._thread = None
        if self.phase in ("capturing", "analyzing"):
            self.phase = "idle"

    def _run(self):
        speed = dongle_usb_speed()
        rate = 512_000 if (speed is not None and speed < 480) \
            else 1_024_000
        # tune 120 kHz high so the signal sits off the RTL DC
        # spike (an AM carrier exactly on DC would be invisible)
        capture_offset = 120_000
        cmd = [os.path.join(BIN_DIR, "rtl_sdr"),
               "-f", str(self.freq_hz + capture_offset),
               "-s", str(rate),
               "-g", str(self.gain_db),
               "-b", str(rtl_block_size(rate)), "-"]
        want = int(rate * CAPTURE_SECONDS) * 2
        discard = int(rate * 0.25) * 2     # tuner settle / DC step
        data = bytearray()
        try:
            self._proc = spawn(cmd, stdout=subprocess.PIPE,
                               stderr=subprocess.PIPE, env=tool_env())
            self._tail = TailReader(self._proc.stderr)
            fd = self._proc.stdout.fileno()
            deadline = time.time() + CAPTURE_SECONDS + 6
            while len(data) < want + discard \
                    and not self._cancel.is_set() \
                    and time.time() < deadline:
                ready, _, _ = select.select([fd], [], [], 0.2)
                if not ready:
                    if self._proc.poll() is not None:
                        break
                    continue
                chunk = os.read(fd, 262144)
                if not chunk:
                    break
                data += chunk
        except OSError as e:
            if not self._cancel.is_set():
                self.phase = "error"
                self.error = "Failed to start rtl_sdr: %s" % e
            return
        finally:
            proc, self._proc = self._proc, None
            kill_tree(proc)
        if self._cancel.is_set():
            self.phase = "idle"
            return
        if len(data) < want // 2:
            detail = self._tail.text() if self._tail else ""
            self.phase = "error"
            self.error = ("Capture failed — dongle busy or "
                          "unplugged.%s"
                          % ((" " + detail) if detail else ""))
            return
        self.phase = "analyzing"
        try:
            self.result = analyze_iq(
                bytes(data[discard:discard + want]), rate,
                self.freq_hz, capture_offset_hz=capture_offset)
            self.phase = "done"
        except Exception as e:           # never die silently
            self.phase = "error"
            self.error = "Analysis failed: %s" % e
