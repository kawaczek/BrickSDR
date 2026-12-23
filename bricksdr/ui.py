# -*- coding: utf-8 -*-
"""BrickSDR — screen drawing (pygame) in the style of SDR# (SDRSharp):
a large frequency display with digits in boxes, spectrum with a grid
and the marked channel band, waterfall, toolbar at the bottom.
Pure drawing functions over the app state; logic and input in app.py.

Trimui Brick / Knulli buttons (from BrickMesh): A=5 B=4 X=6 Y=7
L1=8 R1=9 Menu=12 Start=13 Select=14, D-pad = hat.
"""
import math
import time
from datetime import datetime

import pygame

from .config import (ACCENT, BG, BORDER, CENTER, CHAN_FILL, DIGIT_BG,
                     DIGIT_DIM, FFT_N, GAINS, GREEN, GRID, MODES, MUTED,
                     ORANGE, PANEL, PANEL_SEL, PEAK, RED, SELFTEST, SPEC_BG,
                     SQUELCH_LEVELS, STEPS, TEXT, TRACE, TRACE_FILL,
                     WF_ROW_HEIGHTS,
                     fmt_bandwidth, fmt_freq, fmt_span, fmt_squelch,
                     fmt_step)
from .contacts import CONTACT_FILTERS, CONTACT_TYPES
from .mapview import (HOME_COLOR, MAP_FILTERS, TILE, TYPE_COLORS,
                      latlon_to_world, meters_per_pixel)
from .route import fmt_km


class _CachedFont:
    """Font with a render cache: the waterfall screen redraws at
    20 fps and re-rendering ~40 text labels per frame in software
    was a large slice of the frame time on the Brick."""

    def __init__(self, font):
        self._font = font
        self._cache = {}

    def render(self, text, antialias, color, background=None):
        key = (text, color, background)
        surf = self._cache.get(key)
        if surf is None:
            if len(self._cache) > 384:
                self._cache.clear()
            surf = self._font.render(text, antialias, color, background) \
                if background is not None else \
                self._font.render(text, antialias, color)
            self._cache[key] = surf
        return surf

    def size(self, text):
        return self._font.size(text)


def _font(name, size, bold=False):
    return _CachedFont(pygame.font.SysFont(name, size, bold=bold))


class Fonts:
    def __init__(self):
        self.title = _font("dejavusans", 34, bold=True)
        self.lg = _font("dejavusans", 28, bold=True)
        self.md = _font("dejavusans", 23)
        self.sm = _font("dejavusans", 19)
        self.mono = _font("dejavusansmono", 20)
        self.mono_sm = _font("dejavusansmono", 16)
        self.digit = _font("dejavusansmono", 42, bold=True)
        self.label = _font("dejavusans", 14, bold=True)
        self.value = _font("dejavusans", 21, bold=True)
        self.value_sm = _font("dejavusans", 17, bold=True)
        # footer sizes, largest first: draw_footer picks the largest
        # that fits the screen width, so help text is never cut off
        self.footer = [_font("dejavusansmono", size)
                       for size in (16, 15, 14, 13)]


def flip():
    if not SELFTEST:
        pygame.display.flip()


def draw_header(app, subtitle):
    """Toolbar as in SDR#: logo, screen title, dongle status."""
    s, f = app.screen, app.fonts
    s.fill(BG)
    pygame.draw.rect(s, PANEL, (0, 0, app.W, 64))
    pygame.draw.line(s, ACCENT, (0, 64), (app.W, 64), 2)
    t = f.title.render("BrickSDR", True, TEXT)
    s.blit(t, (24, 13))
    col = GREEN if app.dongle_ok else RED
    d = f.sm.render(app.dongle_txt, True, col)
    sub_x = 24 + t.get_width() + 18
    avail = app.W - d.get_width() - 24 - sub_x - 12
    sub = f.md.render(subtitle, True, MUTED)
    if sub.get_width() > avail:  # long title + dongle status: shrink title
        sub = f.sm.render(subtitle, True, MUTED)
    if sub.get_width() <= avail:
        s.blit(sub, (sub_x, 20))
    s.blit(d, (app.W - d.get_width() - 24, 22))


def fit_text(fonts, text, max_width, color=None):
    """Largest font from the list whose rendering of text fits
    max_width; if none fits, the smallest font plus an ellipsis.
    Returns (rendered_surface, font)."""
    for font in fonts:
        if font.size(text)[0] <= max_width:
            return font.render(text, True, MUTED if color is None else color), font
    font = fonts[-1]
    while text and font.size(text + "…")[0] > max_width:
        text = text[:-1].rstrip()
    return font.render(text + "…", True, MUTED if color is None else color), font


def draw_footer(app, text):
    """Discreet button-help bar at the bottom, like the SDR# bar.
    One line, measured: the font shrinks if needed so the text is
    never wrapped or cut off at the right edge."""
    s, f = app.screen, app.fonts
    pygame.draw.rect(s, PANEL, (0, app.H - 46, app.W, 46))
    pygame.draw.line(s, BORDER, (0, app.H - 46), (app.W, app.H - 46), 1)
    t, _font = fit_text(f.footer, text, app.W - 40)
    s.blit(t, (20, app.H - 33))
    return t.get_width()


def _wrap(text, width, font=None):
    """Word wrap by pixel width when a font is given (measured, so
    lines never overflow their box), else by character count."""
    words, lines, cur = str(text).split(), [], ""

    def fits(s):
        if font is not None:
            return font.size(s)[0] <= width
        return len(s) <= width

    for w in words:
        trial = (cur + " " + w).strip()
        if cur and not fits(trial):
            lines.append(cur)
            cur = w
        else:
            cur = trial
    if cur:
        lines.append(cur)
    return lines


def draw_error_box(app, title, detail, hint):
    """A clear error message in the middle of the screen — never empty void."""
    s, f = app.screen, app.fonts
    box = pygame.Rect(96, 285, app.W - 192, 265)
    pygame.draw.rect(s, (58, 26, 26), box, border_radius=8)
    pygame.draw.rect(s, RED, box, 3, border_radius=8)
    s.blit(f.lg.render(title, True, RED), (box.x + 28, box.y + 20))
    y = box.y + 72
    for line in _wrap(detail, box.width - 56, f.md)[:4]:
        s.blit(f.md.render(line, True, TEXT), (box.x + 28, y))
        y += 32
    hint_t, _font = fit_text([f.sm, f.mono_sm], hint, box.width - 56,
                             ORANGE)
    s.blit(hint_t, (box.x + 28, box.bottom - 42))


