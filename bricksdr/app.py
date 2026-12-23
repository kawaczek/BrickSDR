# -*- coding: utf-8 -*-
"""BrickSDR — app: main loop, screen states, input (buttons),
rtl_power/rtl_test jobs. Drawing: ui.py, SDR: sdr.py,
audio: demod.py, decoder: decoder433.py, presets: presets.py.

Controls (Trimui Brick / Knulli):
  Like SDR#: the underlined display digit = the step position.
  D-pad left/right  moves the underline to the digit on the left/right
                    (step x10 / /10, range 1 Hz-100 MHz)
  D-pad up/down     changes the underlined digit's value up/down
                    (tuning by one step with carry,
                    e.g. 99.6 + 100 kHz = 99.7)
  (holding the D-pad = smooth repeat; in the menu up/down
   navigates the list, in marker mode the D-pad moves the line —
   that takes priority)
  X cycles the step (underline follows)   L1/R1 gain -/+
  Hold X (>600 ms) waterfall speed: D-pad up/down changes the
    row height (1/2/4/8 px per line, taller rows stretch short
    packets vertically), B or X again exits; menu item too
  L2/R2 channel bandwidth -/+
  Y mode (off/WFM/NFM/AM) — the waterfall also works with sound
  Hold Y (>600 ms) squelch adjustment: D-pad up/down or L2/R2
    changes the threshold for the current mode, B or Y again
    exits (off for WFM by default, -40 dBFS for NFM/AM; the
    SQUELCH box turns green while the gate is open). The menu
    has a Squelch item too, plus Help / button map.
  A menu (cancels the marker)   B marker: enter / accept to center
  Hold B (>600 ms) spectrum zoom: D-pad left/right zoom out/in
    (window 1024/512/256/100/50 kHz; the sample rate follows down
    to 256 kS/s so FFT bins really narrow, WFM keeps the rate its
    channel needs and zoom crops the display), B done
  (B NEVER closes the app; in menus/screens B = back)
  START add the current frequency to Favorites
  MENU record audio to WAV (recordings/, REC + time on screen;
    menu item too) — records what plays, across retunes
  Last settings (freq/bandwidth/gain/step/squelch/zoom/
    waterfall floor and speed) are restored at startup from
    state.json, but the app always starts silent in the tile
    menu and the waterfall in SPECTRUM (mode off) — the saved
    sound mode only returns on the first Y press, nothing
    plays without the user's action;
    an S-meter (SNR in the channel) sits on the spectrum
  The app starts in the tile menu (Favorites, Bands, MeshCore,
    Decoders, Tools, Settings), silent, no stream running;
    D-pad moves over tiles, A opens a group, B returns to the
    tiles and then to the waterfall (which starts the stream).
    A on the waterfall reopens the tiles.  In the Favorites
    group X deletes the selected favorite
  Tools has the Favorites scanner, the Signal identifier
    (5 s IQ capture at the tuned frequency: bandwidth, duty,
    modulation, LoRa chirp, symbol rate, protocol verdict with
    confidence; A opens the suggested decoder) and the band
    scans (rtl_power spectrum charts)
  RDS: in WFM the station name (PS) and RadioText below the frequency
  Favorites scanner (menu): silence 1.5 s / signal 6 s per entry,
    D-pad left/right manually previous/next, B stop on current,
    A menu
  ADS-B decoder (menu): aircraft 1090 MHz, L1/R1 gain, B menu
  MeshCore decoder (menu): LoRa SF8 frames 869.618 MHz, L1/R1 gain,
    D-pad up/down select frame, A frame details (candidates, path,
    metrics, airtime, hex; D-pad scrolls, B back), Y route map
    (sender > relays > dest with distances, advert GPS + contact
    positions, advert trail from the log), hold A contacts
    (names from local meshcore-contacts.json), B menu.  Every
    decoded frame is appended to logs/meshcore-YYYY-MM-DD.jsonl
    (flush+fsync per frame); menu item MeshCore frame log shows
    the last logged frames
  MeshCore contacts (menu / hold A in decoder): D-pad up/down
    select, left/right filter companion/repeater/room/sensor,
    X sort name/recent, L1/R1 page, A map at the selected node,
    B back
  MeshCore map (menu / A in contacts): offline OSM tiles from
    maps/ + known nodes (repeaters by default), D-pad pan,
    L1/R1 or X zoom, Y type filter, A nearest point details,
    B back (home = FG-ZAW01-RPT origin marker)
  SELECT pause waterfall and sound (IQ stream stopped,
    SELECT again resumes)   SELECT+START exit the app
Keyboard: arrows, Enter/Z=A, Esc/X/B=B (hold B=zoom), Q=step (hold Q=waterfall
  speed), W=mode, A/S=gain,
  ,/. = channel bandwidth -/+, F=add to Favorites, Delete=delete favorite,
  R=record, [/]=squelch -/+.

Tuning: the on-screen frequency changes right away, and a worker
thread restarts rtl_sdr/rtl_fm after ~400 ms without presses (debounce).
The UI loop never waits on kill/wait of rtl_* processes — before, every
D-pad press blocked the UI for seconds and the app "froze".
"""
import atexit
import os
import signal
import subprocess
import threading
import time
from datetime import datetime

import pygame

from . import ui
from .config import (BANDWIDTHS, BANDWIDTH_DEFAULT_IDX, BIN_DIR, FREQ_MAX,
                     FREQ_MIN, GAINS, H, MODES, OUT_DIR, RECORDINGS_DIR,
                     SAMPLE_RATE, SAMPLE_RATE_SLOW, SELFTEST,
                     SQUELCH_DEFAULT_IDX, SQUELCH_LEVELS, STATE_PATH,
                     STEPS, W, WF_FLOOR_DEFAULT, WF_FLOOR_MAX, WF_FLOOR_MIN,
                     WF_ROW_HEIGHTS, WF_ROW_HEIGHT_DEFAULT_IDX,
                     ZOOM_MIN_RATE, dongle_status,
                     dongle_usb_speed, fmt_squelch, tool_env,
                     zoom_spans_for_speed)
from .adsb import AdsbDecoder
from .contacts import CONTACT_FILTERS, ContactBook
from .decoder433 import Decoder433
from .descriptions import ABOUT_BY_ID, apply_about
from .channels import ChannelBook
from .framelog import recent_log_lines
from .identify import SignalIdentifier
from .mapview import MapView
from .menu import GROUP_BY_ID, GROUP_INDEX, grouped_items, menu_tiles
from .meshcore import MeshcoreDecoder
from .lorawan import LorawanDecoder, MeshtasticDecoder
from .aprs import AprsDecoder
from .pocsag import PocsagDecoder
from .ais import AisDecoder
from .acars import AcarsDecoder
from .sonde import SondeDecoder
from .noaa import NoaaDecoder
from .dmr import DigitalDecoder
from .route import build_route
from .demod import AudioDemod, helper_available
from .favorites import Favorites, fmt_mhz, nearest_bandwidth_idx
from .presets import func_items, preset_items
from .recorder import Recorder
from .scanner import FavoriteScanner, voice_channels
from .tpms import TpmsDecoder
from .iqrecord import IqRecorder
from .rdslog import StationLog, fm_peaks
from .state import load_state, save_state
from .procs import kill_tree, spawn
from .sdr import WaterfallStream, parse_rtl_power_csv


