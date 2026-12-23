# -*- coding: utf-8 -*-
"""BrickSDR — selftest over SSH (BRICKSDR_SELFTEST=1).

Checks on real samples: waterfall on several bands, WFM
waterfall+sound from a single IQ stream (lines + PCM peak +
aplay/PipeWire + CPU), L2/R2 bandwidth adjustment, D-pad tuning
in audio mode, the B marker, and the Y mode cycle. Draws on a
pygame surface; does not take over the live screen.
"""
import os
import subprocess
import time

import pygame

from . import ui
from .config import (BIN_DIR, MODES, STEPS, fmt_bandwidth, fmt_freq,
                     tool_env)
from .presets import menu_items


def _draw_for(app, seconds):
    t0 = time.time()
    while time.time() - t0 < seconds:
        app.waterfall.poll_error()
        ui.draw_waterfall(app)
        time.sleep(0.05)
    return time.time() - t0


def _cpu_ticks(pids):
    total = 0
    for pid in pids:
        if not pid:
            continue
        try:
            with open("/proc/%d/stat" % pid) as f:
                fields = f.read().rsplit(") ", 1)[1].split()
            total += int(fields[11]) + int(fields[12])  # utime+stime
        except (OSError, IndexError, ValueError):
            pass
    return total


def _stream_pids(app):
    helper = app.waterfall.helper
    pids = [os.getpid()]
    for proc in (helper.rtl_proc, helper.helper_proc, helper.aplay_proc):
        if proc is not None:
            pids.append(proc.pid)
    return pids


def _pactl_sink_inputs():
    try:
        r = subprocess.run(["pactl", "list", "short", "sink-inputs"],
                           capture_output=True, text=True, timeout=5,
                           env=tool_env())
        lines = [ln for ln in r.stdout.splitlines() if ln.strip()]
        return len(lines), "; ".join(lines[:2])
    except Exception as e:
        return -1, str(e)