def _draw_freq_digits(app, x, y):
    """Frequency display as in SDR#: digits in boxes, grouped by
    three, the active digit (step place) highlighted."""
    s, f = app.screen, app.fonts
    digits = str(int(app.freq)).rjust(9, "0")
    step_place = int(round(math.log10(STEPS[app.step_idx])))
    active = len(digits) - 1 - step_place
    first_sig = next((i for i, c in enumerate(digits) if c != "0"),
                     len(digits) - 1)
    box_w, box_h, sep_w = 42, 64, 16
    cx = x
    for i, c in enumerate(digits):
        if i and (len(digits) - i) % 3 == 0:
            dot = f.digit.render(".", True, MUTED)
            s.blit(dot, (cx + (sep_w - dot.get_width()) // 2, y + 8))
            cx += sep_w
        rect = pygame.Rect(cx, y, box_w, box_h)
        if i == active:
            pygame.draw.rect(s, (74, 44, 8), rect, border_radius=5)
            pygame.draw.rect(s, ORANGE, rect, 2, border_radius=5)
            # literal underline of the active digit (place selector)
            pygame.draw.line(s, ORANGE, (cx + 5, y + box_h - 7),
                             (cx + box_w - 5, y + box_h - 7), 4)
            col = (255, 220, 170)
        else:
            pygame.draw.rect(s, DIGIT_BG, rect, border_radius=5)
            pygame.draw.rect(s, BORDER, rect, 1, border_radius=5)
            col = DIGIT_DIM if i < first_sig else TEXT
        t = f.digit.render(c, True, col)
        s.blit(t, (cx + (box_w - t.get_width()) // 2,
                   y + (box_h - t.get_height()) // 2))
        cx += box_w + 3
    return cx


def _info_box(app, x, y, w, label, value, value_col=TEXT):
    s, f = app.screen, app.fonts
    pygame.draw.rect(s, DIGIT_BG, (x, y, w, 46), border_radius=5)
    pygame.draw.rect(s, BORDER, (x, y, w, 46), 1, border_radius=5)
    s.blit(f.label.render(label, True, MUTED), (x + 10, y + 4))
    s.blit(f.value.render(value, True, value_col), (x + 10, y + 19))


def _draw_top_panel(app):
    """Top as in SDR#: frequency digits, modes, band/gain/step,
    dongle and stream status."""
    s, f = app.screen, app.fonts
    wf = app.waterfall
    pygame.draw.rect(s, PANEL, (0, 0, app.W, 130))
    pygame.draw.line(s, BORDER, (0, 130), (app.W, 130), 1)

    _draw_freq_digits(app, 20, 16)
    mode = MODES[app.mode_idx]
    under = fmt_freq(app.freq)
    if getattr(app, "marker_mode", False):
        under += "   marker %s" % fmt_freq(app.marker_freq())
    elif getattr(app, "is_current_favorite", None) \
            and app.is_current_favorite():
        under += "   * favorite"
    rds = getattr(app.waterfall, "rds", None)
    if mode == "WFM" and rds is not None:
        if rds.ps:
            # keep it short so it does not overlap the USB status on the right
            under = "%s   RDS: %s" % (fmt_freq(app.freq), rds.ps)
            if rds.pi:
                under += "  PI %s" % rds.pi
        else:
            under = rds.status_text(app.current_bandwidth(mode))
        s.blit(f.sm.render(under, True,
                           ORANGE if getattr(app, "marker_mode", False)
                           else (GREEN if rds.ps else MUTED)), (24, 92))
        second = rds.rt or (("PTY: " + rds.pty_name)
                            if rds.ps and rds.pty > 0 else "")
        if second:
            s.blit(f.mono_sm.render(second[:54], True, MUTED), (24, 112))
    else:
        s.blit(f.sm.render(under, True,
                           ORANGE if getattr(app, "marker_mode", False)
                           else MUTED), (24, 92))

    rx, rw = 548, app.W - 548 - 20
    labels = ["SPECTRUM", "WFM", "NFM", "AM"]
    pill_w = (rw - 3 * 8) // 4
    for i, lab in enumerate(labels):
        rect = pygame.Rect(rx + i * (pill_w + 8), 14, pill_w, 38)
        active = i == app.mode_idx
        pygame.draw.rect(s, PANEL_SEL if active else DIGIT_BG, rect,
                         border_radius=5)
        pygame.draw.rect(s, ACCENT if active else BORDER, rect,
                         2 if active else 1, border_radius=5)
        font = f.value_sm if lab == "SPECTRUM" else f.value
        t = font.render(lab, True, TEXT if active else MUTED)
        s.blit(t, (rect.x + (pill_w - t.get_width()) // 2,
                   23 if lab == "SPECTRUM" else 21))

    bw_txt = fmt_bandwidth(app.current_bandwidth(mode)) \
        if mode != "off" else "—"
    box_w = (rw - 3 * 8) // 4
    _info_box(app, rx, 60, box_w, "BAND [L2/R2]", bw_txt,
              ACCENT if mode != "off" else MUTED)
    _info_box(app, rx + box_w + 8, 60, box_w, "GAIN [L1/R1]",
              "%.1f dB" % GAINS[app.gain_idx])
    _info_box(app, rx + 2 * (box_w + 8), 60, box_w, "STEP [X]",
              fmt_step(STEPS[app.step_idx]))
    # squelch: green while the gate is open, orange while closed
    if mode == "off":
        sql_txt, sql_col = "—", MUTED
    else:
        sql_txt = fmt_squelch(app.squelch_idx[mode])
        if app.current_squelch_db(mode) is None:
            sql_col = MUTED
        elif wf.squelch_open:
            sql_col = GREEN
            sql_txt += " ●"
        else:
            sql_col = ORANGE
            sql_txt += " ○"
    _info_box(app, rx + 3 * (box_w + 8), 60, box_w,
              "SQUELCH", sql_txt, sql_col)

    # status: dongle + lines/s + pause/tuning/audio
    parts = ["span %s" % fmt_span(app.view_span_hz())]
    if wf.fps and not wf.paused:
        parts.append("%.0f lines/s" % wf.fps)
    if getattr(app, "wf_row_height", None) \
            and app.wf_row_height() > 1:
        parts.append("%d px/line" % app.wf_row_height())
    if wf.paused:
        parts.append("PAUSED")
    if getattr(app, "tuning", False):
        parts.append("tuning…")
    rec = getattr(app, "recorder", None)
    if rec is not None and rec.active:
        parts.append("REC %.0f s" % rec.elapsed)
    if app.audio.status:
        parts.append(app.audio.status)
    col = GREEN if app.dongle_ok else RED
    t = None
    if parts:
        t = f.sm.render(" · ".join(parts), True,
                        RED if (rec is not None and rec.active) else MUTED)
    dongle_txt = app.dongle_txt
    if "USB" in dongle_txt and t is not None:
        # short form so span/lines status keeps its room
        dongle_txt = dongle_txt[dongle_txt.index("USB"):]
    avail = rw - (t.get_width() + 12 if t else 0)
    while dongle_txt and f.sm.size(dongle_txt)[0] > avail:
        dongle_txt = dongle_txt[:-2].rstrip() + "…"
        if len(dongle_txt) < 8:
            break
    s.blit(f.sm.render(dongle_txt, True, col), (rx, 108))
    if t:
        s.blit(t, (app.W - 20 - t.get_width(), 108))


_shade_cache = {}


def _channel_shading(app, x0, width, y0, y1, fill=True):
    """Channel-band rectangle around the center (SDR#). The
    translucent fill is cached and only drawn on the spectrum;
    on the waterfall (352 px tall, full width when zoomed) an
    alpha blit every frame was expensive, so border lines only."""
    s = app.screen
    wf = app.waterfall
    mode = MODES[app.mode_idx]
    if mode == "off" or not wf.sample_rate:
        return
    bw_px = int(app.current_bandwidth(mode)
                / float(app.view_span_hz()) * width)
    bw_px = max(3, min(width, bw_px))
    cx = x0 + width // 2
    if fill:
        key = (bw_px, y1 - y0)
        shade = _shade_cache.get(key)
        if shade is None:
            if len(_shade_cache) > 16:
                _shade_cache.clear()
            shade = pygame.Surface(key, pygame.SRCALPHA)
            shade.fill(CHAN_FILL)
            _shade_cache[key] = shade
        s.blit(shade, (cx - bw_px // 2, y0))
    for xx in (cx - bw_px // 2, cx - bw_px // 2 + bw_px):
        pygame.draw.line(s, ACCENT, (xx, y0), (xx, y1), 1)


def _draw_smeter(app, x1, y0):
    """S-meter overlay on the spectrum (top right): SNR in the
    channel as S0-S9+ (4 dB per S unit), segmented bar."""
    s, f = app.screen, app.fonts
    snr, label = app.signal_level()
    box = pygame.Rect(x1 - 252, y0 + 8, 244, 40)
    shade = pygame.Surface(box.size, pygame.SRCALPHA)
    shade.fill((10, 14, 24, 205))
    s.blit(shade, box.topleft)
    pygame.draw.rect(s, BORDER, box, 1, border_radius=5)
    txt = label if snr is None else "%s  SNR %.0f dB" % (label, snr)
    if app.waterfall.channel_db is not None:
        txt += "  %.0f dBFS" % app.waterfall.channel_db
    s.blit(f.value_sm.render(txt, True, PEAK if snr else MUTED),
           (box.x + 10, box.y + 3))
    # segmented bar: 9 segments + over-range
    seg_w, seg_gap = 20, 4
    filled = 0 if snr is None else min(10, int(snr // 4) +
                                       (1 if snr > 36 else 0))
    for i in range(10):
        rect = pygame.Rect(box.x + 10 + i * (seg_w + seg_gap),
                           box.y + 26, seg_w, 8)
        if i < filled:
            col = GREEN if i < 6 else (PEAK if i < 9 else RED)
            pygame.draw.rect(s, col, rect, border_radius=2)
        else:
            pygame.draw.rect(s, GRID, rect, 1, border_radius=2)


def draw_waterfall(app):
    """Main SDR#-style screen: frequency panel, spectrum with grid
    and channel band, scale, waterfall, help bar."""
    s, f = app.screen, app.fonts
    wf = app.waterfall
    s.fill(BG)
    _draw_top_panel(app)

    x0, x1 = 64, app.W - 20
    width = x1 - x0
    sy0, sy1 = 140, 306
    pygame.draw.rect(s, SPEC_BG, (x0, sy0, width, sy1 - sy0))
    # spectrum grid: vertical every 1/10 of the window, horizontal every 1/4 of the dB range
    for i in range(1, 10):
        xx = x0 + width * i // 10
        pygame.draw.line(s, GRID, (xx, sy0), (xx, sy1), 1)
    for i in range(1, 4):
        yy = sy0 + (sy1 - sy0) * i // 4
        pygame.draw.line(s, GRID, (x0, yy), (x1, yy), 1)
    pygame.draw.rect(s, BORDER, (x0, sy0, width, sy1 - sy0), 1)

    lo = hi = None
    if wf.spec_line:
        line = wf.spec_line
        start_bin, bin_count = wf.crop_bounds()
        crop = line[int(start_bin):int(start_bin + bin_count) + 1]
        noise = wf.display_noise_db
        if noise is None:
            noise = wf.noise_db or -60
        # Smooth the dB scale: recomputing lo/hi from every line's
        # noise/peak made the whole trace (and its labels) jump
        # up and down several times a second. EMA like the
        # waterfall span; a big step (retune to a loud band)
        # still settles within about a second.
        target_lo = noise - 8
        target_hi = target_lo + max(
            24.0, min(42.0, max(crop) - noise + 18))
        if getattr(app, "_spec_lo", None) is None:
            app._spec_lo, app._spec_hi = target_lo, target_hi
        else:
            app._spec_lo += (target_lo - app._spec_lo) * 0.12
            app._spec_hi += (target_hi - app._spec_hi) * 0.12
        lo, hi = app._spec_lo, app._spec_hi
        key = (wf.line_seq, width, sy1 - sy0, app.view_span_hz(),
               wf.sample_rate)
        if getattr(app, "_spec_cache_key", None) != key:
            # one point per FFT bin in the crop (<=512, far fewer
            # zoomed in), x scaled to the panel width
            n = len(crop)
            pts = []
            for i, v in enumerate(crop):
                x = i * (width - 1) // max(1, n - 1)
                y = (sy1 - sy0) - (v - lo) / (hi - lo) * (sy1 - sy0)
                pts.append((x, max(0, min(sy1 - sy0, y))))
            panel = pygame.Surface((width, sy1 - sy0), pygame.SRCALPHA)
            poly = [(0, sy1 - sy0)] + pts + [(width - 1, sy1 - sy0)]
            pygame.draw.polygon(panel, TRACE_FILL, poly)
            pygame.draw.lines(panel, TRACE, False, pts, 2)
            app._spec_cache = panel
            app._spec_cache_key = key
        s.blit(app._spec_cache, (x0, sy0))
    elif MODES[app.mode_idx] != "off" and not app.unified:
        s.blit(f.md.render("Audio mode %s — spectrum paused "
                           "(rtl_fm fallback, no C helper)"
                           % MODES[app.mode_idx],
                           True, MUTED), (x0 + 24, sy0 + 60))
    elif not wf.error:
        s.blit(f.md.render("Waiting for samples from the dongle…", True, MUTED),
               (x0 + 24, sy0 + 60))
    if lo is not None:
        for i in range(5):
            v = hi - (hi - lo) * i / 4.0
            yy = sy0 + (sy1 - sy0) * i // 4
            lab = f.mono_sm.render("%.0f" % v, True, MUTED)
            s.blit(lab, (x0 - lab.get_width() - 8, yy - 9))
        s.blit(f.label.render("dB", True, MUTED), (10, sy1 - 18))

    _channel_shading(app, x0, width, sy0, sy1)
    _draw_smeter(app, x1, sy0 + (36 if app.scanner.active else 0))
    cx = x0 + width // 2
    pygame.draw.line(s, CENTER, (cx, sy0), (cx, sy1), 2)
    marker_x = None
    if getattr(app, "marker_mode", False) and wf.sample_rate:
        frac = 0.5 + app.marker_offset / float(app.view_span_hz())
        marker_x = int(x0 + max(0.0, min(1.0, frac)) * width)
        pygame.draw.line(s, ORANGE, (marker_x, sy0), (marker_x, sy1), 3)
        lab = f.sm.render(fmt_freq(app.marker_freq()), True, (20, 14, 4))
        lx = max(x0, min(x1 - lab.get_width() - 12,
                         marker_x - lab.get_width() // 2 - 6))
        pygame.draw.rect(s, ORANGE,
                         (lx, sy0 + 6, lab.get_width() + 12, 28),
                         border_radius=4)
        s.blit(lab, (lx + 6, sy0 + 9))

    # frequency scale between the spectrum and the waterfall
    fy = sy1 + 4
    view_span = app.view_span_hz()
    decimals = 2 if view_span > 256_000 else 3
    for i in range(9):
        frac = i / 8.0
        f_hz = app.freq + (frac - 0.5) * view_span
        xx = x0 + frac * width
        pygame.draw.line(s, GRID, (xx, fy), (xx, fy + 6), 1)
        txt = "%.*f" % (decimals, f_hz / 1e6)
        lab = f.mono_sm.render(txt, True,
                               TEXT if i == 4 else MUTED)
        s.blit(lab, (max(x0, min(x1 - lab.get_width(),
                                 xx - lab.get_width() // 2)), fy + 8))
    s.blit(f.label.render("MHz", True, MUTED), (8, fy + 8))

    wy0, wy1 = fy + 32, app.H - 54
    surface = wf.apply_pending(width, wy1 - wy0)
    s.blit(surface, (x0, wy0))
    _channel_shading(app, x0, width, wy0, wy1, fill=False)
    pygame.draw.rect(s, BORDER, (x0, wy0, width, wy1 - wy0), 1)
    pygame.draw.line(s, CENTER, (cx, wy0), (cx, wy1), 1)
    if marker_x is not None:
        pygame.draw.line(s, ORANGE, (marker_x, wy0), (marker_x, wy1), 3)

    # dongle error = big message; audio-only error = banner,
    # the waterfall must keep working
    if wf.error and (app.unified or MODES[app.mode_idx] == "off"):
        draw_error_box(app, "Dongle unavailable", wf.error,
                       "[A] menu   D-pad = retry   [SEL+START] exit")
    elif not app.unified and MODES[app.mode_idx] != "off" and app.audio.error:
        draw_error_box(app, "Audio unavailable", app.audio.error,
                       "[Y] waterfall   [A] menu   [SEL+START] exit")
    elif not app.unified and MODES[app.mode_idx] != "off":
        draw_error_box(app, "Playing audio %s" % MODES[app.mode_idx],
                       "Waterfall paused — rtl_fm fallback (no "
                       "C helper). D-pad tuning works.",
                       "[Y] back to waterfall   [A] menu   [SEL+START] exit")
    elif wf.audio_error:
        banner = pygame.Rect(x0, app.H - 96, width, 34)
        pygame.draw.rect(s, (58, 26, 26), banner, border_radius=6)
        pygame.draw.rect(s, RED, banner, 2, border_radius=6)
        txt, _font = fit_text([f.sm, f.mono_sm], wf.audio_error,
                              width - 28, TEXT)
        s.blit(txt, (x0 + 14, app.H - 90))

    if getattr(app, "scanner", None) is not None and app.scanner.active:
        banner = pygame.Rect(x0, sy0, width, 36)
        pygame.draw.rect(s, (52, 36, 8), banner)
        pygame.draw.rect(s, ORANGE, banner, 2)
        s.blit(f.md.render(app.scanner.status_text(time.time()),
                           True, TEXT), (x0 + 14, sy0 + 6))
    if getattr(app, "squelch_edit", False):
        draw_squelch_overlay(app)
    if getattr(app, "zoom_edit", False):
        draw_zoom_overlay(app)
    if getattr(app, "wf_speed_edit", False):
        draw_wf_speed_overlay(app)
    draw_toast(app)
    if getattr(app, "wf_speed_edit", False):
        draw_footer(app, "Waterfall speed: ↑↓ row height "
                         "[B] or [X] done [SEL+START] exit")
    elif getattr(app, "zoom_edit", False):
        draw_footer(app, "Zoom: \u2190 out \u2192 in \u2191\u2193 floor "
                         "[B] done [SEL+START] exit")
    elif getattr(app, "squelch_edit", False):
        draw_footer(app, "Squelch: ↑↓ or [L2/R2] threshold "
                         "[B] or [Y] done [SEL+START] exit")
    elif getattr(app, "scanner", None) is not None and app.scanner.active:
        draw_footer(app, "Scanner: ←→ previous/next [B] stop on "
                         "current [A] menu [SEL+START] exit")
    elif getattr(app, "marker_mode", False):
        draw_footer(app, "Marker: ←→ step ↑↓ x10 [B] accept to center "
                         "[A] menu/cancel [SEL+START] exit")
    else:
        draw_footer(app, "←→ digit ↑↓ tune [Y] mode [hold Y] SQL "
                         "[hold B] zoom [hold X] speed [A] menu "
                         "[SEL+START] exit")
    flip()


def draw_toast(app):
    """Short message (e.g. added to Favorites) above the footer."""
    if not getattr(app, "fav_msg", "") or time.time() > app.fav_msg_until:
        return
    s, f = app.screen, app.fonts
    t = f.md.render(app.fav_msg, True, TEXT)
    rect = pygame.Rect((app.W - t.get_width()) // 2 - 18, app.H - 96,
                       t.get_width() + 36, 40)
    pygame.draw.rect(s, (16, 52, 32), rect, border_radius=6)
    pygame.draw.rect(s, GREEN, rect, 2, border_radius=6)
    s.blit(t, (rect.x + 18, rect.y + 7))


def _draw_menu_icon(s, icon, cx, cy, color, scale=1.0):
    """Small vector icons for the tile menu (no emoji, no assets)."""
    def pt(x, y):
        return (int(cx + x * scale), int(cy + y * scale))

    def line(points, width=5):
        pygame.draw.lines(
            s, color, False, [pt(x, y) for x, y in points],
            max(2, int(width * scale)))

    if icon == "star":
        points = []
        for i in range(10):
            angle = -math.pi / 2 + i * math.pi / 5
            radius = 34 if i % 2 == 0 else 15
            points.append(pt(math.cos(angle) * radius,
                             math.sin(angle) * radius))
        pygame.draw.polygon(s, color, points)
        pygame.draw.polygon(s, TEXT, points, max(2, int(2 * scale)))
    elif icon == "bands":
        # antenna mast with radiating arcs
        line([(0, 38), (0, -22)], 6)
        line([(-24, 38), (0, 8), (24, 38)], 5)
        pygame.draw.circle(s, color, pt(0, -28), max(4, int(7 * scale)))
        for radius in (20, 34, 48):
            rect = pygame.Rect(cx - radius * scale,
                               cy - 28 * scale - radius * scale,
                               radius * 2 * scale, radius * 2 * scale)
            pygame.draw.arc(s, color, rect, math.radians(35),
                            math.radians(145), max(2, int(4 * scale)))
    elif icon == "mesh":
        nodes = [(-38, 24), (-14, -30), (28, -18), (40, 28), (2, 8)]
        links = [(0, 4), (1, 4), (2, 4), (3, 4), (1, 2), (0, 1), (2, 3)]
        for a, b in links:
            pygame.draw.line(s, color, pt(*nodes[a]), pt(*nodes[b]),
                             max(2, int(4 * scale)))
        for node in nodes:
            pygame.draw.circle(s, PANEL, pt(*node),
                               max(5, int(11 * scale)))
            pygame.draw.circle(s, color, pt(*node),
                               max(5, int(11 * scale)),
                               max(2, int(4 * scale)))
            pygame.draw.circle(s, TEXT, pt(*node),
                               max(2, int(3 * scale)))
    elif icon == "decoder":
        # chip with a waveform through it
        rect = pygame.Rect(cx - 38 * scale, cy - 34 * scale,
                           76 * scale, 68 * scale)
        pygame.draw.rect(s, DIGIT_BG, rect, border_radius=8)
        pygame.draw.rect(s, color, rect, max(2, int(4 * scale)),
                         border_radius=8)
        for x in (-24, 0, 24):
            line([(x, -48), (x, -34)], 4)
            line([(x, 34), (x, 48)], 4)
        for y in (-18, 18):
            line([(-52, y), (-38, y)], 4)
            line([(38, y), (52, y)], 4)
        line([(-28, 0), (-16, 0), (-8, -18), (2, 18),
              (10, -10), (16, 0), (28, 0)], 5)
    elif icon == "tools":
        # sliders: scanner/tools without a cartoon wrench
        for x, knob_y in ((-34, -16), (0, 18), (34, -28)):
            line([(x, -42), (x, 42)], 5)
            pygame.draw.circle(s, PANEL, pt(x, knob_y),
                               max(6, int(13 * scale)))
            pygame.draw.circle(s, color, pt(x, knob_y),
                               max(6, int(13 * scale)),
                               max(2, int(5 * scale)))
    elif icon == "settings":
        # gear: spokes + hub
        for i in range(8):
            angle = i * math.pi / 4
            line([(math.cos(angle) * 25, math.sin(angle) * 25),
                  (math.cos(angle) * 43, math.sin(angle) * 43)], 9)
        pygame.draw.circle(s, color, pt(0, 0), max(8, int(29 * scale)))
        pygame.draw.circle(s, PANEL, pt(0, 0), max(5, int(16 * scale)))
        pygame.draw.circle(s, TEXT, pt(0, 0), max(3, int(6 * scale)))
    else:
        pygame.draw.circle(s, color, pt(0, 0), max(6, int(24 * scale)),
                           max(2, int(5 * scale)))


def draw_menu_tiles(app, tiles):
    """Main menu: six category tiles in a 3x2 grid."""
    draw_header(app, "Menu")
    s, f = app.screen, app.fonts
    margin, gap = 48, 22
    tile_w = (app.W - margin * 2 - gap * 2) // 3
    tile_h = 272
    top = 92
    for idx, tile in enumerate(tiles):
        col, row = idx % 3, idx // 3
        rect = pygame.Rect(margin + col * (tile_w + gap),
                           top + row * (tile_h + gap),
                           tile_w, tile_h)
        sel = idx == app.menu_tile_sel
        color = tile.get("color", ACCENT)
        pygame.draw.rect(s, PANEL_SEL if sel else PANEL, rect,
                         border_radius=14)
        pygame.draw.rect(s, color if sel else BORDER, rect,
                         4 if sel else 2, border_radius=14)
        pygame.draw.rect(s, color, (rect.x, rect.y, rect.width, 8),
                         border_radius=4)
        _draw_menu_icon(s, tile.get("icon"), rect.centerx,
                        rect.y + 82, color, 1.0)
        title = f.lg.render(tile["title"], True, TEXT)
        s.blit(title, (rect.centerx - title.get_width() // 2,
                       rect.y + 142))
        subtitle_lines = _wrap(tile.get("subtitle", ""),
                               rect.width - 36, f.sm)[:2]
        y = rect.y + 184
        for text in subtitle_lines:
            rendered = f.sm.render(text, True,
                                   (210, 228, 248) if sel else MUTED)
            s.blit(rendered,
                   (rect.centerx - rendered.get_width() // 2, y))
            y += 27
        badge = f.label.render(tile.get("count_label", ""), True,
                               color)
        badge_rect = pygame.Rect(
            rect.centerx - badge.get_width() // 2 - 12,
            rect.bottom - 38, badge.get_width() + 24, 24)
        pygame.draw.rect(s, DIGIT_BG, badge_rect, border_radius=12)
        pygame.draw.rect(s, color, badge_rect, 1, border_radius=12)
        s.blit(badge, (rect.centerx - badge.get_width() // 2,
                       badge_rect.y + 4))
    draw_toast(app)
    draw_footer(app, "D-pad choose  [A] open  [START] add favorite  "
                     "[B] waterfall  [SEL+START] exit")
    flip()


def draw_menu(app, items, group=None):
    title = group["title"] if group else "Menu"
    draw_header(app, "Menu — " + title)
    s, f = app.screen, app.fonts
    if group:
        color = group.get("color", ACCENT)
        pygame.draw.rect(s, color, (0, 66, app.W, 4))
    # 6 tall rows: title, plain-language "about" line, then the
    # smaller technical desc — every line fit_text-shrunk, never
    # wrapped or clipped
    per_page = 6
    start = max(0, min(app.menu_sel - per_page // 2,
                       max(0, len(items) - per_page)))
    y = 84
    for i in range(start, min(start + per_page, len(items))):
        item = items[i]
        rect = pygame.Rect(48, y, app.W - 96, 90)
        sel = i == app.menu_sel
        pygame.draw.rect(s, PANEL_SEL if sel else PANEL, rect,
                         border_radius=8)
        pygame.draw.rect(s, ACCENT if sel else BORDER, rect,
                         2 if sel else 1, border_radius=8)
        if sel:
            pygame.draw.rect(s, ORANGE, (48, y, 6, 90))
            pygame.draw.polygon(s, TEXT,
                                [(72, y + 32), (72, y + 58),
                                 (94, y + 45)])
        title_col = PEAK if item["kind"] == "favorite" and not sel else \
            (TEXT if sel else (201, 209, 217))
        title_text, _font = fit_text(
            [f.lg, f.md], item["title"], rect.width - 92, title_col)
        s.blit(title_text, (116, y + 5))
        about_text, _font = fit_text(
            [f.sm, f.mono_sm], item.get("about", ""),
            rect.width - 92,
            (190, 220, 250) if sel else (168, 188, 208))
        s.blit(about_text, (116, y + 39))
        desc_text, _font = fit_text(
            [f.mono_sm], item.get("desc", ""),
            rect.width - 92, MUTED)
        s.blit(desc_text, (116, y + 64))
        y += 98
    if len(items) > per_page:
        track = pygame.Rect(app.W - 36, 84, 8, per_page * 98 - 8)
        pygame.draw.rect(s, PANEL, track, border_radius=4)
        thumb_h = max(30, track.height * per_page // len(items))
        thumb_y = track.y + (track.height - thumb_h) * start // \
            max(1, len(items) - per_page)
        pygame.draw.rect(s, ACCENT, (track.x, thumb_y, 8, thumb_h),
                         border_radius=4)
    draw_toast(app)
    sel_item = items[app.menu_sel] if 0 <= app.menu_sel < len(items) else {}
    if sel_item.get("kind") == "favorite":
        draw_footer(app, "D-pad select  [A] tune  [X] delete favorite  "
                         "[B] categories  [SEL+START] exit")
    else:
        draw_footer(app, "D-pad select  [A] run  [START] add favorite  "
                         "[B] categories  [SEL+START] exit")
    flip()


def draw_running(app):
    item = app.job
    elapsed = time.time() - app.job_start
    draw_header(app, item["title"])
    s, f = app.screen, app.fonts
    if item["kind"] == "scan":
        total = item["duration"]
        frac = min(elapsed / total, 0.99)
        msg = "Scanning… %d s / %d s" % (int(elapsed), total)
    else:
        frac = None
        msg = "Testing the dongle… %d s" % int(elapsed)
    t = f.lg.render(msg, True, TEXT)
    s.blit(t, ((app.W - t.get_width()) // 2, 250))
    bar = pygame.Rect(112, 340, app.W - 224, 36)
    pygame.draw.rect(s, DIGIT_BG, bar, border_radius=5)
    pygame.draw.rect(s, BORDER, bar, 1, border_radius=5)
    if frac is not None:
        fill = pygame.Rect(bar.x + 3, bar.y + 3,
                           int((bar.width - 6) * frac), bar.height - 6)
        pygame.draw.rect(s, PANEL_SEL, fill, border_radius=4)
    else:
        pos = int((elapsed * 260) % (bar.width - 160))
        fill = pygame.Rect(bar.x + 3 + pos, bar.y + 3, 160, bar.height - 6)
        pygame.draw.rect(s, PANEL_SEL, fill, border_radius=4)
    hint = f.md.render("Do not unplug the dongle", True, MUTED)
    s.blit(hint, ((app.W - hint.get_width()) // 2, 420))
    draw_footer(app, "[B] cancel  [SEL+START] exit")
    flip()


def draw_text(app):
    draw_header(app, app.text_title)
    s, f = app.screen, app.fonts
    pygame.draw.rect(s, SPEC_BG, (36, 84, app.W - 72, app.H - 84 - 62),
                     border_radius=5)
    pygame.draw.rect(s, BORDER, (36, 84, app.W - 72, app.H - 84 - 62),
                     1, border_radius=5)
    y = 100
    wrapped = []
    for ln in app.text_lines:
        # wrap by measured pixels: mono 20 fits ~75 chars, not 86
        while f.mono.size(ln)[0] > app.W - 72 - 40:
            cut = len(ln)
            while cut > 1 and f.mono.size(ln[:cut])[0] > app.W - 72 - 40:
                cut -= 1
            space = ln.rfind(" ", 0, cut)
            if space > cut // 2:      # prefer breaking at a space
                cut = space
            wrapped.append(ln[:cut].rstrip())
            ln = "    " + ln[cut:].lstrip()
        wrapped.append(ln)
    for line in wrapped:
        if y > app.H - 100:
            break
        col = TEXT
        low = line.lower()
        if "found" in low or "tuner" in low or "using device" in low:
            col = GREEN
        elif "error" in low or "abort" in low:
            col = ORANGE
        s.blit(f.mono.render(line, True, col), (56, y))
        y += 27
    draw_footer(app, "[B] back to menu  [SEL+START] exit")
    flip()


def draw_spectrum(app):
    draw_header(app, app.spec_title)
    s, f = app.screen, app.fonts
    freqs, peak, noise = app.spec
    x0, y0, x1, y1 = 96, 150, app.W - 48, app.H - 150
    pygame.draw.rect(s, SPEC_BG, (x0 - 12, y0 - 12, x1 - x0 + 24,
                                   y1 - y0 + 24), border_radius=5)
    pygame.draw.rect(s, BORDER, (x0 - 12, y0 - 12, x1 - x0 + 24,
                                  y1 - y0 + 24), 1, border_radius=5)
    fmin, fmax = freqs[0], freqs[-1]
    vmax = max(peak)
    vmin = min(min(peak), noise - 5)
    pad = max((vmax - vmin) * 0.12, 3)
    vmax += pad
    vmin -= pad

    def px(fr):
        return x0 + (fr - fmin) / (fmax - fmin) * (x1 - x0) \
            if fmax > fmin else x0

    def py(v):
        return y1 - (v - vmin) / (vmax - vmin) * (y1 - y0)

    for i in range(6):
        v = vmin + (vmax - vmin) * i / 5
        yy = py(v)
        pygame.draw.line(s, GRID, (x0, yy), (x1, yy), 1)
        lab = f.mono_sm.render("%.0f" % v, True, MUTED)
        s.blit(lab, (x0 - lab.get_width() - 16, yy - 10))
    s.blit(f.sm.render("dB", True, MUTED), (36, y0 - 40))
    for i in range(6):
        fr = fmin + (fmax - fmin) * i / 5
        xx = px(fr)
        pygame.draw.line(s, GRID, (xx, y0), (xx, y1), 1)
        txt = ("%.3f" % fr) if (fmax - fmin) < 2 else ("%.1f" % fr)
        lab = f.mono_sm.render(txt, True, MUTED)
        s.blit(lab, (xx - lab.get_width() // 2, y1 + 14))
    mhz_lab = f.sm.render("MHz", True, MUTED)
    s.blit(mhz_lab, (x1 - mhz_lab.get_width(), y1 + 40))
    pygame.draw.line(s, ORANGE, (x0, py(noise)), (x1, py(noise)), 1)
    if app.spec_marker and fmin <= app.spec_marker <= fmax:
        xx = px(app.spec_marker)
        for yy in range(y0, y1, 14):
            pygame.draw.line(s, CENTER, (xx, yy), (xx, min(yy + 7, y1)), 2)
    width = x1 - x0
    if len(freqs) > width:
        pts = []
        per = len(freqs) / float(width)
        for i in range(width):
            a = int(i * per)
            b = max(a + 1, int((i + 1) * per))
            pts.append((x0 + i, py(max(peak[a:b]))))
    else:
        pts = [(px(fr), py(v)) for fr, v in zip(freqs, peak)]
    if len(pts) > 1:
        fill = pygame.Surface((width, y1 - y0), pygame.SRCALPHA)
        local = [(p[0] - x0, p[1] - y0) for p in pts]
        pygame.draw.polygon(fill, TRACE_FILL,
                            [(0, y1 - y0)] + local + [(width - 1, y1 - y0)])
        s.blit(fill, (x0, y0))
        pygame.draw.lines(s, TRACE, False, pts, 2)
    peak_i = max(range(len(peak)), key=lambda i: peak[i])
    pf, pv = freqs[peak_i], peak[peak_i]
    pygame.draw.circle(s, PEAK, (int(px(pf)), int(py(pv))), 7)
    pygame.draw.circle(s, BG, (int(px(pf)), int(py(pv))), 3)
    info = "Peak: %.3f MHz  %.1f dB   |   noise: %.1f dB   |   SNR ~ %.1f dB" % (
        pf, pv, noise, pv - noise)
    s.blit(f.sm.render(info, True, PEAK), (96, 100))
    if app.spec_file:
        s.blit(f.sm.render("Saved: " + app.spec_file, True, MUTED),
               (48, app.H - 100))
    draw_footer(app, "[B] back to menu  [SEL+START] exit")
    flip()


def draw_decoder(app):
    """433 MHz devices: device list (last values) on top, frame
    list below with D-pad selection, A details, L1/R1 gain."""
    draw_header(app, "433 MHz — remotes, weather, doorbells")
    s, f = app.screen, app.fonts
    dec = app.decoder
    stat = ("Listening: %d s    Frames: %d    Devices: %d    "
            "Gain: %.1f dB" % (dec.elapsed, dec.count,
                               len(dec.devices), GAINS[app.gain_idx]))
    s.blit(fit_text([f.md, f.sm], stat, app.W - 72, ACCENT)[0],
           (36, 80))
    log_stat = dec.logger.status() if dec.logger else "LOG off"
    s.blit(fit_text([f.sm, f.mono_sm],
                    "EV1527 remotes, Nexus/Fine Offset weather, "
                    "doorbells, switches, TPMS   " + log_stat,
                    app.W - 72, MUTED)[0], (36, 112))
    if dec.error:
        draw_error_box(app, "433 MHz decoder unavailable", dec.error,
                       "[B] menu   [SEL+START] exit")
        draw_footer(app, "[B] menu  [SEL+START] exit")
        flip()
        return
    devices = dec.device_list()
    if not devices:
        s.blit(fit_text([f.lg, f.md],
                        "Listening\u2026 waiting for 433 MHz devices",
                        app.W - 96, MUTED)[0], (48, 190))
        s.blit(fit_text([f.sm, f.mono_sm],
                        "Press a remote, wait for a weather sensor, "
                        "or ring a wireless doorbell nearby.",
                        app.W - 96, MUTED)[0], (48, 242))
    y = 148
    for dev in devices[:3]:
        rect = pygame.Rect(36, y, app.W - 72, 62)
        pygame.draw.rect(s, PANEL, rect, border_radius=5)
        pygame.draw.rect(s, BORDER, rect, 1, border_radius=5)
        pygame.draw.rect(s, GREEN, (36, y, 6, 62))
        title = "%s   %s — %s" % (dev["when"], dev["model"],
                                  dev["category"])
        s.blit(fit_text([f.md, f.sm], title, app.W - 72 - 48,
                        GREEN)[0], (60, y + 5))
        detail = dev["detail"]
        if dev.get("snr_db") is not None:
            detail += "   SNR %.0f dB" % dev["snr_db"]
        detail += "   x%d" % dev["count"]
        s.blit(fit_text(f.footer, detail, app.W - 72 - 48,
                        TEXT)[0], (60, y + 35))
        y += 70
    if devices:
        s.blit(f.sm.render("Frames (newest first):", True, MUTED),
               (36, y + 2))
        y += 30
    rev = list(reversed(dec.frames))
    sel = app.decoder_selected()
    sel_idx = next((i for i, fr in enumerate(rev) if fr is sel), 0)
    start = max(0, min(sel_idx - 1, len(rev) - 3)) if rev else 0
    for frame in rev[start:start + 3]:
        if y > app.H - 120:
            break
        rect = pygame.Rect(36, y, app.W - 72, 58)
        pygame.draw.rect(s, PANEL_SEL if frame is sel else PANEL,
                         rect, border_radius=5)
        pygame.draw.rect(s, ACCENT if frame is sel else BORDER,
                         rect, 3 if frame is sel else 1,
                         border_radius=5)
        s.blit(fit_text([f.md, f.sm],
                        "%s   %s" % (frame.get("when", ""),
                                     frame.get("title", "?")),
                        app.W - 72 - 48, TEXT)[0], (60, y + 4))
        s.blit(fit_text(f.footer, frame.get("detail", ""),
                        app.W - 72 - 48, MUTED)[0], (60, y + 32))
        y += 66
    draw_footer(app, "[D-pad] select  [A] details  [L1/R1] gain  "
                     "[B] menu  [SEL+START] exit")
    flip()


def draw_adsb(app):
    """ADS-B 1090 MHz decoder: aircraft list as in dump1090."""
    draw_header(app, "ADS-B — airplanes overhead 1090 MHz")
    s, f = app.screen, app.fonts
    dec = app.adsb
    planes = dec.store.list()
    stat = "Listening: %d s    Messages: %d    Aircraft: %d    Gain: %.1f dB" % (
        dec.elapsed, dec.store.messages, len(planes), dec.gain_db)
    s.blit(f.md.render(stat, True, ACCENT), (36, 80))
    s.blit(f.sm.render(
        "The 868 MHz antenna is weak at 1090 MHz — a better 1090 "
        "antenna or more height = more aircraft.", True, ORANGE), (36, 112))
    if dec.error:
        draw_error_box(app, "ADS-B unavailable", dec.error,
                       "[B] menu   [SEL+START] exit")
        draw_footer(app, "[B] menu  [SEL+START] exit")
        flip()
        return
    if not planes:
        s.blit(f.lg.render("Listening on 1090 MHz… waiting for aircraft",
                           True, MUTED), (48, 190))
        s.blit(f.sm.render(
            "Traffic overhead comes in waves; with a weak antenna "
            "the first frame may take a while.", True, MUTED), (48, 242))
    y = 148
    for ac in planes[:7]:
        if y > app.H - 120:
            break
        rect = pygame.Rect(36, y, app.W - 72, 66)
        pygame.draw.rect(s, PANEL, rect, border_radius=5)
        pygame.draw.rect(s, BORDER, rect, 1, border_radius=5)
        pygame.draw.rect(s, ACCENT, (36, y, 6, 66))
        title = ac["icao"]
        if ac["callsign"]:
            title += "   " + ac["callsign"]
        s.blit(f.md.render(title, True, TEXT), (60, y + 6))
        parts = []
        if ac["alt_ft"] is not None:
            parts.append("%d ft" % ac["alt_ft"])
        if ac["speed_kt"] is not None:
            parts.append("%d kt" % ac["speed_kt"])
        if ac["heading"] is not None:
            parts.append("heading %03d°" % ac["heading"])
        if ac["vert_fpm"]:
            parts.append("%+d ft/min" % ac["vert_fpm"])
        if ac["lat"] is not None:
            parts.append("%.4f, %.4f" % (ac["lat"], ac["lon"]))
        parts.append("%d msgs" % ac["msgs"])
        age = int(time.time() - ac["last"])
        parts.append("%d s ago" % age)
        s.blit(fit_text([f.mono_sm], "   ".join(parts),
                        app.W - 72 - 48, MUTED)[0], (60, y + 38))
        y += 76
    draw_footer(app, "[Y] airplanes on map  [L1/R1] gain  [B] menu  "
                     "[SEL+START] exit")
    flip()


def draw_extdecoder(app):
    """Generic frame-list screen for the extra decoders
    (LoRaWAN/APRS/POCSAG/AIS/ACARS/sonde/NOAA/DMR/Meshtastic):
    newest first, D-pad selection, A details, Y map when the
    frame carries a position, L1/R1 gain, B back to the menu."""
    info = app.ext_info()
    dec = info["decoder"]
    draw_header(app, info["subtitle"])
    s, f = app.screen, app.fonts
    extra = ""
    if hasattr(dec, "status_text"):
        try:
            extra = "    " + dec.status_text()
        except Exception:
            extra = ""
    stat = ("Listening: %d s    Frames: %d    Gain: %.1f dB%s"
            % (dec.elapsed, dec.count, GAINS[app.gain_idx], extra))
    s.blit(fit_text([f.md, f.sm], stat, app.W - 72, ACCENT)[0],
           (36, 80))
    log_stat = dec.logger.status() if getattr(dec, "logger", None) \
        else "LOG off"
    s.blit(fit_text([f.sm, f.mono_sm],
                    info.get("about", "") + "  ·  " + info["hint"]
                    + "   " + log_stat,
                    app.W - 72, MUTED)[0], (36, 112))
    if dec.error:
        draw_error_box(app, info["title"] + " unavailable", dec.error,
                       "[B] menu   [SEL+START] exit")
        draw_footer(app, "[B] menu  [SEL+START] exit")
        flip()
        return
    if not dec.frames:
        s.blit(fit_text([f.lg, f.md],
                        "Listening\u2026 waiting for frames",
                        app.W - 96, MUTED)[0], (48, 190))
        s.blit(fit_text([f.sm, f.mono_sm], info["wait"],
                        app.W - 96, MUTED)[0], (48, 242))
    rev = list(reversed(dec.frames))
    sel = app.ext_selected()
    sel_idx = next((i for i, fr in enumerate(rev) if fr is sel), 0)
    start = max(0, min(sel_idx - 2, len(rev) - 6)) if rev else 0
    y = 148
    for frame in rev[start:start + 6]:
        if y > app.H - 140:
            break
        rect = pygame.Rect(36, y, app.W - 72, 84)
        pygame.draw.rect(s, PANEL_SEL if frame is sel else PANEL,
                         rect, border_radius=5)
        pygame.draw.rect(s, ACCENT if frame is sel else BORDER,
                         rect, 3 if frame is sel else 1,
                         border_radius=5)
        ok = frame.get("crc_ok", True)
        pygame.draw.rect(s, GREEN if ok else RED, (36, y, 6, 84))
        title = "%s   %s" % (frame.get("when", ""),
                              frame.get("title", "?"))
        if not ok:
            title += "   CRC FAIL"
        s.blit(fit_text([f.md, f.sm], title, app.W - 72 - 48,
                        TEXT if ok else ORANGE)[0], (60, y + 6))
        s.blit(fit_text(f.footer, frame.get("detail", ""),
                        app.W - 72 - 48, MUTED)[0], (60, y + 38))
        parts = []
        if frame.get("freq_hz"):
            parts.append("%.4f MHz" % (frame["freq_hz"] / 1e6))
        if frame.get("lat") is not None and \
                frame.get("lon") is not None:
            parts.append("%.5f, %.5f" % (frame["lat"], frame["lon"]))
        for key, fmt in (("snr_db", "SNR %.1f"),
                         ("level_dbfs", "%.0f dBFS"),
                         ("cfo_hz", "CFO %+d")):
            if frame.get(key) is not None:
                parts.append(fmt % frame[key])
        s.blit(fit_text(f.footer, "  ".join(parts),
                        app.W - 72 - 48, MUTED)[0], (60, y + 60))
        y += 94
    draw_footer(app, "[D-pad] select  [A] details  [Y] map  "
                     "[L1/R1] gain  [B] menu  [SEL+START] exit")
    flip()


def draw_meshcore(app):
    """MeshCore decoder: LoRa SF8 frame list (metadata; channel
    and direct payloads are encrypted, adverts show the node)."""
    draw_header(app, "MeshCore — our LoRa mesh chat 869.618")
    s, f = app.screen, app.fonts
    dec = app.meshcore
    n_contacts = len(app.contacts) if getattr(app, "contacts", None) \
        else 0
    stat = ("Listening: %d s    Frames: %d    CRC fail: %d    "
            "Preambles: %d    Gain: %.1f dB    Contacts: %d"
            % (dec.elapsed, dec.count, dec.crc_fail, dec.preambles,
               dec.gain_db, n_contacts))
    s.blit(fit_text([f.md, f.sm], stat, app.W - 72, ACCENT)[0],
           (36, 80))
    log_stat = dec.logger.status() if getattr(dec, "logger", None) \
        else "LOG off"
    s.blit(fit_text([f.sm, f.mono_sm],
                    "SF8/BW62.5/CR4/8 — known channels decrypt   "
                    + log_stat,
                    app.W - 72, MUTED)[0], (36, 112))
    if dec.error:
        draw_error_box(app, "MeshCore decoder unavailable", dec.error,
                       "[B] menu   [SEL+START] exit")
        draw_footer(app, "[B] menu  [SEL+START] exit")
        flip()
        return
    if not dec.frames:
        s.blit(f.lg.render("Listening on 869.618 MHz… waiting for "
                           "MeshCore frames", True, MUTED), (48, 190))
        s.blit(f.sm.render(
            "A quiet mesh can take a while — send a test ping from "
            "a node or wait for an advert/relay copy.", True, MUTED),
            (48, 242))
    # newest first; the window follows the D-pad selection
    rev = list(reversed(dec.frames))
    sel = app.meshcore_selected()
    sel_idx = next((i for i, fr in enumerate(rev) if fr is sel), 0)
    start = max(0, min(sel_idx - 2, len(rev) - 6)) if rev else 0
    y = 148
    for frame in rev[start:start + 6]:
        if y > app.H - 140:
            break
        rect = pygame.Rect(36, y, app.W - 72, 84)
        pygame.draw.rect(s, PANEL_SEL if frame is sel else PANEL,
                         rect, border_radius=5)
        pygame.draw.rect(s, ACCENT if frame is sel else BORDER,
                         rect, 3 if frame is sel else 1,
                         border_radius=5)
        bar = GREEN if frame["crc_ok"] else RED
        pygame.draw.rect(s, bar, (36, y, 6, 84))
        title = "%s   %s   %s" % (frame["when"], frame["title"],
                                  frame["route"])
        if frame["title"] != frame["type"]:
            title = "%s   %s   %s · %s" % (
                frame["when"], frame["title"], frame["type"],
                frame["route"])
        sender = frame.get("sender_label") or ""
        dest = frame.get("dest_label") or ""
        if sender and dest and sender not in title:
            title += "   %s -> %s" % (sender, dest)
        if not frame["crc_ok"]:
            title += "   CRC FAIL"
        s.blit(fit_text([f.md, f.sm], title, app.W - 72 - 48,
                        TEXT if frame["crc_ok"] else ORANGE)[0],
               (60, y + 6))
        # line 2: path with node names; line 3: metrics + detail,
        # so a long path never pushes SNR/CFO off the card
        labels = frame.get("path_labels") or frame["path"]
        path_line = "%d hops" % frame["hops"]
        if labels:
            path_line += "  via " + " > ".join(labels)
        s.blit(fit_text(f.footer, path_line, app.W - 72 - 48,
                        MUTED)[0], (60, y + 36))
        parts = ["%dB" % frame["len"]]
        if frame.get("snr_db") is not None:
            parts.append("SNR %.1f" % frame["snr_db"])
        if frame.get("level_dbfs") is not None:
            parts.append("%.0f dBFS" % frame["level_dbfs"])
        if frame.get("cfo_hz") is not None:
            parts.append("CFO %+d" % frame["cfo_hz"])
        if frame["detail"]:
            parts.append(frame["detail"].replace("  ", " "))
        s.blit(fit_text(f.footer, "  ".join(parts),
                        app.W - 72 - 48, MUTED)[0], (60, y + 58))
        y += 94
    draw_footer(app, "[D-pad] select  [A] details  [Y] route  "
                     "[hold A] contacts  [L1/R1] gain  [B] menu")
    flip()


def _candidate_lines(app, prefix, types=None):
    """Contact candidates for a hash, one display line each:
    name (type, distance, key prefix, position).  A 1-byte hash
    often matches several contacts — all are shown, nearest
    first, never guessed."""
    book = app.contacts
    if not prefix or not len(book):
        return []
    lines = []
    for c in book.candidates(prefix, types=types):
        bits = [book.describe(c), "key %s" % c["key"][:8]]
        if c["lat"] is not None:
            bits.append("%.5f, %.5f" % (c["lat"], c["lon"]))
        lines.append("  - %s  (%s)" % (c["name"], ", ".join(bits)))
    return lines


def draw_frame_detail(app):
    """One MeshCore frame in full: candidates, path, metrics,
    airtime and the raw hex.  D-pad up/down scrolls; frames keep
    arriving in the background."""
    draw_header(app, "MeshCore frame details")
    s, f = app.screen, app.fonts
    frame = app.meshcore_detail_frame or app.meshcore_selected()
    if frame is None:
        s.blit(f.lg.render("No frame selected", True, MUTED),
               (48, 190))
        draw_footer(app, "[B] back to frames  [SEL+START] exit")
        flip()
        return
    crc = "CRC OK" if frame["crc_ok"] else "CRC FAIL"
    stat = "%s   %s   %s   %s" % (frame["when"], frame["type"],
                                  frame["route"], crc)
    s.blit(fit_text([f.md, f.sm], stat, app.W - 72,
                    GREEN if frame["crc_ok"] else RED)[0], (36, 80))
    lines = []
    lines.append("Header 0x%02x  version %d  route %s  type %s"
                 % (frame.get("header", 0), frame.get("version", 0),
                    frame["route"], frame["type"]))
    if frame.get("transport"):
        lines.append("Transport scope %04x / %04x"
                     % frame["transport"])
    if frame.get("sender_key"):
        lines.append("Sender key %s…" % frame["sender_key"][:16])
        lines.extend(_candidate_lines(app, frame["sender_key"]))
    elif frame.get("src_hash"):
        lines.append("Sender hash %s (%s)"
                     % (frame["src_hash"],
                        frame.get("sender_label") or "?"))
        lines.extend(_candidate_lines(app, frame["src_hash"]))
    if frame.get("dest_hash"):
        lines.append("Destination hash %s (%s)"
                     % (frame["dest_hash"],
                        frame.get("dest_label") or "?"))
        lines.extend(_candidate_lines(app, frame["dest_hash"]))
    if frame.get("channel_hash"):
        if frame.get("channel_name"):
            lines.append("Channel %s (hash %s, decrypted)"
                         % (frame["channel_name"],
                            frame["channel_hash"]))
            lines.append("    %s: %s"
                         % (frame.get("channel_sender") or "?",
                            frame.get("channel_text") or ""))
            if frame.get("channel_ts"):
                lines.append("    sender timestamp %s" % datetime.fromtimestamp(
                    frame["channel_ts"]).strftime("%Y-%m-%d %H:%M:%S"))
        else:
            lines.append("Channel hash %s (unknown channel, "
                         "encrypted)" % frame["channel_hash"])
    advert = frame.get("advert")
    if advert:
        lines.append("Advert: %s  (%s)"
                     % (advert.get("name") or "?",
                        advert.get("node_type") or "node"))
        if advert.get("lat") is not None:
            lines.append("    position %.5f, %.5f"
                         % (advert["lat"], advert["lon"]))
    lines.append("Path: %d hops, %d-byte hashes"
                 % (frame["hops"], frame["hash_size"]))
    labels = frame.get("path_labels") or frame["path"]
    for i, (h, label) in enumerate(zip(frame["path"], labels), 1):
        lines.append("    %d. %s  [%s]" % (i, label, h))
        cands = _candidate_lines(app, h, types=(2, 3))
        if len(cands) > 1:
            lines.extend("  " + c for c in cands)
    metrics = ["length %d B" % frame["len"],
               "payload %d B" % frame["payload_len"],
               "airtime ~%.0f ms" % frame.get("airtime_ms", 0)]
    if frame.get("snr_db") is not None:
        metrics.append("SNR %.1f dB" % frame["snr_db"])
    if frame.get("level_dbfs") is not None:
        metrics.append("level %.0f dBFS" % frame["level_dbfs"])
    if frame.get("cfo_hz") is not None:
        metrics.append("CFO %+d Hz" % frame["cfo_hz"])
    metrics.append(crc)
    lines.append("  ·  ".join(metrics))
    if frame["detail"]:
        lines.append(frame["detail"].replace("  ", " "))
    raw = frame.get("hex") or ""
    if raw:
        lines.append("Packet hex (%d B):" % (len(raw) // 2))
        grouped = " ".join(raw[i:i + 2]
                           for i in range(0, len(raw), 2))
        lines.extend("    " + ln for ln in
                     _wrap(grouped, app.W - 120, f.mono_sm))
        payload_hex = raw[frame.get("payload_offset", 0) * 2:]
        if payload_hex and payload_hex != raw:
            lines.append("Payload hex (%d B, encrypted where "
                         "applicable):" % (len(payload_hex) // 2))
            grouped = " ".join(payload_hex[i:i + 2] for i in
                               range(0, len(payload_hex), 2))
            lines.extend("    " + ln for ln in
                         _wrap(grouped, app.W - 120, f.mono_sm))
    # scrollable text area
    area = pygame.Rect(36, 118, app.W - 72, app.H - 118 - 56)
    pygame.draw.rect(s, SPEC_BG, area, border_radius=5)
    pygame.draw.rect(s, BORDER, area, 1, border_radius=5)
    wrapped = []
    for ln in lines:
        wrapped.extend(_wrap(ln, area.width - 40, f.mono_sm)
                       or [""])
    rows = (area.height - 20) // 24
    scroll = max(0, min(app.meshcore_detail_scroll,
                        max(0, len(wrapped) - rows)))
    app.meshcore_detail_scroll = scroll
    y = area.y + 10
    for ln in wrapped[scroll:scroll + rows]:
        s.blit(f.mono_sm.render(ln, True, TEXT), (area.x + 20, y))
        y += 24
    if len(wrapped) > rows:
        bar_h = max(24, area.height * rows // len(wrapped))
        bar_y = area.y + (area.height - bar_h) * scroll // \
            max(1, len(wrapped) - rows)
        pygame.draw.rect(s, ACCENT,
                         (area.right - 8, bar_y, 4, bar_h))
    draw_footer(app, "[D-pad up/down] scroll  [Y] route map  "
                     "[B] back to frames  [SEL+START] exit")
    flip()


def _map_label(s, f, text, x, y, area, color, dy=0):
    """Name label with a dark backing, kept inside the map area."""
    t = f.value_sm.render(text, True, color)
    lx = max(area.x + 6, min(x + 14, area.right - t.get_width() - 6))
    ly = max(area.y + 52, min(y - 26 + dy, area.bottom - 40))
    bg = pygame.Rect(lx - 5, ly - 3, t.get_width() + 10,
                     t.get_height() + 6)
    shade = pygame.Surface(bg.size, pygame.SRCALPHA)
    shade.fill((10, 16, 28, 220))
    s.blit(shade, bg.topleft)
    s.blit(t, (lx, ly))


def _draw_route(app, area):
    """Route overlay: advert trail, route polyline with numbered
    points, segment distances, missing-node notes."""
    s, f = app.screen, app.fonts
    mv = app.map_view
    route = mv.route

    def xy(lat, lon):
        x, y = mv.project(lat, lon, area.width, area.height)
        return int(area.x + x), int(area.y + y)

    # advert position trail (history from the frame log)
    trail = route.get("trail") or []
    if len(trail) > 1:
        pts = [xy(t["lat"], t["lon"]) for t in trail]
        if route["points"]:
            pts.append(xy(route["points"][0]["lat"],
                          route["points"][0]["lon"]))
        pygame.draw.lines(s, (150, 90, 200), False, pts, 3)
        for x, y in pts[:-1]:
            pygame.draw.circle(s, (200, 150, 255), (x, y), 5)
            pygame.draw.circle(s, (10, 12, 16), (x, y), 5, 1)
    # route polyline: dark casing, then orange
    pts = [xy(p["lat"], p["lon"]) for p in route["points"]]
    if len(pts) > 1:
        pygame.draw.lines(s, (10, 12, 16), False, pts, 9)
        pygame.draw.lines(s, ORANGE, False, pts, 5)
    # segment distances at midpoints
    for (a, b), km in zip(zip(pts, pts[1:]), route["segments"]):
        mx, my = (a[0] + b[0]) // 2, (a[1] + b[1]) // 2
        if area.collidepoint(mx, my):
            _map_label(s, f, fmt_km(km), mx - 8, my + 18, area,
                       PEAK)
    # numbered points with names
    role_colors = {"sender": GREEN, "relay": ACCENT,
                   "dest": (255, 120, 200), "receiver": HOME_COLOR}
    for i, (p, (x, y)) in enumerate(zip(route["points"], pts), 1):
        color = role_colors.get(p["role"], TEXT)
        pygame.draw.circle(s, color, (x, y), 13)
        pygame.draw.circle(s, (10, 12, 16), (x, y), 13, 2)
        num = f.value_sm.render(str(i), True, (10, 12, 16))
        s.blit(num, (x - num.get_width() // 2,
                     y - num.get_height() // 2))
        _map_label(s, f, "%d %s (%s)" % (i, p["name"], p["role"]),
                   x, y, area, color, dy=int(((i % 4) - 1.5) * 34))
    # missing / ambiguous nodes note
    notes = route.get("missing") or []
    if notes:
        lines = ["not on map: " + "; ".join(notes)]
        t = fit_text([f.sm, f.mono_sm], lines[0], area.width - 48,
                     ORANGE)[0]
        box = pygame.Rect(area.x + 12, area.bottom - 122,
                          t.get_width() + 24, 36)
        shade = pygame.Surface(box.size, pygame.SRCALPHA)
        shade.fill((10, 16, 28, 230))
        s.blit(shade, box.topleft)
        pygame.draw.rect(s, ORANGE, box, 1, border_radius=5)
        s.blit(t, (box.x + 12, box.y + 7))


def draw_map(app):
    """Offline map: local OSM tiles, contact points by type,
    home marker, scale bar and OSM attribution.  Route mode
    (Y in the decoder) draws one frame's route instead."""
    mv0 = app.map_view
    draw_header(app, mv0.live_title if mv0.live_provider
                else "MeshCore route — offline map"
                if mv0.route else "MeshCore map — offline")
    s, f = app.screen, app.fonts
    mv = app.map_view
    area = pygame.Rect(0, 66, app.W, app.H - 66 - 46)
    s.set_clip(area)
    s.fill((24, 30, 38), area)
    cx, cy = latlon_to_world(mv.lat, mv.lon, mv.zoom)
    left, top = cx - area.width / 2.0, cy - area.height / 2.0
    tx0, ty0 = int(left // TILE), int(top // TILE)
    tx1 = int((left + area.width) // TILE)
    ty1 = int((top + area.height) // TILE)
    for tx in range(tx0, tx1 + 1):
        for ty in range(ty0, ty1 + 1):
            surf = mv.tiles.get(mv.zoom, tx, ty)
            if surf is not None:
                s.blit(surf, (area.x + tx * TILE - left,
                              area.y + ty * TILE - top))
    # contact points (route mode draws the route instead);
    # live mode (ADS-B) draws moving points with trails
    pts = [] if mv.route else mv.points()
    live = mv.live_provider is not None
    if live:
        for c in pts:
            trail = c.get("trail") or []
            if len(trail) > 1:
                tpts = []
                for tlat, tlon in trail:
                    tx, ty = mv.project(tlat, tlon, area.width,
                                        area.height)
                    tpts.append((int(area.x + tx), int(area.y + ty)))
                pygame.draw.lines(s, (90, 160, 220), False, tpts, 2)
    radius = 7 if mv.zoom >= 14 else 6 if mv.zoom >= 11 else 4
    visible = 0
    labeled = []
    for c in pts:
        x, y = mv.project(c["lat"], c["lon"], area.width,
                          area.height)
        x, y = area.x + x, area.y + y
        if not (area.x - 8 <= x <= area.right + 8
                and area.y - 8 <= y <= area.bottom + 8):
            continue
        visible += 1
        col = PEAK if live else TYPE_COLORS.get(c["type"], TEXT)
        pygame.draw.circle(s, col, (int(x), int(y)),
                           radius + 2 if live else radius)
        pygame.draw.circle(s, (10, 12, 16), (int(x), int(y)),
                           radius + 2 if live else radius, 1)
        if live and c.get("heading") is not None:
            ang = math.radians(c["heading"] - 90)
            hx = int(x + 22 * math.cos(ang))
            hy = int(y + 22 * math.sin(ang))
            pygame.draw.line(s, PEAK, (int(x), int(y)), (hx, hy), 3)
        if mv.zoom >= 14 or live:
            labeled.append((c, int(x), int(y)))
    # node names at street zoom, collision-limited
    shown = []
    for c, x, y in labeled:
        if len(shown) >= 24:
            break
        if any(abs(x - sx) < 150 and abs(y - sy) < 30
               for sx, sy in shown):
            continue
        shown.append((x, y))
        _map_label(s, f, c["name"], x, y, area,
                   TYPE_COLORS.get(c["type"], TEXT))
    # home / origin marker (route mode labels it as a point)
    home = None if (mv.route or live) else mv.home()
    if home is not None:
        hx, hy = mv.project(home[0], home[1], area.width,
                            area.height)
        hx, hy = int(area.x + hx), int(area.y + hy)
        if area.collidepoint(hx, hy):
            pygame.draw.circle(s, HOME_COLOR, (hx, hy), 10, 3)
            pygame.draw.line(s, HOME_COLOR, (hx - 14, hy),
                             (hx + 14, hy), 2)
            pygame.draw.line(s, HOME_COLOR, (hx, hy - 14),
                             (hx, hy + 14), 2)
            label = f.value_sm.render("HOME %s" % home[2], True,
                                      HOME_COLOR)
            s.blit(label, (hx + 16, hy + 14))
    # selected (nearest to center) point ring + label
    sel = mv.selected
    if not mv.route and sel is not None and sel["lat"] is not None:
        x, y = mv.project(sel["lat"], sel["lon"], area.width,
                          area.height)
        x, y = int(area.x + x), int(area.y + y)
        if area.collidepoint(x, y):
            pygame.draw.circle(s, ORANGE, (x, y), radius + 6, 3)
            label = f.value_sm.render(sel["name"], True, ORANGE)
            lx = max(area.x + 6,
                     min(x + 14, area.right - label.get_width() - 6))
            ly = max(area.y + 6, y - 26)
            bg = pygame.Rect(lx - 5, ly - 3,
                             label.get_width() + 10,
                             label.get_height() + 6)
            shade = pygame.Surface(bg.size, pygame.SRCALPHA)
            shade.fill((10, 16, 28, 220))
            s.blit(shade, bg.topleft)
            s.blit(label, (lx, ly))
    # center crosshair
    mx, my = area.centerx, area.centery
    pygame.draw.line(s, ORANGE, (mx - 12, my), (mx + 12, my), 2)
    pygame.draw.line(s, ORANGE, (mx, my - 12), (mx, my + 12), 2)
    # status overlay: zoom / filter / counts / center
    if mv.route:
        stat = ("zoom %d   %s   route %s, %d points"
                % (mv.zoom, mv.route["title"],
                   fmt_km(mv.route["total_km"]),
                   len(mv.route["points"])))
        if mv.route.get("trail"):
            stat += "   trail %d" % len(mv.route["trail"])
    elif live:
        stat = ("zoom %d   %d aircraft with position   "
                "center %.4f, %.4f"
                % (mv.zoom, len(pts), mv.lat, mv.lon))
    else:
        filter_label = MAP_FILTERS[mv.filter_idx][1]
        stat = ("zoom %d   %s: %d visible / %d   center %.4f, %.4f"
                % (mv.zoom, filter_label, visible, len(pts),
                   mv.lat, mv.lon))
    t = f.value_sm.render(stat, True, TEXT)
    box = pygame.Rect(area.x + 12, area.y + 10,
                      t.get_width() + 24, 36)
    shade = pygame.Surface(box.size, pygame.SRCALPHA)
    shade.fill((10, 16, 28, 225))
    s.blit(shade, box.topleft)
    pygame.draw.rect(s, BORDER, box, 1, border_radius=5)
    s.blit(t, (box.x + 12, box.y + 7))
    if not mv.tiles.has_tiles():
        msg = ("No offline tiles in maps/ — run "
               "tools/download_map_tiles.py")
        t = fit_text([f.md, f.sm], msg, area.width - 80, ORANGE)[0]
        s.blit(t, (area.x + 40, area.y + 64))
    # scale bar (nice round length near 120 px)
    mpp = meters_per_pixel(mv.lat, mv.zoom)
    nice = [10, 20, 50, 100, 200, 500, 1000, 2000, 5000, 10000,
            20000, 50000, 100000]
    meters = min(nice, key=lambda m: abs(m / mpp - 120))
    bar_w = int(meters / mpp)
    bx, by = area.x + 16, area.bottom - 34
    pygame.draw.rect(s, TEXT, (bx, by, bar_w, 5))
    pygame.draw.rect(s, (10, 12, 16), (bx, by, bar_w, 5), 1)
    scale_txt = "%d m" % meters if meters < 1000 \
        else "%g km" % (meters / 1000.0)
    st = f.value_sm.render(scale_txt, True, (30, 34, 42))
    pygame.draw.rect(s, (235, 240, 248, 200),
                     (bx - 4, by - 27, st.get_width() + 8, 24))
    s.blit(st, (bx, by - 24))
    # attribution (required by the OSM tile policy / ODbL)
    attr = f.mono_sm.render("OpenFreeMap © OpenMapTiles · © OpenStreetMap", True,
                            (30, 34, 42))
    bg = pygame.Rect(area.right - attr.get_width() - 18,
                     area.bottom - 30, attr.get_width() + 12, 24)
    pygame.draw.rect(s, (235, 240, 248, 200), bg)
    s.blit(attr, (bg.x + 6, bg.y + 3))
    if mv.route:
        _draw_route(app, area)   # route labels on top of overlays
    s.set_clip(None)
    # nearest-point detail overlay (normal mode only)
    if mv.detail_open and sel is not None and not mv.route:
        box = pygame.Rect(36, app.H - 46 - 118, app.W - 72, 106)
        pygame.draw.rect(s, SPEC_BG, box, border_radius=5)
        pygame.draw.rect(s, ORANGE, box, 2, border_radius=5)
        s.blit(fit_text([f.lg, f.md], sel["name"],
                        box.width - 40, TEXT)[0],
               (box.x + 20, box.y + 8))
        if sel.get("kind") == "aircraft":
            bits = [sel.get("detail", "")]
        else:
            bits = [app.contacts.describe(sel),
                    "key %s" % sel["key"][:16],
                    _fmt_advert(sel["last_advert"])]
        if sel["lat"] is not None:
            bits.append("%.5f, %.5f" % (sel["lat"], sel["lon"]))
        s.blit(fit_text(f.footer, "   ".join(bits),
                        box.width - 40, MUTED)[0],
               (box.x + 20, box.y + 56))
        draw_footer(app, "[A/B] close details  [D-pad] pan  "
                         "[SEL+START] exit")
    elif live:
        draw_footer(app, "[D-pad] pan  [L1/R1/X] zoom  "
                         "[A] nearest plane  [B] back to ADS-B")
    elif mv.route:
        draw_footer(app, "[D-pad] pan  [L1/R1/X] zoom  "
                         "[B] back to frame")
    else:
        draw_footer(app, "[D-pad] pan  [L1/R1/X] zoom  [Y] filter  "
                         "[A] nearest  [B] back")
    flip()


def _fmt_advert(ts):
    if not ts:
        return "advert: never"
    try:
        return "advert " + datetime.fromtimestamp(ts).strftime(
            "%Y-%m-%d %H:%M")
    except (OverflowError, OSError, ValueError):
        return "advert: ?"


def draw_contacts(app):
    """MeshCore contacts: filter by type, scroll, selected node
    details (type, key, position/distance, last advert)."""
    draw_header(app, "MeshCore contacts")
    s, f = app.screen, app.fonts
    book = app.contacts
    counts = book.counts()
    sort_name = "recent first" if app.contacts_recent else "name A-Z"
    stat = "Contacts: %d    companion %d · repeater %d · room %d" \
           " · sensor %d    sort: %s" % (
               len(book), counts.get(1, 0), counts.get(2, 0),
               counts.get(3, 0), counts.get(4, 0), sort_name)
    s.blit(fit_text([f.md, f.sm], stat, app.W - 72, ACCENT)[0],
           (36, 80))
    # filter tabs
    x = 36
    for idx, (ctype, label) in enumerate(CONTACT_FILTERS):
        n = len(book) if ctype is None else counts.get(ctype, 0)
        text = "%s %d" % (label, n)
        t = f.value_sm.render(text, True,
                              TEXT if idx == app.contacts_filter
                              else MUTED)
        w = t.get_width() + 24
        rect = pygame.Rect(x, 116, w, 34)
        pygame.draw.rect(s, PANEL_SEL if idx == app.contacts_filter
                         else PANEL, rect, border_radius=5)
        pygame.draw.rect(s, BORDER, rect, 1, border_radius=5)
        s.blit(t, (x + 12, 122))
        x += w + 10
    items = app.contacts_visible()
    if not items:
        msg = ("No contacts loaded — put meshcore-contacts.json "
               "in the app folder" if not len(book)
               else "No contacts of this type")
        s.blit(fit_text([f.lg, f.md], msg, app.W - 96, MUTED)[0],
               (48, 200))
        if book.error:
            s.blit(f.sm.render(book.error, True, ORANGE), (48, 248))
        draw_footer(app, "[D-pad] filter  [B] back  [SEL+START] exit")
        flip()
        return
    sel = max(0, min(len(items) - 1, app.contacts_sel))
    rows = 9
    start = max(0, min(sel - rows // 2, len(items) - rows))
    start = max(0, start)
    y = 162
    for i in range(start, min(len(items), start + rows)):
        c = items[i]
        rect = pygame.Rect(36, y, app.W - 72, 40)
        pygame.draw.rect(s, PANEL_SEL if i == sel else PANEL, rect,
                         border_radius=5)
        pygame.draw.rect(s, BORDER, rect, 1, border_radius=5)
        dist = book.distance_km(c)
        right = CONTACT_TYPES.get(c["type"], "type %d" % c["type"])
        right += "  %s" % c["key"][:8]
        if dist is not None:
            right += "  %.1f km" % dist if dist >= 1 else \
                "  %d m" % round(dist * 1000)
        right += "  " + (_fmt_advert(c["last_advert"])[7:]
                         if c["last_advert"] else "never")
        rt = f.mono_sm.render(right, True,
                              TEXT if i == sel else MUTED)
        s.blit(rt, (rect.right - rt.get_width() - 14, y + 10))
        name_w = rect.width - rt.get_width() - 44
        s.blit(fit_text([f.md, f.sm], c["name"], name_w,
                        TEXT)[0], (56, y + 7))
        y += 46
    # selected node details
    c = items[sel]
    box = pygame.Rect(36, app.H - 46 - 104, app.W - 72, 92)
    pygame.draw.rect(s, SPEC_BG, box, border_radius=5)
    pygame.draw.rect(s, ACCENT, box, 1, border_radius=5)
    s.blit(fit_text([f.lg, f.md], c["name"], box.width - 40,
                    TEXT)[0], (box.x + 20, box.y + 8))
    bits = [book.describe(c), "key %s" % c["key"][:16],
            _fmt_advert(c["last_advert"])]
    if c["lat"] is not None:
        bits.append("%.5f, %.5f" % (c["lat"], c["lon"]))
    if book.origin and book.distance_km(c) is not None:
        bits.append("from %s" % book.origin["name"])
    s.blit(fit_text(f.footer, "   ".join(bits), box.width - 40,
                    MUTED)[0], (box.x + 20, box.y + 54))
    draw_footer(app, "[D-pad] select/filter  [A] map  [X] sort  "
                     "[L1/R1] page  [B] back  [SEL+START] exit")
    flip()


def draw_zoom_overlay(app):
    """Zoom adjustment panel (hold B): window width, level bar,
    physical sample rate and FFT bin width."""
    s, f = app.screen, app.fonts
    spans = app.zoom_spans()
    idx = max(0, min(len(spans) - 1, app.zoom_idx))
    span = spans[idx]
    rate = app.stream_sample_rate()
    box = pygame.Rect(app.W // 2 - 330, 210, 660, 300)
    shade = pygame.Surface(box.size, pygame.SRCALPHA)
    shade.fill((10, 16, 28, 238))
    s.blit(shade, box.topleft)
    pygame.draw.rect(s, ACCENT, box, 3, border_radius=8)
    s.blit(f.lg.render("ZOOM — spectrum window", True, TEXT),
           (box.x + 32, box.y + 22))
    big = _font("dejavusans", 56, bold=True)
    t = big.render(fmt_span(span), True, ACCENT)
    s.blit(t, (box.x + 32, box.y + 66))
    mode = MODES[app.mode_idx]
    if rate > span:
        note = "audio rate %s" % fmt_span(rate) \
            if mode == "WFM" else "crop of %s" % fmt_span(rate)
    else:
        note = "sample rate %s" % fmt_span(rate)
    s.blit(f.md.render(note, True, MUTED), (box.x + 360, box.y + 86))
    s.blit(f.md.render("FFT bin %.0f Hz" % (rate / float(FFT_N)),
                       True, MUTED), (box.x + 360, box.y + 122))
    bar = pygame.Rect(box.x + 32, box.y + 176, box.width - 64, 26)
    pygame.draw.rect(s, DIGIT_BG, bar, border_radius=5)
    pygame.draw.rect(s, BORDER, bar, 1, border_radius=5)
    n = len(spans)
    for i, sp in enumerate(spans):
        xx = bar.x + bar.width * i // (n - 1)
        pygame.draw.line(s, GRID, (xx, bar.y + 4), (xx, bar.bottom - 4), 1)
        lab = f.label.render(fmt_span(sp).replace(" kHz", "k")
                             .replace(" MHz", "M"), True,
                             TEXT if i == idx else MUTED)
        s.blit(lab, (max(bar.x, min(bar.right - lab.get_width(),
                                    xx - lab.get_width() // 2)),
                     bar.bottom + 8))
    mx = bar.x + bar.width * idx // (n - 1)
    pygame.draw.polygon(s, ACCENT,
                        [(mx, bar.y - 4), (mx - 10, bar.y - 20),
                         (mx + 10, bar.y - 20)])
    pygame.draw.line(s, ACCENT, (mx, bar.y), (mx, bar.bottom), 3)
    s.blit(f.md.render("Waterfall floor: %+.0f dB above noise"
                       % app.wf_floor_db, True, TEXT),
           (box.x + 32, box.bottom - 76))
    s.blit(f.sm.render("D-pad left/right — zoom out/in   "
                       "up/down — floor (noise)   B — done",
                       True, MUTED), (box.x + 32, box.bottom - 40))


def draw_wf_speed_overlay(app):
    """Waterfall-speed adjustment panel (hold X): row height in
    pixels per spectrum line. Taller rows stretch short packets
    vertically; fewer seconds of history fit on screen."""
    s, f = app.screen, app.fonts
    idx = max(0, min(len(WF_ROW_HEIGHTS) - 1, app.wf_speed_idx))
    row_height = WF_ROW_HEIGHTS[idx]
    box = pygame.Rect(app.W // 2 - 330, 210, 660, 300)
    shade = pygame.Surface(box.size, pygame.SRCALPHA)
    shade.fill((10, 16, 28, 238))
    s.blit(shade, box.topleft)
    pygame.draw.rect(s, ACCENT, box, 3, border_radius=8)
    s.blit(f.lg.render("WATERFALL SPEED — row height", True, TEXT),
           (box.x + 32, box.y + 22))
    big = _font("dejavusans", 56, bold=True)
    t = big.render("%d px / line" % row_height, True, ACCENT)
    s.blit(t, (box.x + 32, box.y + 66))
    # Waterfall area is about 372 px tall at roughly 8 lines/s.
    seconds = 372.0 / (8.0 * row_height)
    s.blit(f.md.render("about %.0f s on screen" % seconds,
                       True, MUTED), (box.x + 390, box.y + 86))
    s.blit(f.md.render("packets stretched",
                       True, MUTED), (box.x + 390, box.y + 122))
    bar = pygame.Rect(box.x + 32, box.y + 176, box.width - 64, 26)
    pygame.draw.rect(s, DIGIT_BG, bar, border_radius=5)
    pygame.draw.rect(s, BORDER, bar, 1, border_radius=5)
    n = len(WF_ROW_HEIGHTS)
    for i, height in enumerate(WF_ROW_HEIGHTS):
        xx = bar.x + bar.width * i // (n - 1)
        pygame.draw.line(s, GRID, (xx, bar.y + 4), (xx, bar.bottom - 4), 1)
        lab = f.label.render("%d px" % height, True,
                             TEXT if i == idx else MUTED)
        s.blit(lab, (max(bar.x, min(bar.right - lab.get_width(),
                                    xx - lab.get_width() // 2)),
                     bar.bottom + 8))
    mx = bar.x + bar.width * idx // (n - 1)
    pygame.draw.polygon(s, ACCENT,
                        [(mx, bar.y - 4), (mx - 10, bar.y - 20),
                         (mx + 10, bar.y - 20)])
    pygame.draw.line(s, ACCENT, (mx, bar.y), (mx, bar.bottom), 3)
    s.blit(f.sm.render("D-pad up/down — row height    "
                       "B or X — done", True, MUTED),
           (box.x + 32, box.bottom - 40))


def draw_squelch_overlay(app):
    """Big squelch adjustment panel (hold Y): threshold, level bar,
    gate state and live channel level."""
    s, f = app.screen, app.fonts
    mode = app.squelch_edit_mode or MODES[app.mode_idx]
    idx = app.squelch_idx[mode]
    level = SQUELCH_LEVELS[idx]
    wf = app.waterfall
    box = pygame.Rect(app.W // 2 - 330, 210, 660, 300)
    shade = pygame.Surface(box.size, pygame.SRCALPHA)
    shade.fill((10, 16, 28, 238))
    s.blit(shade, box.topleft)
    pygame.draw.rect(s, ORANGE, box, 3, border_radius=8)
    s.blit(f.lg.render("SQUELCH — %s" % mode, True, TEXT),
           (box.x + 32, box.y + 22))
    big = _font("dejavusans", 64, bold=True)
    txt = "OFF" if level is None else "%d dB" % level
    t = big.render(txt, True, ACCENT if level is not None else MUTED)
    s.blit(t, (box.x + 32, box.y + 66))
    if level is None:
        gate, gate_col = "Gate always open", MUTED
    elif wf.squelch_open:
        gate, gate_col = "Gate OPEN — audio passes", GREEN
    else:
        gate, gate_col = "Gate closed — silence", ORANGE
    s.blit(f.md.render(gate, True, gate_col), (box.x + 320, box.y + 86))
    if wf.channel_db is not None:
        s.blit(f.md.render("channel %.0f dBFS" % wf.channel_db,
                           True, MUTED), (box.x + 320, box.y + 122))
    # level bar: OFF + -60..-10 dB, marker on the current threshold
    bar = pygame.Rect(box.x + 32, box.y + 176, box.width - 64, 26)
    pygame.draw.rect(s, DIGIT_BG, bar, border_radius=5)
    pygame.draw.rect(s, BORDER, bar, 1, border_radius=5)
    n = len(SQUELCH_LEVELS)
    for i in range(n):
        xx = bar.x + bar.width * i // (n - 1)
        pygame.draw.line(s, GRID, (xx, bar.y + 4), (xx, bar.bottom - 4), 1)
        lab = f.label.render(fmt_squelch(i).replace(" dB", ""), True,
                             TEXT if i == idx else MUTED)
        s.blit(lab, (max(bar.x, min(bar.right - lab.get_width(),
                                    xx - lab.get_width() // 2)),
                     bar.bottom + 8))
    mx = bar.x + bar.width * idx // (n - 1)
    pygame.draw.polygon(s, ORANGE,
                        [(mx, bar.y - 4), (mx - 10, bar.y - 20),
                         (mx + 10, bar.y - 20)])
    pygame.draw.line(s, ORANGE, (mx, bar.y), (mx, bar.bottom), 3)
    s.blit(f.sm.render("D-pad up/down or L2/R2 — threshold    "
                       "B or Y — done", True, MUTED),
           (box.x + 32, box.bottom - 40))


HELP_ROWS = [
    ("D-pad left/right", "select the highlighted frequency digit"),
    ("D-pad up/down", "change the digit value (menu: navigate)"),
    ("X (short)", "cycle tuning step (Favorites: delete favorite)"),
    ("X (hold)", "waterfall speed — up/down row height, B/X done"),
    ("L1 / R1", "gain - / +"),
    ("L2 / R2", "channel bandwidth - / + (squelch edit: threshold)"),
    ("Y (short)", "mode: spectrum / WFM / NFM / AM"),
    ("Y (hold)", "squelch adjustment — up/down or L2/R2, B/Y done"),
    ("B (short)", "marker on the waterfall / back (never exits)"),
    ("B (hold)", "spectrum zoom — left/right out/in, up/down floor, B done"),
    ("A", "tile menu: Favorites/Bands/MeshCore/Decoders/Tools/Settings"),
    ("Menu D-pad", "tiles: move; group list: up/down; A open, B back"),
    ("A (MeshCore)", "frame details (D-pad selects); hold A = contacts"),
    ("Y (MeshCore)", "route map: sender > relays > dest, distances"),
    ("Decoders tile", "433/TPMS/ADS-B/LoRaWAN/APRS/POCSAG/AIS/ACARS/sonde/NOAA/DMR"),
    ("Y (ADS-B)", "airplanes with trails on the offline map"),
    ("MeshCore tile", "decoder, contacts, offline map z8-17, channels, frame log"),
    ("Tools tile", "activity scanner, identifier, IQ record, FM RDS scan/log, scans"),
    ("Start screen", "tile menu, silent; B opens the waterfall"),
    ("START", "add current frequency to favorites"),
    ("MENU", "record audio to WAV (press again to stop)"),
    ("SELECT", "pause waterfall and audio (again resumes)"),
    ("SELECT + START", "exit the app"),
    ("Keyboard", "arrows, Enter/Z=A, Esc/X/B=B (hold B=zoom), W=Y"),
]


def draw_help(app):
    """Help / button map screen, B back to the menu."""
    draw_header(app, "Help / button map")
    s, f = app.screen, app.fonts
    box = pygame.Rect(48, 84, app.W - 96, app.H - 84 - 62)
    pygame.draw.rect(s, SPEC_BG, box, border_radius=5)
    pygame.draw.rect(s, BORDER, box, 1, border_radius=5)
    y = box.y + 14
    for key, desc in HELP_ROWS:
        k = f.value_sm.render(key, True, ACCENT)
        s.blit(k, (box.x + 28, y))
        d, _font = fit_text([f.sm, f.mono_sm], desc, box.width - 300,
                            TEXT)
        s.blit(d, (box.x + 272, y + 1))
        y += 27
    draw_footer(app, "[B] back to menu  [SEL+START] exit")
    flip()


def draw_identify(app):
    """Signal identifier: capture progress, then the verdict."""
    ident = app.identifier
    draw_header(app, "Signal identifier — %s" % fmt_freq(ident.freq_hz))
    s, f = app.screen, app.fonts
    box = pygame.Rect(48, 84, app.W - 96, app.H - 84 - 62)
    pygame.draw.rect(s, SPEC_BG, box, border_radius=5)
    pygame.draw.rect(s, BORDER, box, 1, border_radius=5)
    if ident.phase in ("capturing", "analyzing"):
        msg = ("Capturing 5 s of IQ at %s…"
               % fmt_freq(ident.freq_hz)) if ident.phase == "capturing" \
            else "Analyzing: bandwidth, modulation, chirps, signatures…"
        t, _font = fit_text([f.lg, f.md], msg, box.width - 56, TEXT)
        s.blit(t, (box.x + 28, box.y + 60))
        frac = min(ident.elapsed / 5.0, 1.0) \
            if ident.phase == "capturing" else 1.0
        bar = pygame.Rect(box.x + 28, box.y + 140, box.width - 56, 30)
        pygame.draw.rect(s, DIGIT_BG, bar, border_radius=5)
        pygame.draw.rect(s, BORDER, bar, 1, border_radius=5)
        fill = pygame.Rect(bar.x + 3, bar.y + 3,
                           int((bar.width - 6) * frac), bar.height - 6)
        pygame.draw.rect(s, PANEL_SEL, fill, border_radius=4)
        hint = f.md.render("Listening to what is on this frequency — "
                           "keep it transmitting", True, MUTED)
        s.blit(hint, (box.x + 28, box.y + 200))
        draw_footer(app, "[B] cancel  [SEL+START] exit")
        flip()
        return
    if ident.phase == "error" or not ident.result:
        t = f.lg.render("Identifier failed", True, RED)
        s.blit(t, (box.x + 28, box.y + 40))
        y = box.y + 110
        for line in _wrap(ident.error or "no result",
                          box.width - 56, f.md)[:4]:
            s.blit(f.md.render(line, True, TEXT), (box.x + 28, y))
            y += 34
        draw_footer(app, "[B] back to Tools  [SEL+START] exit")
        flip()
        return
    result = ident.result
    verdict, _font = fit_text([f.title, f.lg], result["verdict"],
                              box.width - 56, PEAK)
    s.blit(verdict, (box.x + 28, box.y + 24))
    conf = result["confidence"]
    conf_text = f.value.render("confidence %d%%" % conf, True,
                               GREEN if conf >= 70 else
                               ORANGE if conf >= 50 else MUTED)
    s.blit(conf_text, (box.x + 28, box.y + 84))
    bar = pygame.Rect(box.x + 300, box.y + 88, 320, 20)
    pygame.draw.rect(s, DIGIT_BG, bar, border_radius=4)
    pygame.draw.rect(s, BORDER, bar, 1, border_radius=4)
    fill = pygame.Rect(bar.x + 2, bar.y + 2,
                       int((bar.width - 4) * conf / 100.0),
                       bar.height - 4)
    pygame.draw.rect(s, GREEN if conf >= 70 else ORANGE, fill,
                     border_radius=3)
    y = box.y + 140
    for line in result["lines"]:
        for wrapped in _wrap(line, box.width - 56, f.md)[:2]:
            text, _font = fit_text([f.md, f.sm], wrapped,
                                   box.width - 56, TEXT)
            s.blit(text, (box.x + 28, y))
            y += 36
        if y > box.bottom - 120:
            break
    suggestion = result.get("suggestion")
    if suggestion:
        sug, _font = fit_text(
            [f.lg, f.md], "[A] " + suggestion["title"],
            box.width - 56, ACCENT)
        s.blit(sug, (box.x + 28, box.bottom - 64))
        draw_footer(app, "[A] open suggested decoder  [B] back to Tools  "
                         "[SEL+START] exit")
    else:
        draw_footer(app, "[B] back to Tools  [SEL+START] exit")
    flip()


def draw_actscan(app):
    """Activity scanner screen: channel list with hits/last heard,
    current channel highlighted, hold/search status on top.
    The stream keeps running behind this screen."""
    scan = app.scanner
    draw_header(app, "Activity scanner — %s" % (scan.set_name or ""))
    s, f = app.screen, app.fonts
    now = time.time()
    cur = scan.current() or {}
    state_txt = "HOLDING - signal" if scan.holding else "searching"
    snr_txt = ("SNR %.0f dB" % scan.last_snr
               if scan.last_snr is not None else "SNR -")
    stat = "%s   %s   %s   %s" % (
        cur.get("title", "").lstrip("★ ").strip(), state_txt,
        snr_txt,
        "resumes after silence" if scan.holding
        else "next in %.0f s" % max(1.0, scan.remaining(now)))
    s.blit(fit_text([f.md, f.sm], stat, app.W - 72,
                    GREEN if scan.holding else ACCENT)[0], (36, 80))
    s.blit(fit_text([f.sm, f.mono_sm],
                    "Stops where someone talks, resumes after "
                    "2.5 s silence (45 s cap).", app.W - 72,
                    MUTED)[0], (36, 112))
    rows = scan.rows(now)
    per_page = 7
    start = max(0, min(scan.index - per_page // 2,
                       max(0, len(rows) - per_page)))
    y = 148
    for row in rows[start:start + per_page]:
        rect = pygame.Rect(36, y, app.W - 72, 62)
        sel = row["current"]
        pygame.draw.rect(s, PANEL_SEL if sel else PANEL, rect,
                         border_radius=5)
        pygame.draw.rect(s, ACCENT if sel else BORDER, rect,
                         3 if sel else 1, border_radius=5)
        if sel:
            pygame.draw.rect(s, GREEN if scan.holding else ORANGE,
                             (36, y, 6, 62))
        freq_txt = fmt_freq(row["freq"]) if row["freq"] else ""
        if freq_txt.split()[0] in row["title"]:
            freq_txt = ""
        title = "%s   %s %s" % (
            ">" if sel else " ", row["title"], freq_txt)
        s.blit(fit_text([f.md, f.sm], title, app.W - 72 - 48,
                        TEXT if sel else (201, 209, 217))[0],
               (60, y + 5))
        heard = ("heard %d s ago" % row["heard_ago"]
                 if row["heard_ago"] is not None else "not heard yet")
        detail = "%s   stops: %d   %s" % (
            row["mode"] or "off", row["hits"], heard)
        s.blit(fit_text(f.footer, detail, app.W - 72 - 48,
                        MUTED)[0], (60, y + 35))
        y += 70
    draw_toast(app)
    draw_footer(app, "[D-pad] prev/next  [A] listen here  "
                     "[B] stop, menu  [SEL+START] exit")
    flip()


def draw_iqrecord(app):
    """IQ recording screen: file, elapsed/size vs limits, free
    space.  B stops and saves."""
    rec = app.iqrec
    draw_header(app, "Record IQ — raw samples (.cu8)")
    s, f = app.screen, app.fonts
    box = pygame.Rect(48, 84, app.W - 96, app.H - 84 - 62)
    pygame.draw.rect(s, SPEC_BG, box, border_radius=5)
    pygame.draw.rect(s, BORDER, box, 1, border_radius=5)
    pygame.draw.circle(s, RED, (box.x + 44, box.y + 48), 14)
    s.blit(f.lg.render("REC IQ", True, RED), (box.x + 72, box.y + 30))
    y = box.y + 96
    for line in rec.status_lines():
        for wrapped in _wrap(line, box.width - 56, f.md)[:2]:
            s.blit(fit_text([f.md, f.sm], wrapped,
                            box.width - 56, TEXT)[0],
                   (box.x + 28, y))
            y += 36
        y += 8
    frac = min(1.0, rec.elapsed / 180.0)
    bar = pygame.Rect(box.x + 28, box.bottom - 90,
                      box.width - 56, 28)
    pygame.draw.rect(s, DIGIT_BG, bar, border_radius=5)
    pygame.draw.rect(s, BORDER, bar, 1, border_radius=5)
    fill = pygame.Rect(bar.x + 3, bar.y + 3,
                       int((bar.width - 6) * frac), bar.height - 6)
    pygame.draw.rect(s, RED, fill, border_radius=4)
    draw_toast(app)
    draw_footer(app, "[B] stop and save  [SEL+START] exit")
    flip()


def draw_rds_scan(app):
    """FM RDS scan: sweep progress, then visiting carriers and
    collecting station names."""
    scan = app.rds_scan
    draw_header(app, "FM RDS station scan")
    s, f = app.screen, app.fonts
    box = pygame.Rect(48, 84, app.W - 96, app.H - 84 - 62)
    pygame.draw.rect(s, SPEC_BG, box, border_radius=5)
    pygame.draw.rect(s, BORDER, box, 1, border_radius=5)
    if scan["phase"] == "sweep":
        elapsed = time.time() - scan["visit_at"]
        msg = "Sweeping FM 88-108 MHz… %d s / 30 s" % int(elapsed)
        frac = min(elapsed / 30.0, 0.99)
    elif scan["phase"] == "visit":
        msg = ("Visiting carriers: %d / %d   now %s"
               % (scan["idx"] + 1, len(scan["queue"]),
                  fmt_freq(app.freq)))
        frac = (scan["idx"] / float(len(scan["queue"]))
                if scan["queue"] else 1.0)
    elif scan["phase"] == "done":
        msg = scan["error"] or (
            "Done: %d new stations, %d in the RDS log"
            % (scan["found"], len(app.station_log)))
        frac = 1.0
    else:
        msg = "Idle"
        frac = 0.0
    s.blit(fit_text([f.lg, f.md], msg, box.width - 56, TEXT)[0],
           (box.x + 28, box.y + 40))
    bar = pygame.Rect(box.x + 28, box.y + 110, box.width - 56, 30)
    pygame.draw.rect(s, DIGIT_BG, bar, border_radius=5)
    pygame.draw.rect(s, BORDER, bar, 1, border_radius=5)
    fill = pygame.Rect(bar.x + 3, bar.y + 3,
                       int((bar.width - 6) * frac), bar.height - 6)
    pygame.draw.rect(s, PANEL_SEL, fill, border_radius=4)
    rds = app.waterfall.rds
    if scan["phase"] == "visit":
        live = "RDS here: %s" % (rds.ps or "searching…")
        if rds.pi:
            live += "  PI %s" % rds.pi
        s.blit(fit_text([f.md, f.sm], live, box.width - 56,
                        ACCENT)[0], (box.x + 28, box.y + 170))
    stations = app.station_log.list()
    y = box.y + 230
    for st in stations[-6:]:
        line = "%.1f MHz   %s   PI %s   %s" % (
            st["freq"] / 1e6, st["ps"], st["pi"] or "-",
            st["pty"])
        s.blit(fit_text(f.footer, line, box.width - 56,
                        MUTED)[0], (box.x + 28, y))
        y += 30
    draw_toast(app)
    if scan["phase"] == "done":
        draw_footer(app, "[A] station list  [B] menu  "
                         "[SEL+START] exit")
    else:
        draw_footer(app, "[B] cancel scan  [SEL+START] exit")
    flip()


def draw_rds_log(app):
    """Collected FM stations from RDS; A tunes to the selected."""
    draw_header(app, "FM stations — RDS log")
    s, f = app.screen, app.fonts
    stations = app.station_log.list()
    stat = "%d stations collected" % len(stations)
    s.blit(f.md.render(stat, True, ACCENT), (36, 80))
    if not stations:
        s.blit(fit_text([f.lg, f.md],
                        "No stations yet — run the FM RDS scan",
                        app.W - 96, MUTED)[0], (48, 190))
        s.blit(fit_text([f.sm, f.mono_sm],
                        "Tools -> FM RDS station scan finds every "
                        "carrier and learns its name.",
                        app.W - 96, MUTED)[0], (48, 242))
    per_page = 7
    sel = max(0, min(app.rds_log_sel, len(stations) - 1)) \
        if stations else 0
    start = max(0, min(sel - per_page // 2,
                       max(0, len(stations) - per_page)))
    y = 124
    for i in range(start, min(start + per_page, len(stations))):
        st = stations[i]
        rect = pygame.Rect(36, y, app.W - 72, 62)
        is_sel = i == sel
        pygame.draw.rect(s, PANEL_SEL if is_sel else PANEL, rect,
                         border_radius=5)
        pygame.draw.rect(s, ACCENT if is_sel else BORDER, rect,
                         3 if is_sel else 1, border_radius=5)
        title = "%.1f MHz   %s" % (st["freq"] / 1e6, st["ps"])
        s.blit(fit_text([f.md, f.sm], title, app.W - 72 - 48,
                        TEXT if is_sel else (201, 209, 217))[0],
               (60, y + 5))
        detail = "PI %s   %s   last %s   x%d" % (
            st["pi"] or "-", st["pty"] or "RDS", st["when"],
            st["count"])
        s.blit(fit_text(f.footer, detail, app.W - 72 - 48,
                        MUTED)[0], (60, y + 35))
        y += 70
    draw_toast(app)
    draw_footer(app, "[D-pad] select  [A] tune  [B] menu  "
                     "[SEL+START] exit")
    flip()