class BrickSDR:
    def __init__(self):
        if SELFTEST:
            pygame.font.init()
            self.joysticks = []
            self.W, self.H = W, H
            self.screen = pygame.Surface((W, H))
        else:
            # no pygame.init(): the SDL mixer opened ALSA/PipeWire and
            # fought ffmpeg over the audio output (underrun, silence)
            pygame.font.init()
            pygame.joystick.init()
            self.joysticks = [pygame.joystick.Joystick(i)
                              for i in range(pygame.joystick.get_count())]
            for js in self.joysticks:
                js.init()
            try:
                pygame.display.init()
                info = pygame.display.Info()
                w = info.current_w if info.current_w > 0 else W
                h = info.current_h if info.current_h > 0 else H
            except pygame.error:
                w, h = W, H
            self.screen = pygame.display.set_mode((w, h))
            pygame.display.set_caption("BrickSDR")
            pygame.mouse.set_visible(False)
            self.W, self.H = w, h
        self.fonts = ui.Fonts()
        self.running = True
        self.state = "menu"          # starts in the tile menu, silent;
        # waterfall|menu|running|text|spectrum|decoder|adsb|meshcore|
        # meshcore_detail|contacts|map|help|identify
        self.dongle_ok, self.dongle_txt = dongle_status()

        # SDR
        self.freq = 98_000_000
        self.step_idx = STEPS.index(100_000)   # underlined digit 100 kHz
        self.gain_idx = 22           # 40.2 dB
        self.mode_idx = 0            # off = silent SPECTRUM waterfall
        self.paused = False          # SELECT: waterfall and sound stopped
        self.marker_mode = False     # B: line on the spectrum, D-pad moves it
        self.marker_offset = 0       # Hz relative to the center frequency
        self.suggested_mode_idx = 1  # WFM — first Y turns sound on
        self.bandwidth_idx = dict(BANDWIDTH_DEFAULT_IDX)
        self.squelch_idx = dict(SQUELCH_DEFAULT_IDX)
        self.recorder = Recorder(RECORDINGS_DIR)
        self._state_saved_at = 0.0
        self._smeter_snr = None
        self._smeter_seq = -1
        self._start_pending = False   # START held: favorite on release
                                      # (so SELECT+START exits cleanly)
        self.zoom_idx = 0             # spectrum zoom window (hold B)
        self.wf_floor_db = WF_FLOOR_DEFAULT  # waterfall floor above noise
        self.wf_speed_idx = WF_ROW_HEIGHT_DEFAULT_IDX  # row height (hold X)
        self.zoom_edit = False        # hold B: zoom adjustment overlay
        self.wf_speed_edit = False    # hold X: waterfall speed overlay
        self._b_press_at = None       # B held since (short/long press)
        self._b_long_fired = False    # long press already handled
        self._b_suppress_release = False
        self._x_press_at = None       # X held since (short/long press)
        self._x_long_fired = False    # long press already handled
        self._x_suppress_release = False
        self._usb_speed = dongle_usb_speed()
        self.squelch_edit = False     # hold Y: squelch adjustment overlay
        self.squelch_edit_mode = None  # mode whose threshold is edited
        self._y_press_at = None       # Y held since (short/long press)
        self._y_long_fired = False    # long press already handled
        self.unified = helper_available()  # waterfall+sound from a single IQ stream
        self.waterfall = WaterfallStream()
        self.audio = AudioDemod()    # fallback only, without the C helper
        self.decoder = Decoder433()
        self.adsb = AdsbDecoder()
        self.contacts = ContactBook()
        self.contacts_filter = 0     # index into CONTACT_FILTERS
        self.contacts_sel = 0
        self.contacts_recent = False  # sort: name A-Z / recent first
        self.contacts_return = "menu"
        self.channels = ChannelBook()
        self.meshcore = MeshcoreDecoder(self.contacts,
                                        self.channels)
        self.meshcore_sel_ref = None   # selected frame (dict) or None=newest
        # extra decoders (LoRaWAN..Meshtastic): one generic screen,
        # frames newest-last, daily JSONL log per decoder
        self.ext_decoders = {
            "lorawan": {
                "title": "LoRaWAN decoder",
                "subtitle": "LoRaWAN — IoT sensors 868 MHz",
                "about": ABOUT_BY_ID["lorawan"],
                "hint": "SF7-SF12 scan, payload encrypted - metadata",
                "wait": "Opportunistic scan: a frame every few "
                        "minutes with devices in earshot.",
                "decoder": LorawanDecoder()},
            "aprs": {
                "title": "APRS decoder",
                "subtitle": "APRS — ham positions 144.800 MHz",
                "about": ABOUT_BY_ID["aprs"],
                "hint": "AFSK1200 positions/messages, Y = map",
                "wait": "Ham APRS traffic comes in bursts; a VHF "
                        "antenna helps a lot.",
                "decoder": AprsDecoder()},
            "pocsag": {
                "title": "POCSAG decoder",
                "subtitle": "POCSAG — pagers 439.9875 MHz",
                "about": ABOUT_BY_ID["pocsag"],
                "hint": "paging 512/1200/2400, RIC + message text",
                "wait": "DAPNET pages are rare; coverage near "
                        "Gorzow is unverified.",
                "decoder": PocsagDecoder()},
            "pocsag_scan": {
                "title": "POCSAG scan",
                "subtitle": "POCSAG scan — pagers, hopping channels",
                "about": ABOUT_BY_ID["pocsag_scan"],
                "hint": "30 s dwell per channel, bursts can be missed",
                "wait": "Scanning paging channels; a fixed channel "
                        "is the reliable mode.",
                "decoder": PocsagDecoder(), "scan": True},
            "ais": {
                "title": "AIS decoder",
                "subtitle": "AIS — ships and barges 162 MHz",
                "about": ABOUT_BY_ID["ais"],
                "hint": "ships: name, MMSI, position, speed; Y = map",
                "wait": "Inland: Warta/Odra river traffic; coast "
                        "needs tropo luck.",
                "decoder": AisDecoder()},
            "acars": {
                "title": "ACARS decoder",
                "subtitle": "ACARS — airplane texts 131 MHz",
                "about": ABOUT_BY_ID["acars"],
                "hint": "aircraft messages: flight id, label, text",
                "wait": "Aircraft overhead on EU SITA channels; "
                        "131.725 is usually the busy one.",
                "decoder": AcarsDecoder()},
            "sonde": {
                "title": "Radiosonde decoder",
                "subtitle": "Radiosondes — weather balloons 400-406",
                "about": ABOUT_BY_ID["sonde"],
                "hint": "scan + RS41 GPS/altitude/temperature; Y = map",
                "wait": "Sondes fly mornings/evenings; scanning "
                        "400-406 MHz for a carrier.",
                "decoder": SondeDecoder()},
            "noaa": {
                "title": "NOAA / Meteor",
                "subtitle": "NOAA / Meteor — weather satellites 137",
                "about": ABOUT_BY_ID["noaa"],
                "hint": "Meteor LRPT detection, legacy NOAA APT lines",
                "wait": "Needs a pass overhead and a 137 MHz "
                        "antenna; scanning 137.1/137.62/137.9.",
                "decoder": NoaaDecoder()},
            "dmr": {
                "title": "DMR/D-STAR/YSF decoder",
                "subtitle": "DMR/D-STAR/YSF — digital voice, who calls",
                "about": ABOUT_BY_ID["dmr"],
                "hint": "DMR/D-STAR/YSF sync + metadata, no AMBE audio",
                "wait": "Tune to a DMR/D-STAR/YSF repeater or "
                        "hotspot frequency first.",
                "decoder": DigitalDecoder(), "tuned_freq": True},
            "tpms": {
                "title": "TPMS decoder",
                "subtitle": "TPMS — car tire sensors 433.92 MHz",
                "about": ABOUT_BY_ID["tpms"],
                "hint": "Schrader/Toyota/Ford/Renault...: id, "
                        "pressure, temperature",
                "wait": "Tire sensors chirp when wheels turn; "
                        "parked cars are mostly quiet. A street "
                        "or parking lot helps.",
                "decoder": TpmsDecoder()},
            "meshtastic": {
                "title": "Meshtastic decoder",
                "subtitle": "Meshtastic — LoRa mesh chat 869.525",
                "about": ABOUT_BY_ID["meshtastic"],
                "hint": "EU868 LongFast SF11/BW250, payload encrypted",
                "wait": "Meshtastic nodes in earshot only; shares "
                        "869.525 with LoRaWAN RX2.",
                "decoder": MeshtasticDecoder()},
        }
        self.ext_id = None
        self.ext_sel_ref = None
        self.meshcore_detail_frame = None
        self.meshcore_detail_scroll = 0
        self._a_press_at = None        # A held in decoder (short/long)
        self._a_long_fired = False
        self.map_view = MapView(self.contacts)
        self.scanner = FavoriteScanner()
        self.identifier = SignalIdentifier()
        self.iqrec = IqRecorder()
        self.station_log = StationLog()
        self._rds_note_at = 0.0
        self.rds_log_sel = 0
        self.decoder_sel_ref = None
        # FM RDS scan state machine (Tools): sweep -> visit peaks
        self.rds_scan = {"phase": "idle", "queue": [], "idx": 0,
                         "dwell_until": 0.0, "visit_at": 0.0,
                         "found": 0, "proc": None, "csv": None,
                         "error": ""}

        # Favorites (Frequency Manager) + toast message
        self.favorites = Favorites()
        self.fav_msg = ""
        self.fav_msg_until = 0.0

        # menu / jobs: root is a 3x2 tile grid, then one group list
        self.menu_group = None   # None = tiles, otherwise a group id
        self.menu_tile_sel = 0
        self.menu_sel = 0
        self.menu_sel_by_group = {}
        self.proc = None
        self.job = None
        self.job_out = []
        self.job_thread = None
        self.job_timeout = 0.0
        self.job_start = 0.0
        self.job_csv = None
        self.text_title = ""
        self.text_lines = []
        self.spec = None
        self.spec_title = ""
        self.spec_file = ""
        self.spec_marker = None

        # stream manager: debounce + restart in a worker thread
        self._stream_cond = threading.Condition()
        self._stream_pending = None     # (freq, gain, mode) to apply
        self._stream_deadline = 0.0
        self._stream_thread = None
        self._stream_busy = False
        self.tuning = False             # UI: "tuning..." until restart

        # input: held D-pad/key = repeat; exit combo
        self._hat = (0, 0)
        self._keys_held = set()
        self._buttons_held = set()
        self._repeat_dir = (0, 0)
        self._repeat_next = 0.0
        self._dongle_next_check = 0.0
        self._spec_cache = None
        self._spec_cache_key = None
        self._spec_lo = None        # smoothed spectrum dB scale
        self._spec_hi = None        # (unsmoothed = trace jumps)

        os.makedirs(OUT_DIR, exist_ok=True)
        self._restore_state()
        self.waterfall.floor_db = self.wf_floor_db
        self.waterfall.set_row_height(self.wf_row_height())

    def current_bandwidth(self, mode=None):
        mode = mode or MODES[self.mode_idx]
        if mode not in BANDWIDTHS:
            mode = "WFM"
        return BANDWIDTHS[mode][self.bandwidth_idx[mode]]

    # ---------- last-settings memory ----------
    def _restore_state(self):
        data = load_state(STATE_PATH)
        if not data:
            return
        try:
            self.freq = max(FREQ_MIN, min(FREQ_MAX, int(data["freq"])))
        except (KeyError, TypeError, ValueError):
            pass
        if data.get("mode") in MODES:
            # Silent start: never restore a sound mode into
            # mode_idx, or the radio plays by itself right after
            # startup (and after a deployment left the app
            # running). The saved mode becomes the suggestion
            # the first Y press turns on.
            saved_idx = MODES.index(data["mode"])
            self.mode_idx = 0
            self.suggested_mode_idx = saved_idx or 1
        for attr, limit in (("gain_idx", len(GAINS)),
                            ("step_idx", len(STEPS))):
            try:
                setattr(self, attr,
                        max(0, min(limit - 1, int(data[attr]))))
            except (KeyError, TypeError, ValueError):
                pass
        for mode, table, dest in (
                (m, BANDWIDTHS, self.bandwidth_idx) for m in BANDWIDTHS):
            try:
                dest[mode] = max(0, min(len(table[mode]) - 1,
                                        int(data["bandwidth_idx"][mode])))
            except (KeyError, TypeError, ValueError):
                pass
        try:
            self.zoom_idx = max(0, min(4, int(data["zoom_idx"])))
        except (KeyError, TypeError, ValueError):
            pass
        try:
            self.wf_floor_db = max(WF_FLOOR_MIN, min(
                WF_FLOOR_MAX, float(data["wf_floor_db"])))
        except (KeyError, TypeError, ValueError):
            pass
        try:
            self.wf_speed_idx = max(
                0, min(len(WF_ROW_HEIGHTS) - 1,
                       int(data["wf_speed_idx"])))
        except (KeyError, TypeError, ValueError):
            pass
        for mode in SQUELCH_DEFAULT_IDX:
            try:
                self.squelch_idx[mode] = max(
                    0, min(len(SQUELCH_LEVELS) - 1,
                           int(data["squelch_idx"][mode])))
            except (KeyError, TypeError, ValueError):
                pass

    def save_state_now(self, force=False):
        now = time.time()
        if not force and now - self._state_saved_at < 1.0:
            return
        self._state_saved_at = now
        # In SPECTRUM (mode off, e.g. the silent startup) keep
        # the last sound mode in the file, so the first-Y
        # suggestion survives a spectrum-only session instead of
        # being overwritten with "off" by the startup save.
        saved_mode = MODES[self.mode_idx] if self.mode_idx \
            else MODES[self.suggested_mode_idx]
        save_state(STATE_PATH, {
            "freq": self.freq,
            "mode": saved_mode,
            "gain_idx": self.gain_idx,
            "step_idx": self.step_idx,
            "bandwidth_idx": dict(self.bandwidth_idx),
            "squelch_idx": dict(self.squelch_idx),
            "zoom_idx": self.zoom_idx,
            "wf_floor_db": self.wf_floor_db,
            "wf_speed_idx": self.wf_speed_idx,
        })

    def current_squelch_db(self, mode=None):
        mode = mode or MODES[self.mode_idx]
        if mode not in SQUELCH_DEFAULT_IDX:
            return None
        return SQUELCH_LEVELS[self.squelch_idx[mode]]

    # ---------- spectrum zoom (hold B) ----------
    def zoom_spans(self):
        return zoom_spans_for_speed(self._usb_speed)

    def view_span_hz(self):
        """Visible spectrum window width for the current zoom."""
        spans = self.zoom_spans()
        return spans[max(0, min(len(spans) - 1, self.zoom_idx))]

    def stream_sample_rate(self):
        """Physical sample rate for the current zoom + mode.

        The rate follows the window down to ZOOM_MIN_RATE so FFT
        bins really narrow, but never below what demodulation
        needs: WFM keeps 512 kS/s above 200 kHz channel bandwidth
        and 256 kS/s otherwise (RDS included); NFM/AM/spectrum
        are fine at 256 kS/s. When the demodulator floor is above
        the window, zoom is a display crop and audio is untouched.
        Slow USB (12 Mb/s) caps the rate at 512 kS/s."""
        span = self.view_span_hz()
        if span > 512_000:
            desired = SAMPLE_RATE
        elif span > 256_000:
            desired = 512_000
        else:
            desired = ZOOM_MIN_RATE
        mode = MODES[self.mode_idx]
        floor = ZOOM_MIN_RATE
        if mode == "WFM":
            floor = 512_000 if self.current_bandwidth(mode) > 200_000 \
                else ZOOM_MIN_RATE
        cap = SAMPLE_RATE_SLOW if (self._usb_speed is not None
                                   and self._usb_speed < 480) \
            else SAMPLE_RATE
        return min(cap, max(desired, floor))

    def adjust_zoom(self, delta):
        """D-pad in zoom mode: right (+1) zooms in, left (-1) out.

        Only a physical sample-rate change restarts the stream
        (1024->512->256 kS/s). Steps that keep the rate — 256->100
        ->50 kHz crops, and every step while WFM holds its rate —
        are display-only: instant, audio untouched, history
        rescaled instead of blanked. Restarting rtl_sdr+helper on
        every D-pad press was what made zoom feel so slow."""
        spans = self.zoom_spans()
        new = max(0, min(len(spans) - 1, self.zoom_idx + delta))
        if new == self.zoom_idx:
            return False
        old_span = self.view_span_hz()
        old_rate = self.waterfall.sample_rate
        self.zoom_idx = new
        # marker stays inside the new visible window
        half = self.view_span_hz() // 2
        self.marker_offset = max(-half, min(half, self.marker_offset))
        self.waterfall.view_span = min(self.view_span_hz(),
                                       self.waterfall.sample_rate)
        self.save_state_now()
        if self.stream_sample_rate() != old_rate and not self.paused:
            self.waterfall.clear_history()
            self.retune(delay=0.35)   # debounce merges quick steps
        else:
            self.waterfall.rescale_history(
                self.view_span_hz() / float(old_span))
        return True

    def adjust_wf_floor(self, delta):
        """D-pad up/down in zoom mode: waterfall floor/contrast,
        dB above the noise median. Up = higher floor (less noise
        drawn), down = lower (more noise visible)."""
        self.wf_floor_db = max(WF_FLOOR_MIN, min(
            WF_FLOOR_MAX, self.wf_floor_db + delta))
        self.waterfall.floor_db = self.wf_floor_db
        self.save_state_now()
        return self.wf_floor_db

    def wf_row_height(self):
        """Current waterfall row height in pixels per spectrum line."""
        idx = max(0, min(len(WF_ROW_HEIGHTS) - 1, self.wf_speed_idx))
        return WF_ROW_HEIGHTS[idx]

    def adjust_wf_speed(self, delta):
        """D-pad up/down in waterfall-speed mode: up = taller rows
        (packets stretched vertically), down = shorter rows.
        Display-only — no stream restart, history rescaled."""
        new = max(0, min(len(WF_ROW_HEIGHTS) - 1,
                         self.wf_speed_idx + delta))
        if new != self.wf_speed_idx:
            self.wf_speed_idx = new
            self.waterfall.set_row_height(self.wf_row_height())
            self.save_state_now()
        return self.wf_row_height()

    def enter_wf_speed_edit(self):
        self.wf_speed_edit = True
        self.marker_mode = False
        self.marker_offset = 0
        self.exit_zoom_edit()
        self.exit_squelch_edit()

    def exit_wf_speed_edit(self):
        self.wf_speed_edit = False

    def enter_zoom_edit(self):
        self.zoom_edit = True
        self.marker_mode = False
        self.marker_offset = 0
        self.exit_squelch_edit()
        self.exit_wf_speed_edit()

    def exit_zoom_edit(self):
        self.zoom_edit = False

    def adjust_squelch(self, delta, mode=None):
        mode = mode or self.squelch_edit_mode or MODES[self.mode_idx]
        if mode not in SQUELCH_DEFAULT_IDX:
            mode = MODES[self.suggested_mode_idx]
        if mode not in SQUELCH_DEFAULT_IDX:
            mode = "WFM"
        self.squelch_idx[mode] = max(
            0, min(len(SQUELCH_LEVELS) - 1,
                   self.squelch_idx[mode] + delta))
        if not self.squelch_edit:
            self.toast("Squelch %s: %s"
                       % (mode, fmt_squelch(self.squelch_idx[mode])))
        self.save_state_now()
        if mode == MODES[self.mode_idx]:
            self.retune()

    def enter_squelch_edit(self):
        mode = MODES[self.mode_idx]
        if mode not in SQUELCH_DEFAULT_IDX:
            mode = MODES[self.suggested_mode_idx]
        if mode not in SQUELCH_DEFAULT_IDX:
            mode = "WFM"
        self.squelch_edit = True
        self.squelch_edit_mode = mode
        self.exit_zoom_edit()
        self.exit_wf_speed_edit()
        self.marker_mode = False
        self.marker_offset = 0

    def exit_squelch_edit(self):
        self.squelch_edit = False
        self.squelch_edit_mode = None

    def cycle_mode(self):
        """Short Y: next demodulation mode."""
        self.scanner.stop()           # manual takeover from the scanner
        self.waterfall.rds.clear(self.freq)
        if self.mode_idx == 0 and self.suggested_mode_idx not in (0, 1):
            self.mode_idx = self.suggested_mode_idx
        else:
            self.mode_idx = (self.mode_idx + 1) % len(MODES)
        if self.mode_idx:
            # remember the last sound mode: it is what the next
            # silent startup suggests on the first Y press
            self.suggested_mode_idx = self.mode_idx
        self.retune(delay=0.15)

    def y_press(self, now=None):
        """Y down: in squelch edit Y exits at once; otherwise start
        timing — short press cycles the mode on release, holding
        >600 ms opens squelch adjustment (poll_long_press)."""
        if self.state != "waterfall":
            return
        if self.squelch_edit:
            self.exit_squelch_edit()
            self._y_press_at = None
            self._y_long_fired = True   # release must not cycle the mode
            return
        if self.wf_speed_edit:
            self._y_press_at = None
            self._y_long_fired = True   # B/X exits speed adjustment
            return
        if self._y_press_at is None:
            self._y_press_at = time.time() if now is None else now
            self._y_long_fired = False

    def y_release(self, now=None):
        if self._y_press_at is None:
            return
        held = (time.time() if now is None else now) - self._y_press_at
        self._y_press_at = None
        if self._y_long_fired:
            self._y_long_fired = False
            return
        if held >= 0.6:
            self.enter_squelch_edit()
        elif self.state == "waterfall":
            self.cycle_mode()

    def poll_long_press(self, now=None):
        now = time.time() if now is None else now
        if self._a_press_at is not None and not self._a_long_fired \
                and now - self._a_press_at >= 0.6:
            self._a_long_fired = True
            if self.state == "meshcore":
                self.open_contacts("meshcore")
        if self._y_press_at is not None and not self._y_long_fired \
                and now - self._y_press_at >= 0.6:
            self._y_long_fired = True
            if self.state == "waterfall" and not self.squelch_edit \
                    and not self.wf_speed_edit:
                self.enter_squelch_edit()
        if self._b_press_at is not None and not self._b_long_fired \
                and now - self._b_press_at >= 0.6:
            self._b_long_fired = True
            if self.state == "waterfall" and not self.squelch_edit \
                    and not self.wf_speed_edit \
                    and not self.scanner.active and not self.zoom_edit:
                self.enter_zoom_edit()
        if self._x_press_at is not None and not self._x_long_fired \
                and now - self._x_press_at >= 0.6:
            self._x_long_fired = True
            if self.state == "waterfall" and not self.squelch_edit \
                    and not self.zoom_edit and not self.scanner.active \
                    and not self.wf_speed_edit:
                self.enter_wf_speed_edit()

    def b_press(self, now=None):
        """B down. On the waterfall (no scanner/squelch/zoom) start
        timing: short press = marker on release, hold >600 ms =
        zoom adjustment. In zoom mode B exits at once; everywhere
        else B is the immediate back/stop it always was."""
        if self.state == "waterfall" and self.zoom_edit:
            self.exit_zoom_edit()
            self._b_suppress_release = True
            return
        if self.state == "waterfall" and self.wf_speed_edit:
            self.exit_wf_speed_edit()
            self._b_suppress_release = True
            return
        if self.state != "waterfall" or self.squelch_edit \
                or self.scanner.active:
            self.on_back()
            self._b_suppress_release = True
            return
        if self._b_press_at is None:
            self._b_press_at = time.time() if now is None else now
            self._b_long_fired = False

    def b_release(self, now=None):
        if self._b_suppress_release:
            self._b_suppress_release = False
            return
        if self._b_press_at is None:
            return
        held = (time.time() if now is None else now) - self._b_press_at
        self._b_press_at = None
        if self._b_long_fired:
            self._b_long_fired = False
            return
        if self.state != "waterfall":
            return
        if held >= 0.6:
            if not self.squelch_edit and not self.wf_speed_edit \
                    and not self.scanner.active:
                self.enter_zoom_edit()
        else:
            self.on_back()              # short B: marker toggle/accept

    def cycle_step(self):
        """Short X: next tuning step (underline follows)."""
        self.step_idx = (self.step_idx + 1) % len(STEPS)

    def x_press(self, now=None):
        """X down. On the waterfall start timing: short press =
        step on release, hold >600 ms = waterfall-speed adjustment.
        In speed mode X exits at once; while another overlay or the
        scanner owns the D-pad, X keeps its immediate step action."""
        if self.state == "waterfall" and self.wf_speed_edit:
            self.exit_wf_speed_edit()
            self._x_suppress_release = True
            return
        if self.state != "waterfall" or self.squelch_edit \
                or self.zoom_edit or self.scanner.active:
            if self.state == "waterfall":
                self.cycle_step()
            self._x_suppress_release = True
            return
        if self._x_press_at is None:
            self._x_press_at = time.time() if now is None else now
            self._x_long_fired = False

    def x_release(self, now=None):
        if self._x_suppress_release:
            self._x_suppress_release = False
            return
        if self._x_press_at is None:
            return
        held = (time.time() if now is None else now) - self._x_press_at
        self._x_press_at = None
        if self._x_long_fired:
            self._x_long_fired = False
            return
        if self.state != "waterfall":
            return
        if held >= 0.6:
            if not self.squelch_edit and not self.zoom_edit \
                    and not self.scanner.active:
                self.enter_wf_speed_edit()
        else:
            self.cycle_step()           # short X: tuning step

    def toggle_recording(self):
        if self.recorder.active:
            path, seconds = self.recorder.stop()
            self.toast("Saved %s (%.0f s)"
                       % (os.path.basename(path), seconds))
            return
        mode = MODES[self.mode_idx]
        if mode == "off":
            self.toast("Turn audio on with Y to record")
            return
        path = self.recorder.start(self.freq, mode)
        self.toast("REC %s" % os.path.basename(path))

    def signal_level(self):
        """S-meter: (snr_db, label) from the spectrum in the
        channel, smoothed per spectrum line. Relative scale:
        4 dB of SNR per S unit, S9 at 36 dB, S9+dB above."""
        wf = self.waterfall
        if wf.line_seq != self._smeter_seq:
            self._smeter_seq = wf.line_seq
            snr = self.center_snr_db() if not self.scanner.active \
                else None
            if snr is None:
                # scanner guard uses hop time; meter wants raw SNR
                snr = self._raw_snr_db()
            if snr is not None:
                snr = max(0.0, snr)
                self._smeter_snr = snr if self._smeter_snr is None \
                    else self._smeter_snr + (snr - self._smeter_snr) * 0.35
        snr = self._smeter_snr
        if snr is None:
            return None, "S—"
        if snr > 36:
            return snr, "S9+%d" % round(snr - 36)
        return snr, "S%d" % int(snr // 4)

    def _raw_snr_db(self):
        wf = self.waterfall
        if not wf.spec_line or wf.noise_db is None:
            return None
        mode = MODES[self.mode_idx]
        span_hz = self.current_bandwidth(mode) if mode in BANDWIDTHS \
            else 50_000
        half = max(2, int(span_hz / 2 / wf.sample_rate
                          * len(wf.spec_line)))
        center = len(wf.spec_line) // 2
        window = sorted(wf.spec_line[center - half:center + half + 1])
        return window[int(len(window) * 0.75)] - wf.noise_db

    # ---------- grouped tile menu ----------
    def all_menu_items(self):
        """Every actionable menu function, without section headers.

        menu.py maps each item to exactly one tile group, so the
        grouped menu cannot silently lose a decoder or tool.
        """
        mode = MODES[self.mode_idx]
        items = []
        items.extend(self.favorites.menu_items())
        items.append({
            "title": "+ Add current to Favorites", "kind": "fav_add",
            "desc": "%s · %s — or START on the waterfall"
                    % (fmt_mhz(self.freq),
                       "off" if mode == "off" else mode)})
        items.extend(preset_items())
        if self.recorder.active:
            items.append({
                "title": "Stop recording (%.0f s)"
                         % self.recorder.elapsed,
                "kind": "record",
                "desc": os.path.basename(self.recorder.path)})
        else:
            items.append({
                "title": "Record audio (WAV)", "kind": "record",
                "desc": "records what plays to recordings/ — "
                        "or MENU on the waterfall"})
        sql_mode = MODES[self.mode_idx]
        if sql_mode not in SQUELCH_DEFAULT_IDX:
            sql_mode = MODES[self.suggested_mode_idx]
        if sql_mode not in SQUELCH_DEFAULT_IDX:
            sql_mode = "WFM"
        items.append({
            "title": "Squelch", "kind": "squelch",
            "desc": "%s threshold %s — D-pad up/down or L2/R2, "
                    "B/Y done (or hold Y on the waterfall)"
                    % (sql_mode,
                       fmt_squelch(self.squelch_idx[sql_mode]))})
        items.append({
            "title": "Waterfall speed", "kind": "waterfall_speed",
            "desc": "%d px/line — D-pad up/down row height, B/X done "
                    "(or hold X on the waterfall)"
                    % self.wf_row_height()})
        items.append({
            "title": "Help / button map", "kind": "help",
            "desc": "what every button does"})
        items.extend(func_items())
        return apply_about(items)

    def menu_tiles(self):
        return menu_tiles(self.all_menu_items())

    def menu_items(self, group_id=None):
        """Items in one group; group_id=None means the open group,
        or every item while the tile grid itself is open (useful
        for audits/tests and for START/X handling at the root)."""
        if group_id is None:
            group_id = self.menu_group
        items = self.all_menu_items()
        if group_id is None:
            return items
        return grouped_items(items).get(group_id, [])

    def menu_group_info(self):
        return GROUP_BY_ID.get(self.menu_group)

    def open_menu(self):
        """A on the waterfall: always the category tiles first."""
        self.menu_group = None
        self.menu_tile_sel = max(
            0, min(len(GROUP_INDEX) - 1, self.menu_tile_sel))
        self.state = "menu"

    def open_menu_group(self, group_id):
        if group_id not in GROUP_BY_ID:
            return
        self.menu_group = group_id
        self.menu_tile_sel = GROUP_INDEX[group_id]
        self.menu_sel = self.menu_sel_by_group.get(group_id, 0)
        self._clamp_menu_sel()
        self.state = "menu"

    def close_menu_group(self):
        if self.menu_group is not None:
            self.menu_sel_by_group[self.menu_group] = self.menu_sel
            self.menu_tile_sel = GROUP_INDEX[self.menu_group]
        self.menu_group = None
        self.state = "menu"

    def _selectable(self, items, idx):
        return 0 <= idx < len(items) and items[idx]["kind"] != "header"

    def _clamp_menu_sel(self):
        items = self.menu_items()
        if not items:
            self.menu_sel = 0
            return
        self.menu_sel = max(0, min(len(items) - 1, self.menu_sel))
        if self.menu_group is not None:
            self.menu_sel_by_group[self.menu_group] = self.menu_sel

    def toast(self, msg):
        self.fav_msg = msg
        self.fav_msg_until = time.time() + 3.0

    def is_current_favorite(self):
        return self.favorites.contains(self.freq, MODES[self.mode_idx])

    def add_current_favorite(self):
        mode = MODES[self.mode_idx]
        bandwidth = self.current_bandwidth(mode) \
            if mode in BANDWIDTHS else None
        status, entry = self.favorites.add(
            self.freq, mode, bandwidth, GAINS[self.gain_idx])
        if status == "added":
            self.toast("Added to Favorites: %s" % entry["name"])
        elif status == "updated":
            self.toast("Updated favorite: %s" % entry["name"])
        elif status == "full":
            self.toast("Favorites full — delete something in the menu [X]")
        return status, entry

    def delete_selected_favorite(self):
        items = self.menu_items()
        if not self._selectable(items, self.menu_sel):
            return
        item = items[self.menu_sel]
        if item["kind"] != "favorite":
            return
        entry = self.favorites.remove(item["fav_index"])
        if entry is not None:
            self.toast("Deleted from Favorites: %s" % entry["name"])
        self._clamp_menu_sel()

    # ---------- MeshCore contacts ----------
    def contacts_visible(self):
        ctype = CONTACT_FILTERS[self.contacts_filter][0]
        return self.contacts.filtered(ctype, self.contacts_recent)

    def open_contacts(self, return_to):
        self.contacts.reload()
        if return_to == "menu" and self.menu_group is None:
            self.menu_group = "meshcore"
            self.menu_tile_sel = GROUP_INDEX["meshcore"]
        self.contacts_return = return_to
        items = self.contacts_visible()
        self.contacts_sel = max(
            0, min(self.contacts_sel, len(items) - 1)) if items else 0
        self.state = "contacts"

    def contacts_nav(self, dx, dy):
        if dx:
            self.contacts_filter = (self.contacts_filter + dx) \
                % len(CONTACT_FILTERS)
            self.contacts_sel = 0
        elif dy:
            items = self.contacts_visible()
            if items:
                self.contacts_sel = max(
                    0, min(len(items) - 1, self.contacts_sel - dy))

    # ---------- MeshCore frame selection / details / map ----------
    def meshcore_selected(self):
        frames = self.meshcore.frames
        if not frames:
            return None
        if self.meshcore_sel_ref is not None and \
                any(fr is self.meshcore_sel_ref for fr in frames):
            return self.meshcore_sel_ref
        return frames[-1]

    def meshcore_nav(self, dy):
        rev = list(reversed(self.meshcore.frames))
        if not rev or not dy:
            return
        sel = self.meshcore_selected()
        idx = next((i for i, fr in enumerate(rev) if fr is sel), 0)
        # list is newest-first: D-pad down (dy=-1) moves to older
        idx = max(0, min(len(rev) - 1, idx - dy))
        self.meshcore_sel_ref = rev[idx]

    def open_frame_detail(self):
        frame = self.meshcore_selected()
        if frame is None:
            self.open_contacts("meshcore")
            return
        self.meshcore_detail_frame = frame
        self.meshcore_detail_scroll = 0
        self.state = "meshcore_detail"

    def open_map(self, return_to, center=None):
        if return_to == "menu" and self.menu_group is None:
            self.menu_group = "meshcore"
            self.menu_tile_sel = GROUP_INDEX["meshcore"]
        self.map_view.open(return_to, center)
        self.state = "map"

    def open_route(self, return_to):
        """Y in the decoder/details: route of the selected frame
        on the offline map (sender > relays > dest > home)."""
        frame = self.meshcore_detail_frame \
            if return_to == "meshcore_detail" \
            else self.meshcore_selected()
        if frame is None:
            self.toast("No frame yet — route needs a decoded frame")
            return
        route = build_route(frame, self.contacts)
        self.map_view.open_route(route, return_to,
                                 self.W, self.H - 66 - 46)
        self.state = "map"

    # ---------- stream: waterfall + audio from a single IQ ----------
    def start_stream(self, delay=0.4):
        """Request a stream (re)start after debounce; does not block the UI.
        C helper: waterfall and demodulation at the same time. Without
        the helper, fallback: off -> waterfall, WFM/NFM/AM -> rtl_fm
        audio only. While paused nothing starts — resuming applies
        the parameters."""
        if self.paused:
            return
        with self._stream_cond:
            self._stream_pending = (self.freq, GAINS[self.gain_idx],
                                    MODES[self.mode_idx],
                                    self.current_bandwidth(),
                                    self.current_squelch_db(),
                                    self.stream_sample_rate(),
                                    self.view_span_hz())
            self.save_state_now()
            self._stream_deadline = time.time() + delay
            self.tuning = True
            if self._stream_thread is None or \
                    not self._stream_thread.is_alive():
                self._stream_thread = threading.Thread(
                    target=self._stream_worker, daemon=True)
                self._stream_thread.start()
            self._stream_cond.notify_all()

    def _stream_worker(self):
        """The only thread doing kill/start of rtl_*; merges rapid changes
        into one restart with the latest parameters."""
        while True:
            with self._stream_cond:
                while self._stream_pending is None:
                    self._stream_cond.wait(timeout=5)
                    if self._stream_pending is None and not self.running:
                        return
                wait = self._stream_deadline - time.time()
                if wait > 0:
                    self._stream_cond.wait(timeout=wait)
                    continue
                (freq, gain, mode, bandwidth, squelch_db,
                 sample_rate, view_span) = self._stream_pending
                self._stream_pending = None
                self._stream_busy = True
            try:
                self.waterfall.stop()
                self.audio.stop()
                if self.unified:
                    self.audio.status = ""
                    self.waterfall.start(freq, gain, mode, bandwidth,
                                         sample_rate=sample_rate,
                                         squelch_db=squelch_db,
                                         pcm_sink=self.recorder.write,
                                         view_span=view_span)
                elif mode == "off":
                    self.audio.status = ""
                    self.waterfall.start(freq, gain, mode, bandwidth,
                                         sample_rate=sample_rate,
                                         view_span=view_span)
                else:
                    # rtl_fm fallback: recording works, squelch does
                    # not (it lives in the C helper)
                    self.audio.start(freq, gain, mode,
                                     pcm_sink=self.recorder.write)
            except Exception:
                pass
            with self._stream_cond:
                self._stream_busy = False
                self.tuning = self._stream_pending is not None
                self._stream_cond.notify_all()

    def wait_stream(self, timeout=10.0):
        """Selftest: wait until the pending restart is applied."""
        deadline = time.time() + timeout
        with self._stream_cond:
            while (self._stream_pending is not None or self._stream_busy) \
                    and time.time() < deadline:
                self._stream_cond.wait(timeout=0.2)
        return self._stream_pending is None and not self._stream_busy

    def stop_stream(self):
        """Immediate stop (menu/jobs/exit).
        Cancels the pending restart and waits for the worker thread so
        the dongle is free for rtl_433/rtl_power/rtl_test."""
        with self._stream_cond:
            self._stream_pending = None
            self.tuning = False
            self._stream_cond.notify_all()
        self.wait_stream(timeout=3)
        self.waterfall.stop()
        self.audio.stop()

    def toggle_pause(self):
        """SELECT alone: pause the waterfall AND the sound.

        waterfall.paused alone only dropped spectrum lines while the C
        helper kept demodulating to aplay — the radio kept playing
        despite the pause. So pause stops the whole IQ stream
        (rtl_sdr + helper + aplay; in the fallback rtl_fm + aplay),
        and resuming starts it fresh with the current parameters.
        Tuning/gain/bandwidth/mode while paused only change the
        on-screen settings (start_stream does nothing while paused),
        so the sound does not come back on its own."""
        self.paused = not self.paused
        self.waterfall.paused = self.paused
        if self.paused:
            self.stop_stream()
            self.waterfall.audio_peak = 0
        else:
            if self.scanner.active:
                # scanner does not hop right after resuming
                self.scanner.hop_at = time.time()
                self.scanner.signal_seen = False
            self.start_stream(delay=0.05)

    def retune(self, delay=0.4):
        if self.state == "waterfall":
            self.start_stream(delay=delay)

    def tune(self, delta):
        self.freq = max(FREQ_MIN, min(FREQ_MAX, self.freq + delta))
        self.waterfall.rds.clear(self.freq)
        self.retune()

    def marker_freq(self):
        return max(FREQ_MIN, min(FREQ_MAX, self.freq + self.marker_offset))

    def toggle_marker(self):
        """B on the waterfall: enter marker / accept to center."""
        if not self.marker_mode:
            self.marker_mode = True
            self.marker_offset = 0
            return
        target = self.marker_freq()
        self.marker_mode = False
        self.marker_offset = 0
        if target != self.freq:
            self.freq = target
            self.retune(delay=0.05)

    def apply_tuning_item(self, item, state="waterfall"):
        """Preset/favorite/scanner: freq + mode + bandwidth + gain at
        once, waterfall with sound, RDS cleared for the new station.
        Explicitly choosing a preset/favorite clears the pause."""
        self.paused = False
        self.waterfall.paused = False
        self.exit_squelch_edit()
        self.exit_zoom_edit()
        self.exit_wf_speed_edit()
        self.marker_mode = False
        self.marker_offset = 0
        self.freq = item["freq"]
        if item["mode"] in MODES:
            self.mode_idx = MODES.index(item["mode"])
            self.suggested_mode_idx = self.mode_idx
        if item.get("gain_idx") is not None:
            self.gain_idx = item["gain_idx"]
        if item.get("bandwidth") and item["mode"] in BANDWIDTHS:
            self.bandwidth_idx[item["mode"]] = \
                nearest_bandwidth_idx(item["mode"], item["bandwidth"])
        self.waterfall.rds.clear(self.freq)
        self.state = state
        self.start_stream(delay=0.05)

    def center_snr_db(self):
        """Band-center SNR from the latest spectrum line (scanner):
        peak in the channel window minus the noise median."""
        wf = self.waterfall
        if not wf.spec_line or wf.noise_db is None:
            return None
        if wf.last_line_at < self.scanner.hop_at:
            return None         # lines still from the old frequency
        # upper quartile instead of the peak: a single noise spike in
        # AM/NFM does not fake a signal, and a filled FM/LoRa channel
        # still shows
        return self._raw_snr_db()

    def poll_scanner(self):
        if self.paused or not self.scanner.active \
                or self.state not in ("waterfall", "actscan"):
            return
        item = self.scanner.poll(time.time(), self.center_snr_db())
        if item is not None:
            self.apply_tuning_item(item, state=self.state)

    # ---------- extra decoders ----------
    def ext_info(self):
        return self.ext_decoders[self.ext_id]

    def ext_selected(self):
        frames = self.ext_info()["decoder"].frames
        if self.ext_sel_ref is not None and \
                any(fr is self.ext_sel_ref for fr in frames):
            return self.ext_sel_ref
        return frames[-1] if frames else None

    def ext_nav(self, dy):
        rev = list(reversed(self.ext_info()["decoder"].frames))
        if not rev:
            return
        sel = self.ext_selected()
        idx = next((i for i, fr in enumerate(rev) if fr is sel), 0)
        idx = max(0, min(len(rev) - 1, idx - dy))
        self.ext_sel_ref = rev[idx]

    def ext_start(self, ext_id):
        info = self.ext_decoders[ext_id]
        dec = info["decoder"]
        gain = GAINS[self.gain_idx]
        if info.get("scan"):
            ok = dec.start(gain, scan=True)
        elif info.get("tuned_freq"):
            ok = dec.start(gain, freq_hz=self.freq)
        else:
            ok = dec.start(gain)
        return ok

    def ext_stop_all(self):
        for info in self.ext_decoders.values():
            try:
                info["decoder"].stop()
            except Exception:
                pass

    def ext_detail_lines(self, frame):
        lines = []
        for key in sorted(frame):
            val = frame[key]
            if val in (None, "", [], {}):
                continue
            text = str(val)
            if len(text) > 110:
                text = text[:107] + "..."
            lines.append("%s: %s" % (key, text))
        return lines or ["(empty frame)"]

    def open_ext_map(self):
        frame = self.ext_selected()
        if not frame or frame.get("lat") is None or \
                frame.get("lon") is None:
            self.toast("No position in this frame")
            return
        route = {"points": [{"name": frame.get("title", "?"),
                             "lat": frame["lat"],
                             "lon": frame["lon"],
                             "role": "frame", "hash": "",
                             "type": None}],
                 "segments": [], "total_km": 0.0, "missing": [],
                 "trail": [],
                 "title": frame.get("title", "frame")}
        self.map_view.open_route(route, "extdecoder")
        self.state = "map"

    def open_identifier_suggestion(self):
        """A on the identifier result: open the suggested decoder
        (or listen in the suggested mode / go to the waterfall)."""
        ident = self.identifier
        if ident.phase != "done" or not ident.result:
            return
        suggestion = ident.result.get("suggestion")
        if not suggestion:
            return
        kind, value = suggestion["action"]
        if kind == "waterfall":
            self.state = "waterfall"
            self.start_stream(delay=0.05)
            return
        if kind == "tune":
            self.apply_tuning_item({
                "freq": self.freq, "mode": value,
                "bandwidth": None, "gain_idx": None})
            return
        for item in self.all_menu_items():
            if item.get("id") == value:
                self.start_job(item)
                return
        self.toast("Suggested decoder not in the menu")


    # ---------- ADS-B map / activity scanner / IQ / RDS scan ----------
    def open_adsb_map(self):
        pts = self.adsb.store.map_points()
        if not pts:
            self.toast("No aircraft position yet - wait for CPR pair")
            return
        self.map_view.open_live(
            "adsb", self.adsb.store.map_points,
            "ADS-B airplanes - offline map", zoom=9)
        self.state = "map"

    def decoder_selected(self):
        frames = self.decoder.frames
        if self.decoder_sel_ref is not None and \
                any(fr is self.decoder_sel_ref for fr in frames):
            return self.decoder_sel_ref
        return frames[-1] if frames else None

    def decoder_nav(self, dy):
        rev = list(reversed(self.decoder.frames))
        if not rev:
            return
        sel = self.decoder_selected()
        idx = next((i for i, fr in enumerate(rev) if fr is sel), 0)
        idx = max(0, min(len(rev) - 1, idx - dy))
        self.decoder_sel_ref = rev[idx]

    def start_actscan(self, item):
        if item.get("set") == "voice":
            items = voice_channels()
            name = "voice bands"
        else:
            items = self.favorites.menu_items()
            name = "Favorites"
        if not items:
            self.toast("No favorites - add with START on the waterfall")
            return
        first = self.scanner.start(items, time.time(), set_name=name)
        self.apply_tuning_item(first, state="actscan")
        self.toast("Activity scanner: %s, %d channels"
                   % (name, len(items)))

    def start_iq_record(self):
        self.stop_stream()
        ok, msg = self.iqrec.start(self.freq, GAINS[self.gain_idx])
        if not ok:
            self.show_text("Record IQ - error",
                           ["Could not start IQ recording:", msg])
            return
        self.state = "iqrecord"

    def stop_iq_record(self):
        msg = self.iqrec.stop()
        if msg:
            self.toast(msg)
        self.state = "menu"

    def start_rds_scan(self):
        self.stop_stream()
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        csv = os.path.join(OUT_DIR, "rds-scan-%s.csv" % stamp)
        cmd = [os.path.join(BIN_DIR, "rtl_power"),
               "-f", "88M:108M:100k", "-g", "40", "-i", "3",
               "-e", "30", csv]
        try:
            proc = spawn(cmd, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, env=tool_env())
        except OSError as e:
            self.show_text("FM RDS scan - error",
                           ["Failed to start rtl_power:", str(e)])
            return
        self.rds_scan = {"phase": "sweep", "queue": [], "idx": 0,
                         "dwell_until": 0.0, "visit_at": time.time(),
                         "found": 0, "proc": proc, "csv": csv,
                         "error": ""}
        self.state = "rds_scan"

    def cancel_rds_scan(self):
        proc = self.rds_scan.get("proc")
        if proc is not None:
            kill_tree(proc)
        self.rds_scan["proc"] = None
        self.rds_scan["phase"] = "idle"
        self.stop_stream()

    def _rds_visit_next(self):
        scan = self.rds_scan
        if scan["idx"] >= len(scan["queue"]):
            scan["phase"] = "done"
            self.stop_stream()
            return
        freq = scan["queue"][scan["idx"]]
        self.apply_tuning_item(
            {"freq": freq, "mode": "WFM", "bandwidth": 200_000,
             "gain_idx": None}, state="rds_scan")
        scan["visit_at"] = time.time()
        scan["dwell_until"] = time.time() + 5.0

    def poll_rds_scan(self):
        scan = self.rds_scan
        if self.state != "rds_scan":
            return
        now = time.time()
        if scan["phase"] == "sweep":
            proc = scan["proc"]
            if proc is None or proc.poll() is None:
                return
            scan["proc"] = None
            spec = parse_rtl_power_csv(scan["csv"])
            if spec is None:
                scan["phase"] = "done"
                scan["error"] = "FM sweep produced no data - dongle busy?"
                return
            freqs, peak, noise = spec
            scan["queue"] = fm_peaks(freqs, peak, noise)
            scan["idx"] = 0
            scan["phase"] = "visit"
            self._rds_visit_next()
            return
        if scan["phase"] != "visit":
            return
        rds = self.waterfall.rds
        heard = bool(rds.ps and rds.pi)
        if heard and now - scan["visit_at"] >= 1.5:
            before = len(self.station_log)
            self.station_log.note(self.freq, rds.ps, rds.pi,
                                  rds.pty_name)
            if len(self.station_log) > before:
                scan["found"] += 1
            scan["idx"] += 1
            self._rds_visit_next()
        elif now >= scan["dwell_until"]:
            if rds.ps:
                before = len(self.station_log)
                self.station_log.note(self.freq, rds.ps, rds.pi,
                                      rds.pty_name)
                if len(self.station_log) > before:
                    scan["found"] += 1
            scan["idx"] += 1
            self._rds_visit_next()

    def poll_passive_rds(self):
        """Collect RDS identities while listening normally."""
        now = time.time()
        if now - self._rds_note_at < 2.0:
            return
        rds = self.waterfall.rds
        if self.state == "waterfall" and rds.ps:
            self._rds_note_at = now
            self.station_log.note(self.freq, rds.ps, rds.pi,
                                  rds.pty_name)

    # ---------- menu jobs ----------
    def start_job(self, item):
        if item["kind"] == "fav_add":
            status, entry = self.add_current_favorite()
            if entry is not None and self.menu_group == "favorites":
                # select the freshly added/updated favorite in the group
                for idx, it in enumerate(self.menu_items()):
                    if it["kind"] == "favorite" \
                            and it["freq"] == entry["freq"] \
                            and it["mode"] == entry["mode"]:
                        self.menu_sel = idx
                        self.menu_sel_by_group["favorites"] = idx
                        break
            return
        if item["kind"] == "record":
            self.toggle_recording()
            if self.recorder.active:
                self.state = "waterfall"
                self.start_stream(delay=0.05)
            return
        if item["kind"] == "squelch":
            self.state = "waterfall"
            self.enter_squelch_edit()
            self.start_stream(delay=0.05)
            return
        if item["kind"] == "waterfall_speed":
            self.state = "waterfall"
            self.enter_wf_speed_edit()
            self.start_stream(delay=0.05)
            return
        if item["kind"] == "help":
            self.state = "help"
            return
        if item["kind"] == "contacts":
            self.open_contacts("menu")
            return
        if item["kind"] == "map":
            self.open_map("menu")
            return
        if item["kind"] == "meshcore_log":
            self.show_text("MeshCore frame log",
                           recent_log_lines(limit=40))
            return
        if item["kind"] == "meshcore_channels":
            self.channels.reload()
            lines = ["%d known channels (GRP_TXT decrypts when "
                     "the hash+MAC match):" % len(self.channels),
                     ""]
            for c in self.channels.channels:
                lines.append("%s  hash %02x  %s%s" % (
                    c["name"], c["hash"], c["kind"],
                    "  (local)" if c["local"] else ""))
            lines += ["", "Add yours: tools/add_meshcore_channel.py "
                      "'#name'"]
            self.show_text("MeshCore channels", lines)
            return
        if item["kind"] in ("preset", "favorite"):
            self.scanner.stop()
            self.apply_tuning_item(item)
            return
        if item["kind"] == "scanner":
            items = self.favorites.menu_items()
            if not items:
                self.toast("No favorites — add with START on the waterfall")
                return
            first = self.scanner.start(items, time.time(),
                                       set_name="Favorites")
            self.apply_tuning_item(first)
            self.toast("Favorites scanner: %d entries" % len(items))
            return
        if item["kind"] == "actscan":
            self.start_actscan(item)
            return
        if item["kind"] == "iqrecord":
            self.scanner.stop()
            self.start_iq_record()
            return
        if item["kind"] == "rds_scan":
            self.scanner.stop()
            self.start_rds_scan()
            return
        if item["kind"] == "rds_log":
            self.rds_log_sel = 0
            self.state = "rds_log"
            return
        self.scanner.stop()
        self.stop_stream()
        if item["kind"] == "identify":
            if self.menu_group is None:
                self.menu_group = "tools"
                self.menu_tile_sel = GROUP_INDEX["tools"]
            if not self.identifier.start(self.freq,
                                         GAINS[self.gain_idx]):
                self.show_text("Signal identifier — error",
                               ["Failed to start capture:",
                                self.identifier.error])
                return
            self.job = item
            self.state = "identify"
            return
        if item["kind"] == "extdecoder":
            self.ext_id = item["id"]
            if not self.ext_start(item["id"]):
                self.show_text(
                    self.ext_info()["title"] + " — error",
                    ["Failed to start decoder:",
                     self.ext_info()["decoder"].error])
                return
            self.job = item
            self.ext_sel_ref = None
            self.state = "extdecoder"
            return
        if item["kind"] == "adsb":
            if not self.adsb.start(GAINS[self.gain_idx]):
                self.show_text("ADS-B decoder — error",
                               ["Failed to start rtl_adsb:",
                                self.adsb.error])
                return
            self.job = item
            self.state = "adsb"
            return
        if item["kind"] == "meshcore":
            if not self.meshcore.start(GAINS[self.gain_idx]):
                self.show_text("MeshCore decoder — error",
                               ["Failed to start MeshCore decoder:",
                                self.meshcore.error])
                return
            self.job = item
            self.meshcore_sel_ref = None
            self.state = "meshcore"
            return
        if item["kind"] == "decoder":
            if not self.decoder.start(GAINS[self.gain_idx]):
                self.show_text("433 MHz decoder — error",
                               ["Failed to start rtl_433:",
                                self.decoder.error])
                return
            self.job = item
            self.decoder_sel_ref = None
            self.state = "decoder"
            return
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        try:
            if item["kind"] == "test":
                cmd = [os.path.join(BIN_DIR, "rtl_test"), "-t"]
                self.job_csv = None
            else:
                self.job_csv = os.path.join(
                    OUT_DIR, "%s-%s.csv" % (item["id"], stamp))
                cmd = [os.path.join(BIN_DIR, "rtl_power")] + item["args"] + \
                    [self.job_csv]
            self.proc = spawn(
                cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                env=tool_env())
            self.job_out = []
            self.job_thread = threading.Thread(
                target=self._job_reader, args=(self.proc,), daemon=True)
            self.job_thread.start()
            # hard limit: test 5 s, scan = scan time + margin
            self.job_timeout = 5.0 if item["kind"] == "test" \
                else float(item.get("duration", 60)) + 20.0
        except OSError as e:
            self.show_text(item["title"], ["Failed to start:", str(e)])
            return
        self.job = item
        self.job_start = time.time()
        self.state = "running"

    def _job_reader(self, proc):
        try:
            for raw in proc.stdout:
                self.job_out.append(raw)
        except Exception:
            pass

    def poll_job(self):
        if self.proc is None:
            return
        timed_out = (self.job_timeout and
                     time.time() - self.job_start > self.job_timeout)
        if self.proc.poll() is None and not timed_out:
            return
        item = self.job
        if timed_out and self.proc.poll() is None:
            kill_tree(self.proc)        # SIGTERM -> SIGKILL the group + reap
        else:
            kill_tree(self.proc)        # reap (no zombie)
        self.proc = None
        if self.job_thread is not None:
            self.job_thread.join(timeout=0.3)
            self.job_thread = None
        text = b"".join(self.job_out).decode("utf-8", "replace")
        self.job_out = []
        if item["kind"] == "test":
            lines = [ln.rstrip() for ln in text.splitlines() if ln.strip()]
            if timed_out:
                lines += ["", "rtl_test did not finish in %d s — "
                          "killed, dongle freed." % int(self.job_timeout)]
            if not lines:
                lines = ["No output from rtl_test — dongle busy "
                         "or unplugged."]
            self.show_text("Dongle test — result", lines)
            self.dongle_ok, self.dongle_txt = dongle_status()
            return
        spec = parse_rtl_power_csv(self.job_csv) if self.job_csv else None
        if spec is None:
            lines = ["Scan produced no spectrum data — the dongle may "
                     "be busy with another process.", ""]
            lines += [ln.rstrip() for ln in text.splitlines() if ln.strip()][-12:]
            self.show_text(item["title"] + " — error", lines)
            return
        self.spec = spec
        self.spec_title = item["title"]
        self.spec_file = self.job_csv
        self.spec_marker = item.get("marker_mhz")
        self.state = "spectrum"

    def cancel_job(self):
        proc, self.proc = self.proc, None
        kill_tree(proc)
        if self.job_thread is not None:
            self.job_thread.join(timeout=0.3)
            self.job_thread = None
        self.decoder.stop()
        self.adsb.stop()
        self.meshcore.stop()
        self.ext_stop_all()
        self.identifier.stop()
        self.iqrec.stop()
        self.cancel_rds_scan()
        self.ext_id = None
        self.state = "menu"
        self.dongle_ok, self.dongle_txt = dongle_status()

    def cleanup(self):
        """Clean up ALL children — also from atexit/signal
        and on SELECT+START exit."""
        self.running = False
        proc, self.proc = self.proc, None
        kill_tree(proc)
        self.decoder.stop()
        self.adsb.stop()
        self.meshcore.stop()
        self.ext_stop_all()
        self.identifier.stop()
        self.scanner.stop()
        self.stop_stream()
        self.recorder.stop()
        self.iqrec.stop()
        self.cancel_rds_scan()
        self.save_state_now(force=True)
        with self._stream_cond:
            self._stream_cond.notify_all()

    def show_text(self, title, lines):
        self.text_title = title
        self.text_lines = lines
        self.state = "text"

    # ---------- input ----------
    def on_action(self):      # A
        if self.squelch_edit:
            return              # B or Y exits squelch adjustment
        if self.state == "waterfall":
            self.scanner.stop()         # A ends the scanner and opens the menu
            self.exit_zoom_edit()       # A leaves zoom and opens the menu
            self.exit_wf_speed_edit()   # A leaves speed edit and opens menu
            self.marker_mode = False    # A cancels the marker and opens the menu
            self.marker_offset = 0
            self.stop_stream()
            self.open_menu()
        elif self.state == "menu" and self.menu_group is None:
            tiles = self.menu_tiles()
            self.menu_tile_sel = max(
                0, min(len(tiles) - 1, self.menu_tile_sel))
            self.open_menu_group(tiles[self.menu_tile_sel]["id"])
        elif self.state == "menu":
            self._clamp_menu_sel()
            items = self.menu_items()
            if items:
                self.start_job(items[self.menu_sel])
        elif self.state == "meshcore":
            self.open_frame_detail()
        elif self.state == "extdecoder":
            frame = self.ext_selected()
            if frame is not None:
                self.show_text(self.ext_info()["title"] + " frame",
                               self.ext_detail_lines(frame))
        elif self.state == "identify":
            self.open_identifier_suggestion()
        elif self.state == "adsb":
            self.open_adsb_map()
        elif self.state == "decoder":
            frame = self.decoder_selected()
            if frame is not None:
                self.show_text("433 MHz frame",
                               self.ext_detail_lines(frame))
        elif self.state == "actscan":
            item = self.scanner.current()
            self.scanner.stop()
            if item is not None:
                self.apply_tuning_item(item)
                self.toast("Scanner stop: %s"
                           % item["title"].lstrip("★ ").strip())
        elif self.state == "rds_log":
            stations = self.station_log.list()
            if stations:
                st = stations[max(0, min(len(stations) - 1,
                                         self.rds_log_sel))]
                self.apply_tuning_item(
                    {"freq": st["freq"], "mode": "WFM",
                     "bandwidth": 200_000, "gain_idx": None})
        elif self.state == "rds_scan":
            if self.rds_scan["phase"] == "done":
                self.rds_log_sel = 0
                self.state = "rds_log"
        elif self.state == "contacts":
            items = self.contacts_visible()
            center = None
            if items:
                c = items[max(0, min(len(items) - 1,
                                     self.contacts_sel))]
                if c["lat"] is not None:
                    center = (c["lat"], c["lon"])
            self.open_map("contacts", center)
        elif self.state == "map":
            mv = self.map_view
            if mv.route:
                mv.selected = mv.nearest_route_point()
            else:
                mv.selected = mv.nearest()
                mv.detail_open = not mv.detail_open \
                    and mv.selected is not None

    def a_press(self, now=None):
        """A down.  In the MeshCore decoder A is timed: short =
        frame details on release, hold >600 ms = contacts over
        the live decoder.  Everywhere else A acts at once."""
        if self.state != "meshcore":
            self.on_action()
            return
        if self._a_press_at is None:
            self._a_press_at = time.time() if now is None else now
            self._a_long_fired = False

    def a_release(self, now=None):
        if self._a_press_at is None:
            return
        held = (time.time() if now is None else now) - self._a_press_at
        self._a_press_at = None
        if self._a_long_fired:
            self._a_long_fired = False
            return
        if self.state != "meshcore":
            return
        if held >= 0.6:
            self.open_contacts("meshcore")
        else:
            self.open_frame_detail()

    def on_back(self):        # B: marker/back, NEVER exits the app
        if self.zoom_edit:
            self.exit_zoom_edit()
        elif self.wf_speed_edit:
            self.exit_wf_speed_edit()
        elif self.squelch_edit:
            self.exit_squelch_edit()
        elif self.state == "help":
            self.state = "menu"
        elif self.state == "meshcore_detail":
            self.state = "meshcore"
        elif self.state == "map" and self.map_view.detail_open:
            self.map_view.detail_open = False
        elif self.state == "map":
            self.state = self.map_view.return_to
        elif self.state == "contacts":
            self.state = self.contacts_return
        elif self.state == "waterfall" and self.scanner.active:
            self.scanner.stop()         # B stops the scanner on the current one
            item = self.scanner.current()
            if item:
                self.toast("Scanner stop: %s"
                           % item["title"].lstrip("★ ").strip())
        elif self.state == "waterfall":
            self.toggle_marker()
        elif self.state == "menu" and self.menu_group is not None:
            self.close_menu_group()
        elif self.state == "menu":
            self.state = "waterfall"
            self.start_stream(delay=0.05)
        elif self.state == "identify":
            self.identifier.stop()      # cancel capture / leave result
            self.state = "menu"         # back to the Tools group list
        elif self.state == "actscan":
            self.scanner.stop()
            self.stop_stream()
            self.state = "menu"
        elif self.state == "iqrecord":
            self.stop_iq_record()
        elif self.state == "rds_scan":
            self.cancel_rds_scan()
            self.state = "menu"
        elif self.state == "rds_log":
            self.state = "menu"
        elif self.state in ("running", "decoder", "adsb", "meshcore",
                            "extdecoder"):
            self.cancel_job()
        elif self.state == "text" and self.ext_id and \
                self.ext_info()["decoder"].started_at:
            # back from frame details to the live decoder screen
            self.state = "extdecoder"
        elif self.state == "text" and self.decoder.started_at \
                and self.job and self.job.get("kind") == "decoder":
            self.state = "decoder"
        else:
            self.state = "menu"
            self.dongle_ok, self.dongle_txt = dongle_status()

    def exit_combo_pressed(self):
        """SELECT (14) + START (13) — mapping from BrickMesh."""
        if 13 in self._buttons_held and 14 in self._buttons_held:
            return True
        for js in self.joysticks:
            try:
                if js.get_numbuttons() > 14 and js.get_button(14) \
                        and js.get_button(13):
                    return True
            except pygame.error:
                pass
        return False

    def shift_digit(self, direction):
        """Left/right: underline to a higher digit (direction>0,
        step x10, underline moves left) or a lower one (direction<0,
        step /10, moves right). No wraparound — at the edge digits
        the underline stays put."""
        self.step_idx = max(0, min(len(STEPS) - 1,
                                   self.step_idx + direction))
        if self.waterfall.error:
            self.retune(delay=0.05)     # D-pad = retry the dongle

    def on_nav(self, dx, dy):
        if self.squelch_edit and self.state == "waterfall":
            if dy:
                self.adjust_squelch(dy)
        elif self.wf_speed_edit and self.state == "waterfall":
            if dy:
                self.adjust_wf_speed(dy)  # up = taller rows
        elif self.zoom_edit and self.state == "waterfall":
            if dx:
                self.adjust_zoom(dx)    # right = in, left = out
            elif dy:
                self.adjust_wf_floor(dy)  # up = less noise drawn
        elif self.state == "waterfall" and self.scanner.active:
            # scanner takes priority: left/right (and down/up)
            # previous/next favorite
            now = time.time()
            item = self.scanner.next(now) if (dx > 0 or dy > 0) \
                else self.scanner.prev(now)
            if item is not None:
                self.apply_tuning_item(item)
        elif self.state == "waterfall":
            step = STEPS[self.step_idx]
            if self.marker_mode:
                # marker takes priority: D-pad moves the line over the
                # spectrum, not the digit or tuning; left/right by one
                # step, up/down by 10 steps; the marker stays within
                # the visible window (zoom span) and tuner range
                delta = dx * step if dx else dy * step * 10
                span = self.view_span_hz() // 2
                self.marker_offset = max(-span, min(span,
                                                    self.marker_offset + delta))
                self.marker_offset = max(FREQ_MIN - self.freq,
                                         min(FREQ_MAX - self.freq,
                                             self.marker_offset))
            elif dx:
                # left/right moves the underline to the digit on the
                # left (higher, step x10) / right (lower, step /10)
                self.shift_digit(-dx)
            elif dy:
                # up/down changes the underlined digit's value
                # up/down (with carry)
                self.tune(dy * step)
        elif self.state == "meshcore" and dy:
            self.meshcore_nav(dy)
        elif self.state == "extdecoder" and dy:
            self.ext_nav(dy)
        elif self.state == "decoder" and dy:
            self.decoder_nav(dy)
        elif self.state == "rds_log" and dy:
            stations = self.station_log.list()
            if stations:
                self.rds_log_sel = max(
                    0, min(len(stations) - 1,
                           self.rds_log_sel - dy))
        elif self.state == "actscan" and (dx or dy):
            now = time.time()
            item = self.scanner.next(now) if (dx > 0 or dy > 0) \
                else self.scanner.prev(now)
            if item is not None:
                self.apply_tuning_item(item, state="actscan")
        elif self.state == "meshcore_detail" and dy:
            self.meshcore_detail_scroll = max(
                0, self.meshcore_detail_scroll - dy * 3)
        elif self.state == "map" and (dx or dy):
            self.map_view.pan(dx, dy, self.W, self.H - 66 - 46)
        elif self.state == "contacts":
            self.contacts_nav(dx, dy)
        elif self.state == "menu" and self.menu_group is None:
            # 3x2 tile grid: left/right walks the tiles, up/down
            # switches row in the same column (wrapping is handy
            # with only two rows and a held D-pad).
            tiles = self.menu_tiles()
            if dx:
                self.menu_tile_sel = \
                    (self.menu_tile_sel + dx) % len(tiles)
            elif dy:
                col = self.menu_tile_sel % 3
                row = self.menu_tile_sel // 3
                row = (row - dy) % 2
                self.menu_tile_sel = min(len(tiles) - 1, row * 3 + col)
        elif self.state == "menu" and dy:
            # group list: up/down navigates, wrapping at the ends
            items = self.menu_items()
            if items:
                self.menu_sel = (self.menu_sel - dy) % len(items)
                self.menu_sel_by_group[self.menu_group] = self.menu_sel

    def on_button(self, btn):
        # 4=B 5=A 6=X 7=Y 8=L1 9=R1 10=L2 11=R2 12=Menu 13=Start 14=Select
        if btn == 5:
            self.a_press()
        elif btn == 4:
            self.b_press()
        elif btn == 13 and 14 not in self._buttons_held:
            # START adds to Favorites on RELEASE, so SELECT+START
            # (exit, handled by the loop first) adds nothing.
            self._start_pending = True
        elif btn == 12:
            # MENU: record audio toggle
            if self.state in ("waterfall", "menu"):
                self.toggle_recording()
        elif self.state == "menu" and self.menu_group == "favorites" \
                and btn == 6:
            self.delete_selected_favorite()   # X deletes the favorite
        elif self.state == "contacts" and btn == 6:
            self.contacts_recent = not self.contacts_recent
            self.contacts_sel = 0
        elif self.state == "contacts" and btn in (8, 9):
            items = self.contacts_visible()
            if items:
                self.contacts_sel = max(
                    0, min(len(items) - 1,
                           self.contacts_sel + (9 if btn == 9 else -9)))
        elif self.state == "map" and btn in (8, 9):
            self.map_view.set_zoom(1 if btn == 9 else -1)
        elif self.state == "map" and btn == 6:
            self.map_view.set_zoom(1)          # X: zoom in
        elif self.state == "map" and btn == 7:
            self.map_view.cycle_filter()       # Y: node type filter
        elif self.state in ("meshcore", "meshcore_detail") \
                and btn == 7:
            self.open_route(self.state)        # Y: route map
        elif self.state == "extdecoder" and btn == 7:
            self.open_ext_map()                # Y: position map
        elif self.state == "adsb" and btn == 7:
            self.open_adsb_map()               # Y: airplanes map
        elif self.state == "decoder" and btn in (8, 9):
            self.gain_idx = max(0, min(len(GAINS) - 1,
                                       self.gain_idx
                                       + (1 if btn == 9 else -1)))
            self.decoder_sel_ref = None
            self.decoder.start(GAINS[self.gain_idx])
        elif self.state in ("adsb", "meshcore", "extdecoder") \
                and btn in (8, 9):
            # L1/R1 decoder gain (restarts the decoder pipeline)
            self.gain_idx = max(0, min(len(GAINS) - 1,
                                       self.gain_idx + (1 if btn == 9 else -1)))
            if self.state == "adsb":
                self.adsb.start(GAINS[self.gain_idx])
            elif self.state == "extdecoder":
                self.ext_sel_ref = None
                self.ext_start(self.ext_id)
            else:
                self.meshcore_sel_ref = None
                self.meshcore.start(GAINS[self.gain_idx])
        elif self.state == "waterfall":
            if btn == 6:                      # X: short=step, hold=speed
                self.x_press()
            elif btn == 7:                    # Y: short = mode, hold = squelch
                self.y_press()
            elif btn == 8:                    # L1: gain -
                self.gain_idx = max(0, self.gain_idx - 1)
                self.retune()
            elif btn == 9:                    # R1: gain +
                self.gain_idx = min(len(GAINS) - 1, self.gain_idx + 1)
                self.retune()
            elif btn in (10, 11) and self.squelch_edit:
                # in squelch adjustment L2/R2 = threshold -/+
                self.adjust_squelch(-1 if btn == 10 else 1)
            elif btn in (10, 11):             # L2/R2: channel bandwidth -/+
                mode = MODES[self.mode_idx]
                if mode in BANDWIDTHS:
                    delta = -1 if btn == 10 else 1
                    self.bandwidth_idx[mode] = max(
                        0, min(len(BANDWIDTHS[mode]) - 1,
                               self.bandwidth_idx[mode] + delta))
                    self.retune()
            elif btn == 14 and 13 not in self._buttons_held:
                # SELECT: pause waterfall and sound
                # (with START = exit, handled by the loop)
                self.toggle_pause()

    _ARROWS = {pygame.K_LEFT: (-1, 0), pygame.K_RIGHT: (1, 0),
               pygame.K_UP: (0, 1), pygame.K_DOWN: (0, -1)}

    def _nav_press(self, dx, dy):
        """Direction press: action right away + repeat while held
        (poll_repeat in the loop)."""
        self._repeat_dir = (dx, dy)
        self._repeat_next = time.time() + 0.38
        self.on_nav(dx, dy)

    def _nav_release(self):
        self._repeat_dir = (0, 0)

    def poll_repeat(self):
        dx, dy = self._repeat_dir
        if not (dx or dy):
            return
        now = time.time()
        if now >= self._repeat_next:
            self._repeat_next = now + 0.09
            self.on_nav(dx, dy)

    def handle_event(self, event):
        if event.type == pygame.QUIT:
            self.running = False
        elif event.type == pygame.KEYDOWN:
            k = event.key
            if k in self._ARROWS:
                self._keys_held.add(k)
                self._nav_press(*self._ARROWS[k])
            elif k in (pygame.K_RETURN, pygame.K_z):
                self.a_press()
            elif k in (pygame.K_ESCAPE, pygame.K_x, pygame.K_b):
                self.b_press()
            elif k == pygame.K_q:
                self.on_button(6)
            elif k == pygame.K_w:
                self.y_press()
            elif k == pygame.K_a:
                self.on_button(8)
            elif k == pygame.K_s:
                self.on_button(9)
            elif k == pygame.K_COMMA:
                self.on_button(10)
            elif k == pygame.K_PERIOD:
                self.on_button(11)
            elif k == pygame.K_f:
                self.add_current_favorite()
            elif k == pygame.K_r:
                self.toggle_recording()
            elif k == pygame.K_LEFTBRACKET:
                self.adjust_squelch(-1)
            elif k == pygame.K_RIGHTBRACKET:
                self.adjust_squelch(1)
            elif k == pygame.K_DELETE:
                self.on_button(6)       # delete favorite (in menu)
        elif event.type == pygame.KEYUP:
            if event.key in (pygame.K_RETURN, pygame.K_z):
                self.a_release()
            if event.key == pygame.K_q:
                self.x_release()
            if event.key == pygame.K_w:
                self.y_release()
            if event.key in (pygame.K_ESCAPE, pygame.K_x, pygame.K_b):
                self.b_release()
            self._keys_held.discard(event.key)
            if event.key in self._ARROWS and not \
                    (self._keys_held & set(self._ARROWS)):
                self._nav_release()
        elif event.type == pygame.JOYHATMOTION:
            hx, hy = event.value
            self._hat = (hx, hy)
            if hx or hy:
                self._nav_press(hx, hy)
            else:
                self._nav_release()
        elif event.type == pygame.JOYBUTTONDOWN:
            self._buttons_held.add(event.button)
            if self.exit_combo_pressed():
                self.running = False    # SELECT+START from any screen
            else:
                self.on_button(event.button)
        elif event.type == pygame.JOYBUTTONUP:
            self._buttons_held.discard(event.button)
            if event.button == 5:
                self.a_release()
            if event.button == 6:
                self.x_release()
            if event.button == 7:
                self.y_release()
            if event.button == 4:
                self.b_release()
            if event.button == 13 and self._start_pending:
                self._start_pending = False
                if self.state in ("waterfall", "menu"):
                    self.add_current_favorite()

    def _draw_signature(self):
        """Everything visible on the waterfall/menu/help screens, as a
        comparable tuple. A full redraw costs ~19-33 ms on the Brick
        (software blits), so at 20 fps the UI burned ~2/3 of a core
        repainting identical pixels between waterfall lines and
        starved the spectrum reader via the GIL. The run loop skips
        the redraw while the signature is unchanged (plus a 250 ms
        heartbeat redraw as a safety net for timers/toasts)."""
        wf = self.waterfall
        rds = wf.rds
        return (
            self.state, wf.queued_seq, self.freq, self.mode_idx,
            self.gain_idx, self.step_idx,
            tuple(sorted(self.bandwidth_idx.items())),
            tuple(sorted(self.squelch_idx.items())),
            wf.squelch_open,
            None if wf.channel_db is None else round(wf.channel_db),
            self.zoom_idx, self.wf_floor_db, self.wf_speed_idx,
            self.marker_mode,
            self.marker_offset, self.paused, self.tuning,
            self.dongle_txt, wf.error, wf.audio_error,
            self.audio.status, self.audio.error,
            self.scanner.active, self.scanner.index,
            self.recorder.active, int(self.recorder.elapsed),
            self.fav_msg, time.time() < self.fav_msg_until,
            self.squelch_edit, self.zoom_edit, self.wf_speed_edit,
            self.menu_group, self.menu_tile_sel, self.menu_sel,
            self.contacts_sel, self.contacts_filter,
            self.contacts_recent, len(self.contacts),
            id(self.meshcore_selected()),
            self.meshcore_detail_scroll,
            round(self.map_view.lat, 5), round(self.map_view.lon, 5),
            self.map_view.zoom, self.map_view.filter_idx,
            self.map_view.detail_open,
            (self.map_view.selected or {}).get("name"),
            rds.ps, rds.rt, rds.pi, rds.pty,
            wf.sample_rate, wf.view_span, round(wf.fps),
            len(self.favorites.items),
        )

    def draw(self):
        if self.state == "waterfall":
            ui.draw_waterfall(self)
        elif self.state == "menu" and self.menu_group is None:
            ui.draw_menu_tiles(self, self.menu_tiles())
        elif self.state == "menu":
            ui.draw_menu(self, self.menu_items(),
                         self.menu_group_info())
        elif self.state == "running":
            ui.draw_running(self)
        elif self.state == "text":
            ui.draw_text(self)
        elif self.state == "spectrum":
            ui.draw_spectrum(self)
        elif self.state == "decoder":
            ui.draw_decoder(self)
        elif self.state == "adsb":
            ui.draw_adsb(self)
        elif self.state == "meshcore":
            ui.draw_meshcore(self)
        elif self.state == "extdecoder":
            ui.draw_extdecoder(self)
        elif self.state == "meshcore_detail":
            ui.draw_frame_detail(self)
        elif self.state == "map":
            ui.draw_map(self)
        elif self.state == "contacts":
            ui.draw_contacts(self)
        elif self.state == "help":
            ui.draw_help(self)
        elif self.state == "identify":
            ui.draw_identify(self)
        elif self.state == "actscan":
            ui.draw_actscan(self)
        elif self.state == "iqrecord":
            ui.draw_iqrecord(self)
        elif self.state == "rds_scan":
            ui.draw_rds_scan(self)
        elif self.state == "rds_log":
            ui.draw_rds_log(self)

    def run(self):
        atexit.register(self.cleanup)
        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                signal.signal(sig, lambda *_: setattr(self, "running", False))
            except (ValueError, OSError):
                pass
        if self.state == "waterfall":
            self.start_stream(delay=0.0)
        # starting in the tile menu: silent, dongle untouched
        # until B (waterfall) or a menu choice needs it
        clock = pygame.time.Clock()
        last_sig = None
        last_draw_at = 0.0
        try:
            while self.running:
                had_event = False
                for event in pygame.event.get():
                    had_event = True
                    self.handle_event(event)
                if self.exit_combo_pressed():
                    self.running = False
                    break
                self.poll_repeat()
                self.poll_long_press()
                if time.time() >= self._dongle_next_check:
                    self._dongle_next_check = time.time() + 2.0
                    self.dongle_ok, self.dongle_txt = dongle_status()
                    self._usb_speed = dongle_usb_speed()
                if self.state == "running":
                    self.poll_job()
                if self.state == "adsb":
                    self.adsb.poll_error()
                if self.state == "decoder":
                    self.decoder.poll_error()
                if self.state in ("meshcore", "meshcore_detail"):
                    self.meshcore.poll_error()
                if self.state == "extdecoder":
                    self.ext_info()["decoder"].poll_error()
                self.poll_scanner()
                self.poll_rds_scan()
                self.poll_passive_rds()
                if self.state == "iqrecord":
                    msg = self.iqrec.poll()
                    if msg:
                        self.toast(msg)
                        self.state = "menu"
                if self.state == "waterfall" and not self.tuning \
                        and not self.paused:
                    if self.unified or MODES[self.mode_idx] == "off":
                        self.waterfall.poll_error()
                    else:
                        self.audio.poll_error()
                # 20 Hz input/poll loop, but only repaint when
                # something visible changed (new waterfall line,
                # tuning, overlay...) or every 250 ms as a heartbeat.
                # Streaming screens (decoder/ADS-B/job) always draw.
                now = time.time()
                if self.state in ("waterfall", "menu", "help",
                                  "contacts", "map",
                                  "meshcore_detail") \
                        and not had_event:
                    sig = self._draw_signature()
                    if sig == last_sig and now - last_draw_at < 0.25:
                        clock.tick(20)
                        continue
                    last_sig = sig
                else:
                    last_sig = None
                self.draw()
                last_draw_at = now
                clock.tick(20)      # waterfall ~8 lines/s, 20 fps is enough
        finally:
            self.cleanup()
            pygame.quit()