def run_selftest(app):
    print("selftest: dongle:", app.dongle_txt, "unified:", app.unified)
    app.state = "waterfall"
    ui.draw_waterfall(app)          # creates the waterfall surface

    for name, freq in [("fm", 98_000_000), ("433", 433_920_000),
                       ("meshcore", 869_618_000)]:
        app.freq = freq
        app.mode_idx = MODES.index("off")
        app.gain_idx = 22
        app.waterfall.lines = 0
        app.waterfall._times = []
        app.start_stream(delay=0.0)
        app.wait_stream()
        elapsed = _draw_for(app, 5)
        lines = app.waterfall.lines
        app.stop_stream()
        ui.draw_waterfall(app)
        path = "/tmp/bricksdr-selftest-waterfall-%s.png" % name
        pygame.image.save(app.screen, path)
        print("selftest: waterfall %s %s: %d lines, %.1f lines/s, "
              "noise %.1f dB, error=%r -> %s"
              % (name, fmt_freq(freq), lines, lines / elapsed,
                 app.waterfall.noise_db or 0, app.waterfall.error, path))

    # FM Radio preset: WFM + waterfall from a single IQ stream right away
    app.start_job([i for i in menu_items() if i["title"].startswith(("Radio FM", "FM Radio"))][0])
    app.wait_stream()
    app.waterfall.lines = 0
    pids = _stream_pids(app)
    cpu0 = _cpu_ticks(pids)
    elapsed = _draw_for(app, 5)
    cpu_pct = (_cpu_ticks(pids) - cpu0) / float(os.sysconf("SC_CLK_TCK")) \
        / elapsed * 100.0
    helper = app.waterfall.helper
    helper_alive = helper.helper_proc is not None and \
        helper.helper_proc.poll() is None
    aplay_alive = helper.aplay_proc is not None and \
        helper.aplay_proc.poll() is None
    sink_count, sink_detail = _pactl_sink_inputs()
    spec = app.waterfall.spec_line or [0]
    print("selftest: FM Radio preset: mode=%s bandwidth=%s, %d lines/%.0f s "
          "(%.1f/s), spectrum peak %.1f dB, PCM peak %d/32767, "
          "helper=%s aplay=%s sink-inputs=%d (%s), app+children CPU "
          "%.0f%% of one core, error=%r audio_error=%r"
          % (MODES[app.mode_idx], fmt_bandwidth(app.current_bandwidth()),
             app.waterfall.lines, elapsed, app.waterfall.lines / elapsed,
             max(spec), app.waterfall.audio_peak_max, helper_alive,
             aplay_alive, sink_count, sink_detail, cpu_pct,
             app.waterfall.error, app.waterfall.audio_error))
    pygame.image.save(app.screen, "/tmp/bricksdr-selftest-audio.png")
    pygame.image.save(app.screen, "/tmp/bricksdr-selftest-fm-preset.png")

    # RDS on a real station: 100.7 WFM, PS/RT from the C helper
    app.freq = 100_700_000
    app.mode_idx = MODES.index("WFM")
    app.start_stream(delay=0.0)
    app.wait_stream()
    _draw_for(app, 10)
    rds = app.waterfall.rds
    print("selftest: RDS 100.7: PS=%r PI=%s PTY=%s RT=%r sync=%s "
          "groups=%d errors=%d"
          % (rds.ps, rds.pi, rds.pty_name, rds.rt, rds.sync,
             rds.groups, rds.errors))
    pygame.image.save(app.screen, "/tmp/bricksdr-selftest-rds.png")

    # bandwidth adjustment: R2 200 -> 240 kHz, L2 back; the helper filter
    # gets the new width when the stream restarts (debounce)
    app.on_button(11)
    app.wait_stream()
    lines0 = app.waterfall.lines
    _draw_for(app, 3)
    print("selftest: bandwidth R2: %s (helper %s), +%d lines/3 s, "
          "PCM peak %d, error=%r"
          % (fmt_bandwidth(app.current_bandwidth()),
             fmt_bandwidth(app.waterfall.bandwidth),
             app.waterfall.lines - lines0, app.waterfall.audio_peak_max,
             app.waterfall.error))
    pygame.image.save(app.screen, "/tmp/bricksdr-selftest-bandwidth.png")
    app.on_button(10)
    app.wait_stream()
    print("selftest: bandwidth L2 back: %s"
          % fmt_bandwidth(app.current_bandwidth()))

    # fast D-pad tuning in WFM mode: 43 up/down presses
    # (changing the underlined digit), UI without blocking
    app.freq = 98_000_000
    app.step_idx = STEPS.index(100_000)
    app.start_stream(delay=0.0)
    app.wait_stream()
    t0 = time.time()
    worst = 0.0
    for _ in range(30):
        tp = time.time()
        app.on_nav(0, 1)
        worst = max(worst, time.time() - tp)
        ui.draw_waterfall(app)
    for _ in range(13):
        app.on_nav(0, -1)
    print("selftest: tuning 43x D-pad in %.2f s, worst press "
          "%.0f ms, freq=%.1f MHz, mode=%s"
          % (time.time() - t0, worst * 1000, app.freq / 1e6,
             MODES[app.mode_idx]))
    app.wait_stream()
    lines0 = app.waterfall.lines
    _draw_for(app, 4)
    print("selftest: after tuning to %.1f MHz: +%d lines/4 s, "
          "PCM peak %d, error=%r"
          % (app.freq / 1e6, app.waterfall.lines - lines0,
             app.waterfall.audio_peak_max, app.waterfall.error))
    pygame.image.save(app.screen, "/tmp/bricksdr-selftest-fm-tuning.png")

    # marker: B enters, D-pad moves the line (freq stays), B accepts
    freq0 = app.freq
    app.on_back()
    for _ in range(3):
        app.on_nav(1, 0)
    ui.draw_waterfall(app)
    pygame.image.save(app.screen, "/tmp/bricksdr-selftest-marker.png")
    print("selftest: marker: active=%s freq=%.1f MHz marker=%.1f MHz "
          "(offset %+d Hz)"
          % (app.marker_mode, app.freq / 1e6, app.marker_freq() / 1e6,
             app.marker_offset))
    app.on_back()
    app.wait_stream()
    lines0 = app.waterfall.lines
    _draw_for(app, 3)
    print("selftest: marker accept: freq %.1f -> %.1f MHz, "
          "marker=%s, +%d lines/3 s, error=%r"
          % (freq0 / 1e6, app.freq / 1e6, app.marker_mode,
             app.waterfall.lines - lines0, app.waterfall.error))

    # Y cycle: WFM -> NFM -> AM -> off -> WFM; waterfall runs in each
    for _ in range(4):
        app.on_button(7)                # Y press...
        app.y_release()                 # ...short release cycles mode
        app.wait_stream()
        lines0 = app.waterfall.lines
        _draw_for(app, 2)
        mode = MODES[app.mode_idx]
        bw = fmt_bandwidth(app.current_bandwidth(mode)) \
            if mode != "off" else "-"
        print("selftest: Y mode=%s bandwidth=%s: +%d lines/2 s, "
              "PCM peak %d, error=%r audio_error=%r"
              % (mode, bw, app.waterfall.lines - lines0,
                 app.waterfall.audio_peak_max, app.waterfall.error,
                 app.waterfall.audio_error))

    # SELECT pause in WFM: waterfall AND sound stop (stream processes
    # killed, no new lines/PCM), tuning while paused does not restart
    # audio, SELECT again resumes both
    _draw_for(app, 1)
    app.on_button(14)                   # SELECT alone = pause
    helper = app.waterfall.helper
    procs_dead = helper.rtl_proc is None and helper.helper_proc is None \
        and helper.aplay_proc is None and app.audio.fm_proc is None \
        and app.audio.ff_proc is None
    lines0 = app.waterfall.lines
    peak0 = app.waterfall.audio_peak_max
    freq0 = app.freq
    app.on_nav(0, 1)                    # tuning while paused: screen only
    _draw_for(app, 2)
    pause_ok = app.paused and app.waterfall.paused and procs_dead \
        and app.waterfall.lines == lines0 \
        and app.waterfall.audio_peak_max == peak0 \
        and app.freq != freq0 and helper.helper_proc is None
    print("selftest: SELECT pause in WFM: paused=%s processes_killed=%s "
          "lines +%d/2 s PCM peak %d->%d freq %.1f->%.1f MHz -> %s"
          % (app.paused, procs_dead, app.waterfall.lines - lines0,
             peak0, app.waterfall.audio_peak_max, freq0 / 1e6,
             app.freq / 1e6, "OK" if pause_ok else "FAIL"))
    pygame.image.save(app.screen, "/tmp/bricksdr-selftest-pause.png")
    app.on_button(14)                   # SELECT alone = resume
    app.wait_stream()
    lines0 = app.waterfall.lines
    _draw_for(app, 3)
    helper_alive = helper.helper_proc is not None and \
        helper.helper_proc.poll() is None
    aplay_alive = helper.aplay_proc is not None and \
        helper.aplay_proc.poll() is None
    resume_ok = not app.paused and app.waterfall.lines > lines0 \
        and app.waterfall.audio_peak_max > 0 and helper_alive \
        and aplay_alive and not app.waterfall.error
    print("selftest: SELECT resume: paused=%s +%d lines/3 s "
          "PCM peak %d helper=%s aplay=%s error=%r -> %s"
          % (app.paused, app.waterfall.lines - lines0,
             app.waterfall.audio_peak_max, helper_alive, aplay_alive,
             app.waterfall.error, "OK" if resume_ok else "FAIL"))
    app.stop_stream()

    # digit like in SDR#: left/right moves the underline to the digit
    # on the left/right (step x10//10), up/down changes the value
    # of the underlined digit, X cycles; marker and menu unchanged.
    # retune replaced with a no-op — logic-only test, no dongle.
    from .config import fmt_step
    app.state = "waterfall"
    app.marker_mode = False
    app.retune = lambda delay=0.4: None
    app.freq = 99_600_000
    app.step_idx = STEPS.index(100_000)
    app.on_nav(0, 1)                       # up: 99.6 -> 99.7 (100 kHz digit)
    ok1 = app.freq == 99_700_000
    app.on_nav(-1, 0)                      # left: underline on 1 MHz
    ok2 = STEPS[app.step_idx] == 1_000_000 and app.freq == 99_700_000
    app.on_nav(0, 1)                       # up: carry 99.7 -> 100.7
    ok3 = app.freq == 100_700_000
    app.on_nav(1, 0)
    app.on_nav(1, 0)                       # right x2: underline on 10 kHz
    ok4 = STEPS[app.step_idx] == 10_000
    app.on_nav(0, -1)                      # down: 100.70 -> 100.69
    ok5 = app.freq == 100_690_000
    for _ in range(12):
        app.on_nav(-1, 0)                  # left: 100 MHz ceiling, no wraparound
    ok6 = STEPS[app.step_idx] == 100_000_000
    ui.draw_waterfall(app)
    pygame.image.save(app.screen, "/tmp/bricksdr-selftest-digit.png")
    for _ in range(12):
        app.on_nav(1, 0)                   # right: 1 Hz floor
    ok7 = STEPS[app.step_idx] == 1
    app.on_button(6)                       # X: 1 Hz -> 10 Hz, underline follows
    ok8 = STEPS[app.step_idx] == 10
    # marker: up moves the line by 10 steps, digit/step unchanged
    app.step_idx = STEPS.index(10_000)
    app.freq = 99_600_000
    app.on_back()
    app.on_nav(0, 1)
    ok9 = (app.marker_offset == 100_000
           and STEPS[app.step_idx] == 10_000 and app.freq == 99_600_000)
    app.marker_mode = False
    app.marker_offset = 0
    # tile menu: D-pad moves over tiles, A opens the group list;
    # in the group up/down navigates, step unchanged
    app.open_menu()
    app.menu_tile_sel = 0
    app.on_nav(1, 0)                       # right: Bands
    app.on_nav(0, -1)                      # down: Tools
    ok_tiles = app.menu_tile_sel == 4
    app.on_nav(0, 1)                       # up: Bands again
    app.on_action()                        # A: open Bands group
    app.menu_sel = 0
    app.on_nav(0, -1)
    ok10 = ok_tiles and app.menu_group == "bands" \
        and app.menu_sel == 1 and STEPS[app.step_idx] == 10_000
    app.on_back()                          # B: group -> tiles
    ok10 = ok10 and app.state == "menu" and app.menu_group is None
    del app.retune
    print("selftest: SDR# digit: up=%s left=%s carry=%s "
          "right=%s down=%s ceiling100M=%s floor1Hz=%s X=%s marker=%s "
          "menu=%s (step now %s) -> /tmp/bricksdr-selftest-digit.png"
          % (ok1, ok2, ok3, ok4, ok5, ok6, ok7, ok8, ok9, ok10,
             fmt_step(STEPS[app.step_idx])))

    # favorites (Frequency Manager): seed, add, dedupe, delete,
    # JSON save/load, menu selection, X deletes. Temporary file —
    # the selftest does not touch the user's real list.
    from .favorites import Favorites
    fav_path = "/tmp/bricksdr-selftest-favorites.json"
    if os.path.exists(fav_path):
        os.remove(fav_path)
    favs = Favorites(fav_path)             # no file -> seed
    ok_seed = len(favs.items) == 6
    st, _e = favs.add(145_500_000, "NFM", 12_500, 38.6)
    ok_add = st == "added" and len(favs.items) == 7
    st, e = favs.add(145_500_000, "NFM", 16_000, 40.2)
    ok_dup = st == "updated" and len(favs.items) == 7 \
        and e["bandwidth"] == 16_000 and e["gain"] == 40.2
    ok_reload = len(Favorites(fav_path).items) == 7
    real_favs = app.favorites
    app.favorites = favs
    app.state = "waterfall"
    app.freq, app.mode_idx, app.gain_idx = 101_100_000, MODES.index("WFM"), 22
    app._buttons_held = {13}
    app.on_button(13)                      # START press (pending)
    app._buttons_held = set()
    app.handle_event(pygame.event.Event(pygame.JOYBUTTONUP,
                                        {"button": 13}))
    # START adds on release (SELECT+START exits instead)
    ok_start = favs.contains(101_100_000, "WFM") \
        and "Added" in app.fav_msg
    app.open_menu_group("favorites")
    app.menu_sel = 0                       # first favorite
    ui.draw_menu(app, app.menu_items(), app.menu_group_info())
    pygame.image.save(app.screen, "/tmp/bricksdr-selftest-favorites.png")
    # group navigation wraps inside Favorites only
    items = app.menu_items()
    app.menu_sel = len(favs.items) - 1     # last favorite
    app.on_nav(0, -1)
    ok_skip = app.menu_items()[app.menu_sel]["kind"] == "fav_add"
    app.on_nav(0, -1)
    ok_skip = ok_skip and \
        app.menu_items()[app.menu_sel]["kind"] == "favorite"
    # selecting a favorite from the menu: freq + mode + bandwidth + gain
    pmr = [i for i, it in enumerate(app.menu_items())
           if it["kind"] == "favorite" and it["freq"] == 446_006_250][0]
    app.menu_sel = pmr
    real_start = app.start_stream
    app.start_stream = lambda delay=0.4: None
    app.on_action()
    ok_apply = (app.state == "waterfall" and app.freq == 446_006_250
                and MODES[app.mode_idx] == "NFM"
                and app.current_bandwidth("NFM") == 12_500
                and app.gain_idx == 22)
    del app.start_stream
    # X in Favorites deletes the selected favorite and saves the file
    app.open_menu_group("favorites")
    target = [i for i, it in enumerate(app.menu_items())
              if it["kind"] == "favorite" and it["freq"] == 101_100_000][0]
    app.menu_sel = target
    before = len(favs.items)
    app.on_button(6)
    ok_del = len(favs.items) == before - 1 \
        and not favs.contains(101_100_000, "WFM") \
        and len(Favorites(fav_path).items) == before - 1
    app.favorites = real_favs
    print("selftest: favorites: seed=%s add=%s dedupe=%s reload=%s "
          "START=%s headers=%s select=%s X-deletes=%s (%d entries) "
          "-> /tmp/bricksdr-selftest-favorites.png"
          % (ok_seed, ok_add, ok_dup, ok_reload, ok_start, ok_skip,
             ok_apply, ok_del, len(favs.items)))

    # favorites scanner + RDS (state) + ADS-B (vectors): no dongle
    from .adsb import AircraftStore, decode_message
    app.favorites = favs
    app.state = "menu"
    real_start = app.start_stream
    app.start_stream = lambda delay=0.4: None
    app.start_job({"kind": "scanner"})
    ok_scan_start = app.scanner.active and app.state == "waterfall" \
        and app.freq == favs.items[0]["freq"]
    # silence: hops after 1.5 s; signal: holds while active,
    # resumes after 2.5 s of silence
    app.waterfall.spec_line = [0.0] * 512
    app.waterfall.noise_db = 0.0
    app.waterfall.last_line_at = time.time()
    app.scanner.hop_at = time.time() - 2.0
    app.poll_scanner()
    ok_scan_skip = app.scanner.index == 1
    app.waterfall.spec_line[256] = 30.0     # signal in the middle of the band
    app.waterfall.last_line_at = time.time()
    app.poll_scanner()
    ok_scan_sig = app.scanner.signal_seen and app.scanner.index == 1
    app.scanner.hop_at = time.time() - 7.0
    app.waterfall.last_line_at = time.time()
    app.poll_scanner()
    ok_scan_hold = app.scanner.index == 1 and app.scanner.holding
    app.waterfall.spec_line[256] = 0.0      # signal ends
    app.scanner.last_signal_at = time.time() - 3.0
    app.waterfall.last_line_at = time.time()
    app.poll_scanner()
    ok_scan_dwell = ok_scan_hold and app.scanner.index == 2
    app.on_nav(1, 0)                        # manually next
    ok_scan_next = app.scanner.index == 3
    app.on_nav(-1, 0)                       # manually previous
    ok_scan_prev = app.scanner.index == 2
    ui.draw_waterfall(app)
    pygame.image.save(app.screen, "/tmp/bricksdr-selftest-scanner.png")
    app.on_back()                           # B stops on current
    ok_scan_stop = not app.scanner.active and app.state == "waterfall"
    del app.start_stream
    app.favorites = real_favs
    print("selftest: scanner: start=%s silence-skip=%s signal=%s dwell=%s "
          "next=%s prev=%s B-stop=%s -> /tmp/bricksdr-selftest-scanner.png"
          % (ok_scan_start, ok_scan_skip, ok_scan_sig, ok_scan_dwell,
             ok_scan_next, ok_scan_prev, ok_scan_stop))

    # RDS: BRD1 record parsing + station name drawing
    app.state = "waterfall"
    app.freq = 100_700_000
    app.mode_idx = MODES.index("WFM")
    app.waterfall.rds.clear(app.freq)
    app.waterfall.rds.feed(
        b"PS=GORZOW  ;PI=32C4;PTY=9;RT=BrickSDR RDS test;SYNC=1;"
        b"GRP=42;ERR=3")
    ok_rds = app.waterfall.rds.ps == "GORZOW" \
        and app.waterfall.rds.rt == "BrickSDR RDS test"
    ui.draw_waterfall(app)
    pygame.image.save(app.screen, "/tmp/bricksdr-selftest-rds-state.png")
    app.waterfall.rds.clear(app.freq)
    print("selftest: RDS state: parsing=%s -> "
          "/tmp/bricksdr-selftest-rds-state.png" % ok_rds)

    # ADS-B: known Mode S vectors (callsign/CPR position/speed/CRC)
    store = AircraftStore()
    store.feed("8D4840D6202CC371C32CE0576098", now=1000)
    store.feed("8D40621D58C382D690C8AC2863A7", now=1000)
    ac = store.feed("8D40621D58C386435CC412692AD6", now=1001)
    ok_adsb_pos = ac is not None and abs(ac["lat"] - 52.26578) < 0.001 \
        and abs(ac["lon"] - 3.93891) < 0.001 and ac["alt_ft"] == 38000
    ac = store.feed("8D485020994409940838175B284F", now=1002)
    ok_adsb_vel = ac["speed_kt"] == 159 and ac["heading"] == 183
    ok_adsb_crc = decode_message(
        "8D4840D6202CC371C32CE0576099") is None
    app.adsb.store = store
    app.adsb.started_at = time.time() - 65
    app.adsb.error = ""
    for plane in store.aircraft.values():
        plane["last"] = time.time()
    app.state = "adsb"
    ui.draw_adsb(app)
    pygame.image.save(app.screen, "/tmp/bricksdr-selftest-adsb.png")
    print("selftest: ADS-B vectors: position=%s speed=%s crc=%s "
          "aircraft=%d -> /tmp/bricksdr-selftest-adsb.png"
          % (ok_adsb_pos, ok_adsb_vel, ok_adsb_crc, len(store.aircraft)))

    # B never exits; A cancels the marker; SELECT+START exits
    app.state = "waterfall"
    app.running = True
    app.on_back()
    print("selftest: B marker: running=%s marker=%s (should be True/True)"
          % (app.running, app.marker_mode))
    app.on_action()
    print("selftest: A cancels marker: state=%s marker=%s"
          % (app.state, app.marker_mode))
    app.on_back()
    app.wait_stream()
    app.stop_stream()
    app._buttons_held = {13, 14}
    print("selftest: SEL+START combo=%s (should be True)"
          % app.exit_combo_pressed())
    app._buttons_held = set()

    # dongle test via an app job: hard 5 s timeout + group kill
    test_item = [i for i in menu_items() if i["kind"] == "test"][0]
    app.start_job(test_item)
    t0 = time.time()
    while app.state == "running" and time.time() - t0 < 9:
        app.poll_job()
        ui.draw_running(app)
        time.sleep(0.05)
    print("selftest: dongle test: state=%s after %.1f s, proc=%s, lines=%d"
          % (app.state, time.time() - t0, app.proc, len(app.text_lines)))
    ui.draw_text(app)
    pygame.image.save(app.screen, "/tmp/bricksdr-selftest-test.png")

    # busy-dongle error screen (simulated) — not blank
    app.state = "waterfall"
    app.mode_idx = MODES.index("off")
    app.waterfall.error = ("rtl_sdr exited (code 1). The dongle may be "
                           "in use by another process. usb_claim_interface "
                           "error -6")
    ui.draw_waterfall(app)
    pygame.image.save(app.screen, "/tmp/bricksdr-selftest-error.png")
    app.waterfall.error = ""
    print("selftest: error screen -> /tmp/bricksdr-selftest-error.png")

    app.open_menu()
    ui.draw_menu_tiles(app, app.menu_tiles())
    pygame.image.save(app.screen, "/tmp/bricksdr-selftest-menu.png")
    print("selftest: tile menu -> /tmp/bricksdr-selftest-menu.png")

    app.decoder.started_at = time.time() - 42
    app.decoder.count = 3
    app.decoder.frames = [
        ("15:30:01", "Bresser-6in1",
         "id=12345  temperature_C=21.4  humidity=48  wind_avg_km_h=3.2"),
        ("15:30:04", "Generic-Remote",
         "id=9876  cmd=10  tristate=010101010101"),
        ("15:30:19", "Fineoffset-WH2",
         "id=55  temperature_C=19.8  humidity=61"),
    ]
    app.state = "decoder"
    ui.draw_decoder(app)
    pygame.image.save(app.screen, "/tmp/bricksdr-selftest-decoder.png")
    print("selftest: decoder -> /tmp/bricksdr-selftest-decoder.png")

    # MeshCore decoder: packet metadata parsing (advert name,
    # flood path with 2-byte hashes, encrypted REQ) + frame list
    # screen.  The DSP itself is verified by feeding synthetic and
    # recorded IQ to bin/bricksdr_meshcore (CRC-ok frames).
    import json as _mc_json
    import struct as _mc_struct
    from .contacts import ContactBook as _ContactBook
    from .meshcore import parse_packet as _mc_parse
    # synthetic contact book: own companion by key prefix only,
    # a room, a repeater with position (also the distance origin)
    with open("/tmp/bricksdr-selftest-contacts.json", "w") as _f:
        _mc_json.dump({
            "origin": {"name": "FG-ZAW01-RPT", "lat": 52.7234,
                       "lon": 15.2451},
            "contacts": [
                {"name": "Leszy", "type": 1, "key": "7383deda",
                 "lat": None, "lon": None, "last_advert": 0},
                {"name": "gorzow", "type": 3,
                 "key": "99cbab78" + "00" * 28,
                 "lat": 52.7225, "lon": 15.2429,
                 "last_advert": 1766400000},
                {"name": "FG-ZAW01-RPT", "type": 2,
                 "key": "839ab2a4" + "11" * 28,
                 "lat": 52.7234, "lon": 15.2451,
                 "last_advert": 1766400000},
                {"name": "kawak", "type": 1,
                 "key": "721972b4" + "22" * 28,
                 "lat": None, "lon": None,
                 "last_advert": 1766400000},
            ]}, _f)
    app.contacts = _ContactBook("/tmp/bricksdr-selftest-contacts.json")
    app.meshcore.contacts = app.contacts
    _adv_payload = (bytes(range(32)) +
                    _mc_struct.pack("<I", 1766400000) + bytes(64) +
                    bytes([0x82]) + b"FG-ZAW01-RPT")
    _adv = _mc_parse(bytes([0x11, 0x80]) + _adv_payload, app.contacts)
    _req = _mc_parse(bytes.fromhex(
        "0145860d2021ee8cc528839a"
        "b9559b54931915a87baed9a88371f68c0cdf60cd"), app.contacts)
    # ANON_REQ DIRECT: dest 0x99 (gorzow room), sender key Leszy
    _anon = _mc_parse(
        bytes([0x1E, 0x00, 0x99]) +
        bytes.fromhex("7383deda8bb4" + "33" * 26) + bytes(32),
        app.contacts)
    ok_mc_parse = ("FG-ZAW01-RPT" in _adv["title"] and
                   _adv["type"] == "ADVERT" and _adv["hops"] == 0 and
                   _req["type"] == "REQ" and _req["hops"] == 5 and
                   _req["hash_size"] == 2 and len(_req["path"]) == 5 and
                   "FG-ZAW01-RPT" in _req["path_labels"] and
                   _anon["type"] == "ANON_REQ" and
                   _anon["sender_label"] == "Leszy" and
                   _anon["dest_label"] == "gorzow")
    app.meshcore.started_at = time.time() - 65
    app.meshcore.count = 2
    app.meshcore.crc_fail = 1
    app.meshcore.preambles = 3
    app.meshcore.error = ""
    _anon_hex = (bytes([0x1E, 0x00, 0x99]) +
                 bytes.fromhex("7383deda8bb4" + "33" * 26) +
                 bytes(32)).hex()
    app.meshcore.frames = [
        dict(_adv, when="19:40:01", crc_ok=True, len=115,
             snr_db=17.7, level_dbfs=-22.7, cfo_hz=870,
             hex=(bytes([0x11, 0x80]) + _adv_payload).hex()),
        dict(_req, when="19:40:22", crc_ok=True, len=32,
             snr_db=18.8, level_dbfs=-31.0, cfo_hz=675,
             hex="0145860d2021ee8cc528839a"
                 "b9559b54931915a87baed9a88371f68c0cdf60cd"),
        dict(_anon, when="19:45:09", crc_ok=True, len=69,
             snr_db=16.5, level_dbfs=0.0, cfo_hz=877,
             hex=_anon_hex),
    ]
    app.state = "meshcore"
    ui.draw_meshcore(app)
    pygame.image.save(app.screen, "/tmp/bricksdr-selftest-meshcore.png")
    print("selftest: meshcore parse=%s frames=%d "
          "-> /tmp/bricksdr-selftest-meshcore.png"
          % (ok_mc_parse, len(app.meshcore.frames)))
    # frame details: D-pad selects an older frame, short A opens
    # details (candidates/path/metrics/hex), D-pad scrolls, B back;
    # hold A opens contacts over the live decoder
    app.on_nav(0, -1)                      # down: older frame (REQ)
    ok_detail = app.meshcore_selected()["type"] == "REQ"
    app.a_press(now=1000.0)
    app.a_release(now=1000.1)              # short A: details
    ok_detail = ok_detail and app.state == "meshcore_detail" and \
        app.meshcore_detail_frame["type"] == "REQ" and \
        app.meshcore_detail_frame["airtime_ms"] > 100
    app.on_nav(0, -1)                      # scroll down
    ok_detail = ok_detail and app.meshcore_detail_scroll > 0
    ui.draw_frame_detail(app)
    pygame.image.save(app.screen,
                      "/tmp/bricksdr-selftest-frame-detail.png")
    app.on_back()
    ok_detail = ok_detail and app.state == "meshcore"
    app.on_nav(0, 1)                       # up: back to newest
    ok_detail = ok_detail and \
        app.meshcore_selected()["type"] == "ANON_REQ"
    print("selftest: frame detail=%s "
          "-> /tmp/bricksdr-selftest-frame-detail.png" % ok_detail)
    # contacts screen: hold A from the decoder, filter + scroll +
    # sort, B back to the decoder
    app.a_press(now=2000.0)
    app.poll_long_press(now=2000.7)        # hold A: contacts
    app.a_release(now=2000.8)
    ok_contacts = app.state == "contacts" and \
        app.contacts_return == "meshcore" and len(app.contacts) == 4
    app.on_nav(1, 0)                       # filter: companion
    ok_contacts = ok_contacts and \
        len(app.contacts_visible()) == 2
    app.on_nav(0, -1)                      # select next
    app.on_button(6)                       # X: recent first
    ok_contacts = ok_contacts and app.contacts_recent
    ui.draw_contacts(app)
    pygame.image.save(app.screen, "/tmp/bricksdr-selftest-contacts.png")
    app.on_back()
    ok_contacts = ok_contacts and app.state == "meshcore"
    print("selftest: contacts=%s -> /tmp/bricksdr-selftest-contacts.png"
          % ok_contacts)
    # offline map: synthetic tiles on disk, repeater points by
    # default, pan/zoom/filter, A nearest details, B closes/back
    import os as _os
    from .mapview import latlon_to_world as _ll2w
    _tile_root = "/tmp/bricksdr-selftest-maps"
    for _z in (10, 11, 12):
        _wx, _wy = _ll2w(52.7234, 15.2451, _z)
        for _dx in (-1, 0, 1):
            for _dy in (-1, 0, 1):
                _tx, _ty = int(_wx // 256) + _dx, int(_wy // 256) + _dy
                _dir = _os.path.join(_tile_root, str(_z), str(_tx))
                _os.makedirs(_dir, exist_ok=True)
                _surf = pygame.Surface((256, 256))
                _surf.fill((232, 238, 220))
                pygame.draw.line(_surf, (180, 190, 170),
                                 (0, 128), (256, 128), 6)
                pygame.draw.line(_surf, (170, 200, 230),
                                 (0, 200), (256, 160), 10)
                pygame.image.save(
                    _surf, _os.path.join(_dir, "%d.png" % _ty))
    app.map_view.tiles.root = _tile_root
    app.map_view.tiles._cache.clear()
    app.map_view.tiles._missing.clear()
    app.open_map("menu")
    ok_map = app.state == "map" and app.map_view.zoom == 11 and \
        len(app.map_view.points()) == 1 and \
        app.map_view.selected["name"] == "FG-ZAW01-RPT"
    app.on_nav(1, 0)                       # pan east
    app.on_button(9)                       # R1: zoom in
    ok_map = ok_map and app.map_view.zoom == 12
    app.on_button(7)                       # Y: filter All
    ok_map = ok_map and len(app.map_view.points()) == 2
    app.on_action()                        # A: nearest details
    ok_map = ok_map and app.map_view.detail_open
    ui.draw_map(app)
    pygame.image.save(app.screen, "/tmp/bricksdr-selftest-map.png")
    app.on_back()                          # B: close details
    ok_map = ok_map and not app.map_view.detail_open and \
        app.state == "map"
    app.on_back()                          # B: back to MeshCore group
    ok_map = ok_map and app.state == "menu" \
        and app.menu_group == "meshcore"
    print("selftest: map=%s -> /tmp/bricksdr-selftest-map.png"
          % ok_map)

    # frame route + frame log: REQ via two relays resolves to a
    # sender > relay > relay > dest > home polyline with
    # distances; every frame appends to the daily JSONL log
    # (flush per frame) and advert positions come back as a trail
    import shutil as _shutil
    from .framelog import FrameLogger as _FrameLogger
    from .framelog import recent_log_lines as _recent_log
    from .route import build_route as _build_route
    with open("/tmp/bricksdr-selftest-route-contacts.json", "w") as _f:
        _mc_json.dump({
            "origin": {"name": "FG-ZAW01-RPT", "lat": 52.7234,
                       "lon": 15.2451},
            "contacts": [
                {"name": "sender-node", "type": 1,
                 "key": "dd" + "00" * 31, "lat": 52.76,
                 "lon": 15.20, "last_advert": 1766400000},
                {"name": "relay-a", "type": 2,
                 "key": "aaaa" + "00" * 30, "lat": 52.745,
                 "lon": 15.22, "last_advert": 1766400000},
                {"name": "relay-b", "type": 2,
                 "key": "bbbb" + "00" * 30, "lat": 52.73,
                 "lon": 15.24, "last_advert": 1766400000},
                {"name": "dest-node", "type": 1,
                 "key": "cc" + "00" * 31, "lat": 52.72,
                 "lon": 15.25, "last_advert": 1766400000},
            ]}, _f)
    _rbook = _ContactBook("/tmp/bricksdr-selftest-route-contacts.json")
    _pkt = bytes([0x01, 0x42]) + bytes.fromhex("aaaabbbb") + \
        bytes([0xCC, 0xDD]) + bytes(20)
    _rframe = _mc_parse(_pkt, _rbook)
    _rframe.update(when="20:10:00", crc_ok=True, len=len(_pkt),
                   snr_db=12.0, level_dbfs=-30.0, cfo_hz=500,
                   hex=_pkt.hex())
    _route = _build_route(_rframe, _rbook,
                          log_dir="/tmp/bricksdr-selftest-logs")
    ok_route = ([p["role"] for p in _route["points"]] ==
                ["sender", "relay", "relay", "dest", "receiver"]
                and len(_route["segments"]) == 4
                and _route["total_km"] > 5
                and not _route["missing"])
    _shutil.rmtree("/tmp/bricksdr-selftest-logs",
                   ignore_errors=True)
    _logger = _FrameLogger("/tmp/bricksdr-selftest-logs")
    _logger.start()
    _adv_frame = dict(_rframe, type="ADVERT",
                      advert={"pubkey": "dd" + "00" * 31,
                              "name": "sender-node",
                              "node_type": "companion",
                              "lat": 52.75, "lon": 15.21},
                      sender_key="dd" + "00" * 31)
    ok_log = (_logger.log(_rframe, _rbook)
              and _logger.log(_adv_frame, _rbook)
              and _logger.count == 2)
    _logger.close()
    with open(_logger.path, encoding="utf-8") as _f:
        _recs = [_mc_json.loads(ln) for ln in _f if ln.strip()]
    ok_log = ok_log and len(_recs) == 2 and \
        _recs[0]["path_labels"] == ["relay-a", "relay-b"] and \
        _recs[0]["sender"]["candidates"][0]["name"] == \
        "sender-node" and _recs[0]["payload_hex"] and \
        _recs[1]["advert"]["lat"] == 52.75 and \
        len(_recent_log("/tmp/bricksdr-selftest-logs")) >= 4
    _route2 = _build_route(_rframe, _rbook,
                           log_dir="/tmp/bricksdr-selftest-logs")
    ok_route = ok_route and len(_route2["trail"]) == 1
    # route screen + street zoom clamp (8-17)
    app.contacts = _rbook
    app.meshcore.contacts = _rbook
    app.meshcore.frames = [_rframe]
    app.meshcore_sel_ref = None
    app.state = "meshcore"
    app.on_button(7)                       # Y: route map
    ok_route = ok_route and app.state == "map" and \
        app.map_view.route is not None and \
        8 <= app.map_view.zoom <= 17
    ui.draw_map(app)
    pygame.image.save(app.screen,
                      "/tmp/bricksdr-selftest-route.png")
    for _ in range(12):
        app.on_button(9)                   # R1: zoom in to max
    ok_route = ok_route and app.map_view.zoom == 17
    ui.draw_map(app)
    pygame.image.save(app.screen,
                      "/tmp/bricksdr-selftest-map-z17.png")
    app.on_back()                          # B: back to decoder
    ok_route = ok_route and app.state == "meshcore"
    print("selftest: route=%s log=%s -> "
          "/tmp/bricksdr-selftest-route.png" % (ok_route, ok_log))

    # channel decryption: synthetic GRP_TXT on #gorzow (local
    # channel file) and Public decrypt to sender + text; an
    # unknown channel stays encrypted metadata only
    from .channels import (ChannelBook as _ChannelBook,
                           encrypt_channel_payload as _enc_chan,
                           hashtag_key as _hashtag_key,
                           PUBLIC_KEY as _PUBLIC_KEY)
    with open("/tmp/bricksdr-selftest-channels.json", "w") as _f:
        _mc_json.dump({"channels": [
            {"name": "#gorzow", "kind": "hashtag"},
            {"name": "#test", "kind": "hashtag"}]}, _f)
    _cbook = _ChannelBook("/tmp/bricksdr-selftest-channels.json")
    def _grp(key, text):
        payload = _enc_chan(key, _mc_struct.pack(
            "<IB", 1797960000, 0) + text.encode())
        pkt = bytes([0x15, 0x00]) + payload   # FLOOD GRP_TXT, 0 hops
        fr = _mc_parse(pkt, _rbook, _cbook)
        fr.update(when="20:15:00", crc_ok=True, len=len(pkt),
                  snr_db=11.0, level_dbfs=-40.0, cfo_hz=300,
                  hex=pkt.hex())
        return fr
    _g = _grp(_hashtag_key("#gorzow"), "kawak: !ping z BrickSDR")
    _pub = _grp(_PUBLIC_KEY, "ktos: czesc Public")
    _unk = _grp(_hashtag_key("#secretxyz"), "x: ukryte")
    ok_chan = (len(_cbook) > 180
               and _g["channel_name"] == "#gorzow"
               and _g["channel_sender"] == "kawak"
               and _g["channel_text"] == "!ping z BrickSDR"
               and _pub["channel_name"] == "Public"
               and _unk["channel_name"] == "")
    app.channels = _cbook
    app.meshcore.channels = _cbook
    app.meshcore.frames = [_g]
    app.meshcore_sel_ref = None
    app.state = "meshcore"
    ui.draw_meshcore(app)
    pygame.image.save(app.screen,
                      "/tmp/bricksdr-selftest-channel.png")
    app.open_frame_detail()
    ui.draw_frame_detail(app)
    pygame.image.save(app.screen,
                      "/tmp/bricksdr-selftest-channel-detail.png")
    print("selftest: channels=%s (%d known) -> "
          "/tmp/bricksdr-selftest-channel.png"
          % (ok_chan, len(_cbook)))

    # squelch + recording + state + S-meter (no dongle needed):
    # short Y cycles mode, hold Y opens squelch adjustment
    # (D-pad/L2/R2 threshold, B/Y exits), menu Squelch + Help,
    # MENU records WAV, state.json round-trips, S-meter maps
    # SNR to S units.
    import struct as _struct
    import wave as _wave
    from .config import STATE_PATH
    from .recorder import Recorder
    from .state import load_state
    app.state = "waterfall"
    app.mode_idx = MODES.index("NFM")
    app.freq = 446_006_250
    app.squelch_idx["NFM"] = 5             # -40 dB default
    real_start = app.start_stream
    app.start_stream = lambda delay=0.4: None
    # short Y (<600 ms) cycles the mode, does not open squelch
    app.y_press(now=1000.0)
    app.y_release(now=1000.2)
    ok_short_y = MODES[app.mode_idx] == "AM" and not app.squelch_edit
    app.mode_idx = MODES.index("NFM")
    # hold Y (>=600 ms) opens squelch adjustment, mode unchanged
    app.y_press(now=2000.0)
    app.poll_long_press(now=2000.7)
    ok_long_y = app.squelch_edit and app.squelch_edit_mode == "NFM" \
        and MODES[app.mode_idx] == "NFM"
    app.y_release(now=2000.8)              # release after hold: no cycle
    ok_long_y = ok_long_y and MODES[app.mode_idx] == "NFM" \
        and app.squelch_edit
    app.on_nav(0, 1)                       # D-pad up: -40 -> -35
    ok_sql_up = app.current_squelch_db() == -35
    app.on_button(10)                      # L2 in edit: back to -40
    ok_sql = ok_short_y and ok_long_y and ok_sql_up \
        and app.current_squelch_db() == -40
    ui.draw_waterfall(app)
    pygame.image.save(app.screen, "/tmp/bricksdr-selftest-squelch-edit.png")
    app.on_back()                          # B exits squelch adjustment
    ok_sql = ok_sql and not app.squelch_edit
    # START+L2/R2 no longer touches squelch: R2 = bandwidth again
    bw0 = app.bandwidth_idx["NFM"]
    app._buttons_held = {13}
    app.on_button(11)
    app._buttons_held = set()
    ok_sql = ok_sql and app.current_squelch_db() == -40 \
        and app.bandwidth_idx["NFM"] == bw0 + 1
    app.bandwidth_idx["NFM"] = bw0
    # menu items: Squelch opens adjustment, Help shows button map
    kinds = [it["kind"] for it in app.menu_items()]
    app.state = "menu"
    app.start_job({"kind": "squelch"})
    ok_menu_sql = "squelch" in kinds and app.squelch_edit \
        and app.state == "waterfall"
    app.y_press()                          # Y exits squelch adjustment
    ok_menu_sql = ok_menu_sql and not app.squelch_edit
    app.open_menu_group("settings")
    app.start_job({"kind": "help"})
    ok_help = "help" in kinds and app.state == "help"
    ui.draw_help(app)
    pygame.image.save(app.screen, "/tmp/bricksdr-selftest-help.png")
    app.on_back()
    ok_help = ok_help and app.state == "menu" \
        and app.menu_group == "settings"
    app.state = "waterfall"
    ok_sql = ok_sql and ok_menu_sql and ok_help
    # recording: MENU toggles, PCM sink writes a real WAV
    app.recorder = Recorder("/tmp/bricksdr-selftest-recordings")
    app.on_button(12)                      # MENU = record
    ok_rec_start = app.recorder.active
    app.recorder.write(_struct.pack("<48000h", *([2000] * 48000)))
    app.waterfall.spec_line = [0.0] * 512
    for _i in range(240, 273):
        app.waterfall.spec_line[_i] = 28.0
    app.waterfall.noise_db = 0.0
    app.waterfall.line_seq += 1
    app.waterfall.channel_db = -31.0
    app.waterfall.squelch_open = True
    snr, label = app.signal_level()
    ok_smeter = label == "S7" and abs(snr - 28.0) < 0.1
    ui.draw_waterfall(app)
    pygame.image.save(app.screen, "/tmp/bricksdr-selftest-squelch-rec.png")
    app.on_button(12)                      # MENU = stop
    rec_files = []
    import glob as _glob
    rec_files = sorted(_glob.glob(
        "/tmp/bricksdr-selftest-recordings/*.wav"))
    ok_rec = ok_rec_start and not app.recorder.active and rec_files
    if rec_files:
        _w = _wave.open(rec_files[-1])
        ok_rec = ok_rec and _w.getnframes() == 48000 \
            and _w.getframerate() == 48000 and _w.getnchannels() == 1
        _w.close()
    # state: save + restore into a fresh settings load
    app.gain_idx = 20
    app.save_state_now(force=True)
    saved = load_state(STATE_PATH)
    ok_state = saved.get("freq") == 446_006_250 \
        and saved.get("mode") == "NFM" and saved.get("gain_idx") == 20 \
        and saved.get("squelch_idx", {}).get("NFM") == 5
    # silent startup: restoring a saved sound mode must land in
    # SPECTRUM (off) with the saved mode as the first-Y
    # suggestion — the radio must not play by itself at startup.
    # Saving from spectrum keeps the suggestion in the file.
    app.mode_idx = MODES.index("WFM")
    app.suggested_mode_idx = MODES.index("WFM")
    app.freq = 98_000_000
    app._restore_state()
    ok_silent = MODES[app.mode_idx] == "off" \
        and MODES[app.suggested_mode_idx] == "NFM" \
        and app.freq == 446_006_250
    app.save_state_now(force=True)
    ok_silent = ok_silent \
        and load_state(STATE_PATH).get("mode") == "NFM"
    app.cycle_mode()                      # first Y: sound on
    ok_silent = ok_silent and MODES[app.mode_idx] == "NFM"
    ok_state = ok_state and ok_silent
    del app.start_stream
    print("selftest: squelch hold-Y/menu/help=%s recording WAV=%s "
          "S-meter=%s (%s, SNR %.0f dB) state.json=%s "
          "-> /tmp/bricksdr-selftest-squelch-edit.png "
          "/tmp/bricksdr-selftest-help.png"
          % (ok_sql, ok_rec, ok_smeter, label, snr or 0, ok_state))


    # zoom (hold B): short B = marker, hold B = zoom adjustment,
    # D-pad left/right out/in, B done; sample rate follows the
    # window but WFM keeps its demodulator floor. No dongle needed.
    app.state = "waterfall"
    app.scanner.stop()
    app.exit_squelch_edit()
    app.marker_mode = False
    app.zoom_edit = False
    app.zoom_idx = 0
    app._usb_speed = 480
    app.mode_idx = MODES.index("WFM")
    app.bandwidth_idx["WFM"] = 3           # 200 kHz
    app.freq = 100_700_000
    real_start = app.start_stream
    app.start_stream = lambda delay=0.4: None
    app.b_press(now=1000.0)
    app.b_release(now=1000.2)              # short B: marker on
    ok_b_short = app.marker_mode and not app.zoom_edit
    app.b_press(now=1001.0)
    app.b_release(now=1001.2)              # short B: marker accept/off
    ok_b_short = ok_b_short and not app.marker_mode
    app.b_press(now=2000.0)
    app.poll_long_press(now=2000.7)        # hold B: zoom adjustment
    ok_b_long = app.zoom_edit and not app.marker_mode
    app.b_release(now=2000.8)              # release: still in zoom
    ok_b_long = ok_b_long and app.zoom_edit
    app.on_nav(1, 0)
    app.on_nav(1, 0)                       # right x2: 256 kHz window
    ok_zoom_256 = app.view_span_hz() == 256_000 \
        and app.stream_sample_rate() == 256_000
    app.on_nav(1, 0)
    app.on_nav(1, 0)
    app.on_nav(1, 0)                       # right past the end: 50 kHz
    ok_zoom_50 = app.view_span_hz() == 50_000 \
        and app.stream_sample_rate() == 256_000
    app.on_nav(-1, 0)                      # left: back out to 100 kHz
    ok_zoom_out = app.view_span_hz() == 100_000
    app.b_press(now=3000.0)                # B in zoom: done, no marker
    app.b_release(now=3000.1)
    ok_zoom_exit = not app.zoom_edit and not app.marker_mode
    # WFM with 320 kHz channel keeps 512 kS/s at a 256 kHz window
    app.bandwidth_idx["WFM"] = 6
    app.zoom_idx = 2
    ok_wfm_floor = app.stream_sample_rate() == 512_000
    app.bandwidth_idx["WFM"] = 3
    app.mode_idx = MODES.index("NFM")
    app.zoom_idx = 4
    ok_nfm_rate = app.stream_sample_rate() == 256_000
    # slow USB: windows start at 512 kHz, rate capped at 512 kS/s
    app._usb_speed = 12
    app.zoom_idx = 0
    ok_slow = app.view_span_hz() == 512_000 \
        and app.stream_sample_rate() == 512_000
    app.zoom_idx = 2
    ok_slow = ok_slow and app.view_span_hz() == 128_000 \
        and app.stream_sample_rate() == 256_000
    app._usb_speed = 480
    # marker clamps inside the zoomed window
    app.mode_idx = MODES.index("WFM")
    app.zoom_idx = 4                       # 50 kHz window
    app.step_idx = STEPS.index(100_000)
    app.on_back()                          # marker on
    for _ in range(5):
        app.on_nav(1, 0)
    ok_marker_clamp = app.marker_offset == 25_000
    app.marker_mode = False
    app.marker_offset = 0
    # zoom performance: steps that keep the physical sample rate
    # must NOT restart the stream (256->100->50 kHz are crops);
    # only a rate change restarts. Floor: up/down in zoom mode.
    restarts = []
    app.start_stream = lambda delay=0.4: restarts.append(delay)
    app.zoom_edit = True
    app.zoom_idx = 2                       # 256 kHz window
    app.waterfall.sample_rate = 256_000
    app.on_nav(1, 0)                       # 100 kHz crop
    app.on_nav(1, 0)                       # 50 kHz crop
    ok_zoom_norestart = not restarts and app.view_span_hz() == 50_000
    app.on_nav(-1, 0)
    app.on_nav(-1, 0)
    app.on_nav(-1, 0)                      # 512 kHz: rate change
    ok_zoom_restart = len(restarts) == 1 \
        and app.view_span_hz() == 512_000
    app.wf_floor_db = 5.0
    app.on_nav(0, 1)                       # up: higher floor
    app.on_nav(0, 1)
    ok_floor = app.wf_floor_db == 7.0 \
        and app.waterfall.floor_db == 7.0
    app.on_nav(0, -1)
    ok_floor = ok_floor and app.wf_floor_db == 6.0
    app.zoom_edit = False
    app.wf_floor_db = 5.0
    app.waterfall.floor_db = 5.0
    # stream smoothness: rtl_sdr block size scales with the rate
    # (~32 ms blocks; the 256 KiB default meant 512 ms bursts at
    # 256 kS/s, dropped lines, ~4 lines/s), and the draw signature
    # is stable between lines but changes when a line is queued
    from .config import rtl_block_size
    ok_block = rtl_block_size(256_000) == 16384 \
        and rtl_block_size(512_000) == 32768 \
        and rtl_block_size(1_024_000) == 65536
    sig0 = app._draw_signature()
    ok_sig_stable = app._draw_signature() == sig0
    app.waterfall.queued_seq += 1
    ok_sig_line = app._draw_signature() != sig0
    print("selftest: rtl block/signature: block=%s stable=%s "
          "line-changes=%s" % (ok_block, ok_sig_stable, ok_sig_line))
    # screenshots: waterfall floor before/after on synthetic noise
    # + a station (floor -6 = noise carpet, +14 = clean background)
    import random as _random
    _random.seed(7)
    app.zoom_idx = 0
    app.waterfall.sample_rate = 1_024_000
    app.waterfall.view_span = 1_024_000
    for floor_db, name in ((-6.0, "floor-before"), (14.0, "floor-after")):
        app.wf_floor_db = floor_db
        app.waterfall.floor_db = floor_db
        app.waterfall.clear_history()
        ui.draw_waterfall(app)
        for _ in range(60):
            line = [-60.0 + _random.random() * 9.0
                    + (34.0 if abs(i - 300) < 16 else 0.0)
                    for i in range(512)]
            app.waterfall._push_line(line)
        ui.draw_waterfall(app)
        pygame.image.save(app.screen,
                          "/tmp/bricksdr-selftest-%s.png" % name)
    app.wf_floor_db = 5.0
    app.waterfall.floor_db = 5.0
    # screenshots: zoom overlay at 256 kHz and 50 kHz windows
    import math as _math
    app.zoom_edit = True
    for zidx, rate, name in ((2, 256_000, "zoom-256"),
                             (4, 256_000, "zoom-50")):
        app.zoom_idx = zidx
        app.waterfall.sample_rate = rate
        app.waterfall.view_span = app.view_span_hz()
        app.waterfall.clear_history()
        ui.draw_waterfall(app)             # creates the surface
        line = [-52.0 + 6.0 * _math.exp(-((i - 256) / 18.0) ** 2)
                + (28.0 if abs(i - 256) < 14 else 0.0)
                for i in range(512)]
        for _ in range(40):
            app.waterfall._push_line(line)
        ui.draw_waterfall(app)
        pygame.image.save(app.screen,
                          "/tmp/bricksdr-selftest-%s.png" % name)
    app.zoom_edit = False
    app.zoom_idx = 0
    del app.start_stream
    print("selftest: zoom hold-B: short-B-marker=%s hold-B=%s "
          "256k=%s 50k=%s out=%s B-done=%s WFM-floor=%s NFM=%s "
          "slow-USB=%s marker-clamp=%s crop-norestart=%s "
          "rate-restart=%s floor=%s "
          "-> /tmp/bricksdr-selftest-zoom-256.png "
          "/tmp/bricksdr-selftest-zoom-50.png"
          % (ok_b_short, ok_b_long, ok_zoom_256, ok_zoom_50,
             ok_zoom_out, ok_zoom_exit, ok_wfm_floor, ok_nfm_rate,
             ok_slow, ok_marker_clamp, ok_zoom_norestart,
             ok_zoom_restart, ok_floor))

    # waterfall speed (hold X): short X = step, hold X = row-height
    # adjustment (1/2/4/8 px per line), D-pad up/down, B/X done,
    # menu item, state.json, history rescaled without clearing.
    # Synthetic MeshCore-like packet screenshots at 1/4/8 px.
    app.state = "waterfall"
    app.scanner.stop()
    app.exit_squelch_edit()
    app.exit_zoom_edit()
    app.exit_wf_speed_edit()
    app.marker_mode = False
    app.mode_idx = MODES.index("off")
    app.freq = 869_618_000
    app.zoom_idx = 2                       # 256 kHz window
    app.waterfall.sample_rate = 256_000
    app.waterfall.view_span = 256_000
    app.wf_floor_db = 5.0
    app.waterfall.floor_db = 5.0
    app.wf_speed_idx = 0
    app.waterfall.set_row_height(1)
    real_start = app.start_stream
    app.start_stream = lambda delay=0.4: None
    step0 = app.step_idx
    app.x_press(now=1000.0)
    app.x_release(now=1000.2)              # short X: step, no panel
    ok_x_short = app.step_idx == (step0 + 1) % len(STEPS) \
        and not app.wf_speed_edit
    app.step_idx = step0
    app.x_press(now=2000.0)
    app.poll_long_press(now=2000.7)        # hold X: speed panel
    ok_x_long = app.wf_speed_edit and app.wf_row_height() == 1
    app.x_release(now=2000.8)              # release: still editing
    ok_x_long = ok_x_long and app.wf_speed_edit \
        and app.step_idx == step0
    app.on_nav(0, 1)
    app.on_nav(0, 1)
    app.on_nav(0, 1)
    app.on_nav(0, 1)                       # up past the end: 8 px
    ok_wf_speed_up = app.wf_row_height() == 8 \
        and app.waterfall.row_height == 8
    app.on_nav(0, -1)                      # down: 4 px
    ok_wf_speed_down = app.wf_row_height() == 4 \
        and app.waterfall.row_height == 4
    ui.draw_waterfall(app)
    pygame.image.save(app.screen,
                      "/tmp/bricksdr-selftest-wf-speed-edit.png")
    app.b_press(now=3000.0)                # B in speed mode: done
    app.b_release(now=3000.1)
    ok_wf_speed_b_exit = not app.wf_speed_edit and not app.marker_mode
    app.x_press(now=4000.0)
    app.poll_long_press(now=4000.7)
    app.x_press(now=4000.8)                # X in speed mode: done
    app.x_release(now=4000.9)
    ok_wf_speed_x_exit = not app.wf_speed_edit \
        and app.step_idx == step0
    kinds = [it["kind"] for it in app.menu_items()]
    app.state = "menu"
    app.start_job({"kind": "waterfall_speed"})
    ok_wf_speed_menu = "waterfall_speed" in kinds \
        and app.wf_speed_edit and app.state == "waterfall"
    app.on_back()
    ok_wf_speed_menu = ok_wf_speed_menu and not app.wf_speed_edit
    app.save_state_now(force=True)
    saved = load_state(STATE_PATH)
    ok_wf_speed_state = saved.get("wf_speed_idx") == 2  # 4 px/line
    # synthetic packet: noise, then 8 packet lines with a chirp-like
    # center shift, then noise again; taller rows stretch it in time
    import random as _random2
    _random2.seed(11)
    ok_wf_speed_shots = True
    for idx, height in ((0, 1), (2, 4), (3, 8)):
        app.wf_speed_idx = idx
        app.waterfall.set_row_height(height)
        app.waterfall.clear_history()
        ui.draw_waterfall(app)             # creates the surface
        for n in range(48):
            line = [-60.0 + _random2.random() * 6.0
                    for _i in range(512)]
            if 16 <= n < 24:               # packet burst
                center = 246 + (n - 16) * 3
                for i in range(center - 14, center + 15):
                    line[i] = -24.0
            app.waterfall._push_line(line)
        ui.draw_waterfall(app)
        pygame.image.save(
            app.screen,
            "/tmp/bricksdr-selftest-wf-speed-%d.png" % height)
        # history survives a height change (rescaled, not cleared):
        # some non-background pixels remain in the waterfall area
        wf_surf = app.waterfall.surface
        found = False
        for yy in range(0, wf_surf.get_height(), 4):
            for xx in range(0, wf_surf.get_width(), 8):
                if wf_surf.get_at((xx, yy))[:3] != (5, 5, 20):
                    found = True
                    break
            if found:
                break
        ok_wf_speed_shots = ok_wf_speed_shots and found \
            and app.waterfall.row_height == height
    # row-push cost at 8 px (C-level scale, no pixel loop)
    app.wf_speed_idx = 3
    app.waterfall.set_row_height(8)
    _t0 = time.perf_counter()
    for _n in range(50):
        app.waterfall._push_line([-55.0] * 512)
    push_ms = (time.perf_counter() - _t0) * 1000.0 / 50.0
    app.wf_speed_idx = 0
    app.waterfall.set_row_height(1)
    app.zoom_idx = 0
    app.save_state_now(force=True)
    del app.start_stream
    print("selftest: waterfall speed hold-X: short-X-step=%s "
          "hold-X=%s up8=%s down4=%s B-done=%s X-done=%s menu=%s "
          "state=%s shots=%s push8=%.2f ms/line "
          "-> /tmp/bricksdr-selftest-wf-speed-1.png "
          "/tmp/bricksdr-selftest-wf-speed-4.png "
          "/tmp/bricksdr-selftest-wf-speed-8.png"
          % (ok_x_short, ok_x_long, ok_wf_speed_up,
             ok_wf_speed_down, ok_wf_speed_b_exit,
             ok_wf_speed_x_exit, ok_wf_speed_menu,
             ok_wf_speed_state, ok_wf_speed_shots, push_ms))

    # grouped tile menu: six tiles, every function in exactly one
    # group, D-pad/A/B navigation, render root + every group list
    from .menu import grouped_items as _grouped_items
    _all_items = app.all_menu_items()
    _groups = _grouped_items(_all_items)
    _group_ids = ["favorites", "bands", "meshcore", "decoders",
                  "tools", "settings"]
    ok_tile_groups = [t["id"] for t in app.menu_tiles()] == _group_ids \
        and sum(len(_groups[g]) for g in _group_ids) == len(_all_items) \
        and all(_groups[g] for g in _group_ids)
    _mesh_ids = [it.get("id") for it in _groups["meshcore"]]
    _decoder_ids = [it.get("id") for it in _groups["decoders"]]
    _tool_kinds = [it["kind"] for it in _groups["tools"]]
    ok_tile_groups = ok_tile_groups and _mesh_ids == [
        "meshcore_decoder", "meshcore_contacts", "meshcore_map",
        "meshcore_channels", "meshcore_log"] \
        and "decoder433" in _decoder_ids and "adsb" in _decoder_ids \
        and "scanner" in _tool_kinds and "record" in _tool_kinds \
        and "scan" in _tool_kinds and "test" in _tool_kinds
    app.open_menu()
    app.menu_tile_sel = 0
    _visited = []
    for _step in range(6):
        _visited.append(app.menu_tiles()[app.menu_tile_sel]["id"])
        app.on_nav(1, 0)
    ok_tile_nav = _visited == _group_ids and app.menu_tile_sel == 0
    app.on_nav(0, -1)                      # down: Favorites -> Decoders
    ok_tile_nav = ok_tile_nav and app.menu_tile_sel == 3
    app.on_action()                        # A: Decoders group
    ok_tile_nav = ok_tile_nav and app.menu_group == "decoders"
    app.on_back()                          # B: back to tiles
    ok_tile_nav = ok_tile_nav and app.menu_group is None \
        and app.menu_tile_sel == 3
    ui.draw_menu_tiles(app, app.menu_tiles())
    pygame.image.save(app.screen, "/tmp/bricksdr-selftest-menu-tiles.png")
    ok_tile_shots = True
    for _gid in _group_ids:
        app.open_menu_group(_gid)
        try:
            ui.draw_menu(app, app.menu_items(), app.menu_group_info())
            pygame.image.save(
                app.screen,
                "/tmp/bricksdr-selftest-menu-%s.png" % _gid)
        except Exception as e:
            ok_tile_shots = False
            print("selftest: menu group %s draw ERROR %r" % (_gid, e))
    app.open_menu()
    print("selftest: tile menu groups=%s nav=%s shots=%s counts=%s "
          "-> /tmp/bricksdr-selftest-menu-tiles.png"
          % (ok_tile_groups, ok_tile_nav, ok_tile_shots,
             {g: len(_groups[g]) for g in _group_ids}))

    # start screen + Tools scanner/identifier/band scans +
    # signal identifier on synthetic IQ (FM, MeshCore chirp,
    # APRS FSK, silence): verdicts must name the right protocol
    app.open_menu()
    _starts = []
    _real_start = app.start_stream
    app.start_stream = lambda delay=0.4: _starts.append(delay)
    ok_start_menu = app.state == "menu" and app.menu_group is None
    app.on_back()                          # B: tiles -> waterfall
    ok_start_menu = ok_start_menu and app.state == "waterfall" \
        and bool(_starts)
    app.open_menu()
    app.open_menu_group("tools")
    _tool_titles = [it["title"] for it in app.menu_items()]
    ok_tools = "Favorites scanner" in _tool_titles \
        and "Signal identifier" in _tool_titles \
        and sum(t.startswith("Band scan:") for t in _tool_titles) == 4
    app.on_back()                          # B: group -> tiles
    ok_tools = ok_tools and app.menu_group is None
    app.start_stream = _real_start
    import math as _math_id
    import random as _random_id
    from .identify import analyze_iq as _analyze_iq
    _random_id.seed(3)
    _rate = 1_024_000

    def _synth_iq(fn, seconds=2.0, noise=4.0):
        # signal sits at -120 kHz, like the real capture offset
        n = int(_rate * seconds)
        out = bytearray(n * 2)
        for i in range(n):
            t = i / _rate
            v = fn(t) * complex(
                _math_id.cos(-2 * _math_id.pi * 120_000 * t),
                _math_id.sin(-2 * _math_id.pi * 120_000 * t))
            out[2 * i] = max(0, min(255, int(
                127.5 + v.real + _random_id.gauss(0, noise))))
            out[2 * i + 1] = max(0, min(255, int(
                127.5 + v.imag + _random_id.gauss(0, noise))))
        return bytes(out)

    def _chirp(t):
        if t % 1.0 > 0.4:
            return 0j
        sym = 0.004096
        frac = (t % sym) / sym
        phase = 2 * _math_id.pi * 62_500 * sym * (0.5 * frac * frac
                                                  - 0.5 * frac)
        return 60 * complex(_math_id.cos(phase), _math_id.sin(phase))

    _fm = _analyze_iq(_synth_iq(lambda t: 70 * complex(
        _math_id.cos(40 * _math_id.sin(2 * _math_id.pi * 1000 * t)),
        _math_id.sin(40 * _math_id.sin(2 * _math_id.pi * 1000 * t)))),
        _rate, 99_600_000, capture_offset_hz=120_000)
    _mesh = _analyze_iq(_synth_iq(_chirp), _rate, 869_618_000,
                        capture_offset_hz=120_000)
    _quiet = _analyze_iq(_synth_iq(lambda t: 0j, noise=6.0),
                         _rate, 869_618_000,
                         capture_offset_hz=120_000)
    ok_identify = _fm["verdict"].startswith("WFM") \
        and _mesh["verdict"].startswith("MeshCore") \
        and _mesh["modulation"] == "LoRa" \
        and _quiet["verdict"].startswith("No clear signal") \
        and _quiet["suggestion"] is not None
    app.identifier.freq_hz = 869_618_000
    app.identifier.phase = "done"
    app.identifier.result = _mesh
    app.menu_group = "tools"
    app.state = "identify"
    ui.draw_identify(app)
    pygame.image.save(app.screen, "/tmp/bricksdr-selftest-identify.png")
    app.on_back()                          # B: result -> Tools list
    ok_identify = ok_identify and app.state == "menu" \
        and app.menu_group == "tools"
    print("selftest: start-in-menu=%s tools=%s identify=%s "
          "(FM=%s %d%%, MeshCore=%s %d%%, quiet=%s) "
          "-> /tmp/bricksdr-selftest-identify.png"
          % (ok_start_menu, ok_tools, ok_identify,
             _fm["verdict"], _fm["confidence"],
             _mesh["verdict"], _mesh["confidence"],
             _quiet["verdict"]))

    # extra decoders: menu entries, generic screen render for
    # every decoder with a synthetic frame, selection/details/map
    menu_ids = [it.get("id") for it in app.menu_items()]
    ext_ids = ["lorawan", "aprs", "pocsag", "ais", "acars",
               "sonde", "noaa", "dmr", "meshtastic"]
    ok_menu = all(i in menu_ids for i in ext_ids)
    ok_screens = True
    for ext_id in ext_ids + ["pocsag_scan"]:
        app.ext_id = ext_id
        dec = app.ext_info()["decoder"]
        dec.frames = [{
            "when": "12:00:00", "title": "TEST %s" % ext_id,
            "detail": "synthetic frame for the selftest screen",
            "freq_hz": 868_300_000, "lat": 52.7234,
            "lon": 15.2451, "snr_db": 8.5, "crc_ok": True}]
        dec.count = 1
        dec.started_at = time.time() - 5
        dec.error = ""
        app.ext_sel_ref = None
        app.state = "extdecoder"
        try:
            ui.draw_extdecoder(app)
        except Exception as e:
            ok_screens = False
            print("selftest: extdecoder %s draw ERROR %r"
                  % (ext_id, e))
        dec.frames = []
        dec.count = 0
        dec.started_at = 0.0
    app.ext_id = "aprs"
    dec = app.ext_info()["decoder"]
    dec.frames = [{"when": "12:00:01", "title": "SQ3TST-9",
                   "detail": "position", "lat": 52.7234,
                   "lon": 15.2451, "crc_ok": True}]
    app.open_ext_map()
    ok_ext_map = app.state == "map" and \
        app.map_view.route["points"][0]["lat"] == 52.7234
    app.state = "extdecoder"
    dec.frames = []
    app.ext_id = None
    pygame.image.save(app.screen,
                      "/tmp/bricksdr-selftest-extdecoder.png")
    print("selftest: ext decoders menu=%s screens=%s map=%s -> "
          "/tmp/bricksdr-selftest-extdecoder.png"
          % (ok_menu, ok_screens, ok_ext_map))


    # new features, synthetic: 433 devices/TPMS guards, ADS-B map,
    # activity scanner screen, IQ recorder limits, RDS log/peaks
    app.stop_stream()
    _d433 = app.decoder
    _d433.frames, _d433.devices, _d433.count = [], {}, 0
    _d433.logger.start()
    _f = _d433.feed({"model": "Nexus", "id": 123, "channel": 1,
                     "temperature_C": 21.5, "humidity": 45,
                     "battery_ok": 1, "mic": "CRC", "snr": 12.0})
    _ev = {"model": "Generic Remote SC226x EV1527",
           "code": 1234567, "snr": 15.0}
    _ok_ev_gate = _d433.feed(_ev) is None and \
        _d433.feed(_ev) is None and _d433.feed(_ev) is not None
    _ok_433 = _f is not None and _ok_ev_gate and \
        len(_d433.devices) == 2
    app.state = "decoder"
    ui.draw_decoder(app)
    pygame.image.save(app.screen, "/tmp/bricksdr-selftest-433.png")
    _d433.logger.close()
    _tpms = app.ext_decoders["tpms"]["decoder"]
    _tpms.frames, _tpms.devices, _tpms.count = [], {}, 0
    _tpms.logger.start()
    _ok_tpms = _tpms.feed({"model": "Nexus", "id": 1,
                           "temperature_C": 20, "mic": "CRC",
                           "snr": 10}) is None and \
        _tpms.feed({"model": "Schrader TPMS", "id": "ABC123",
                    "pressure_kPa": 240.0, "temperature_C": 18,
                    "mic": "CRC", "snr": 11}) is not None
    app.ext_id = "tpms"
    app.state = "extdecoder"
    ui.draw_extdecoder(app)
    pygame.image.save(app.screen, "/tmp/bricksdr-selftest-tpms.png")
    _tpms.logger.close()
    app.ext_id = None
    # ADS-B map with the synthetic aircraft from the vector test
    app.open_adsb_map()
    _ok_adsb_map = app.state == "map" and \
        app.map_view.live_provider is not None
    ui.draw_map(app)
    pygame.image.save(app.screen,
                      "/tmp/bricksdr-selftest-adsb-map.png")
    app.on_back()
    _ok_adsb_map = _ok_adsb_map and app.state == "adsb"
    # activity scanner screen (voice set, synthetic hold)
    _real_start2 = app.start_stream
    app.start_stream = lambda delay=0.4: None
    app.start_job({"kind": "actscan", "set": "voice",
                   "title": "Activity scanner: voice bands"})
    app.scanner.poll(time.time(), snr_db=25.0)
    _ok_actscan = app.state == "actscan" and app.scanner.holding \
        and app.freq == 150_575_000
    ui.draw_actscan(app)
    pygame.image.save(app.screen,
                      "/tmp/bricksdr-selftest-actscan.png")
    app.on_back()
    _ok_actscan = _ok_actscan and not app.scanner.active
    app.start_stream = _real_start2
    # IQ recorder: status/limits render (no dongle capture here)
    app.iqrec.freq_hz = 433_920_000
    app.iqrec.sample_rate = 1_024_000
    app.iqrec.gain_db = 40.2
    app.iqrec.path = "/tmp/iq-selftest.cu8"
    app.iqrec.started_at = time.time() - 12
    app.state = "iqrecord"
    ui.draw_iqrecord(app)
    pygame.image.save(app.screen, "/tmp/bricksdr-selftest-iq.png")
    app.iqrec.started_at = 0.0
    # RDS station log + FM peaks + screens
    from .rdslog import fm_peaks as _fm_peaks
    app.station_log.note(100_700_000, "GORZOW", "321C", "pop")
    app.station_log.note(99_600_000, "RMF FM", "3F43", "pop")
    _freqs = [88 + i * 0.1 for i in range(201)]
    _peak = [-80.0] * 201
    _peak[127] = -30
    _peak[50] = -35
    _ok_rds = _fm_peaks(_freqs, _peak, -80) == \
        [93_000_000, 100_700_000] and len(app.station_log) >= 2
    app.state = "rds_log"
    ui.draw_rds_log(app)
    pygame.image.save(app.screen,
                      "/tmp/bricksdr-selftest-rds-log.png")
    app.rds_scan = {"phase": "done", "queue": [], "idx": 0,
                    "dwell_until": 0.0, "visit_at": time.time(),
                    "found": 2, "proc": None, "csv": None,
                    "error": ""}
    app.state = "rds_scan"
    ui.draw_rds_scan(app)
    pygame.image.save(app.screen,
                      "/tmp/bricksdr-selftest-rds-scan.png")
    print("selftest: new features 433=%s tpms=%s adsb_map=%s "
          "actscan=%s rds=%s -> /tmp/bricksdr-selftest-433.png "
          "/tmp/bricksdr-selftest-tpms.png "
          "/tmp/bricksdr-selftest-adsb-map.png "
          "/tmp/bricksdr-selftest-actscan.png "
          "/tmp/bricksdr-selftest-iq.png "
          "/tmp/bricksdr-selftest-rds-log.png"
          % (_ok_433, _ok_tpms, _ok_adsb_map, _ok_actscan, _ok_rds))

    # ADS-B live: 10 s of rtl_adsb listening (no aircraft = OK,
    # an 868 antenna is weak at 1090; what matters: process alive, no error)
    app.stop_stream()
    if app.adsb.start(49.6):
        t0 = time.time()
        while time.time() - t0 < 10:
            app.adsb.poll_error()
            app.state = "adsb"
            ui.draw_adsb(app)
            time.sleep(0.1)
        print("selftest: ADS-B live 10 s: messages=%d aircraft=%d "
              "error=%r" % (app.adsb.store.messages,
                           len(app.adsb.store.list()), app.adsb.error))
        pygame.image.save(app.screen, "/tmp/bricksdr-selftest-adsb-live.png")
        app.adsb.stop()
    else:
        print("selftest: ADS-B live: start failed:", app.adsb.error)

    # MeshCore live: 20 s on 869.618 (traffic is sparse; no frame
    # is OK, what matters: pipeline alive, no error, preambles seen
    # if the mesh is talking)
    app.stop_stream()
    if app.meshcore.start(40.2):
        t0 = time.time()
        while time.time() - t0 < 20:
            app.meshcore.poll_error()
            app.state = "meshcore"
            ui.draw_meshcore(app)
            time.sleep(0.1)
        print("selftest: MeshCore live 20 s: frames=%d crc_fail=%d "
              "preambles=%d error=%r"
              % (app.meshcore.count, app.meshcore.crc_fail,
                 app.meshcore.preambles, app.meshcore.error))
        pygame.image.save(app.screen,
                          "/tmp/bricksdr-selftest-meshcore-live.png")
        app.meshcore.stop()
    else:
        print("selftest: MeshCore live: start failed:",
              app.meshcore.error)

    try:
        r = subprocess.run([os.path.join(BIN_DIR, "rtl_433"), "-V"],
                           capture_output=True, timeout=15, env=tool_env())
        out = (r.stdout + r.stderr).decode("utf-8", "replace").strip()
        print("selftest: rtl_433 -V rc=%d: %s" % (r.returncode,
                                                  out.splitlines()[0]))
    except Exception as e:
        print("selftest: rtl_433 -V ERROR:", e)
    app.cleanup()
    left = subprocess.run(
        ["sh", "-c",
         "ps aux | grep -E 'rtl_(sdr|fm|test|power|433|adsb)|bricksdr_(iq|meshcore)|aplay' "
         "| grep -v grep | grep -v selftest"],
        capture_output=True, text=True).stdout.strip()
    print("selftest: remaining rtl_*/helper/aplay processes:", left or "none")
    pygame.quit()
    return 0
