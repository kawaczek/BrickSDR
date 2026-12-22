# -*- coding: utf-8 -*-
"""BrickSDR — selftest przez SSH (BRICKSDR_SELFTEST=1).

Sprawdza na prawdziwych próbkach: wodospad na kilku pasmach,
wodospad+dźwięk WFM z jednego strumienia IQ (linie + szczyt PCM +
aplay/PipeWire + CPU), regulację pasma L2/R2, strojenie D-padem
w trybie audio, marker B oraz cykl trybów Y. Rysuje na powierzchni
pygame, nie przejmuje żywego ekranu.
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
    ui.draw_waterfall(app)          # tworzy powierzchnię wodospadu

    for name, freq in [("fm", 98_000_000), ("433", 433_920_000),
                       ("meshcore", 869_618_000)]:
        app.freq = freq
        app.mode_idx = MODES.index("brak")
        app.gain_idx = 22
        app.waterfall.lines = 0
        app.waterfall._times = []
        app.start_stream(delay=0.0)
        app.wait_stream()
        elapsed = _draw_for(app, 5)
        lines = app.waterfall.lines
        app.stop_stream()
        ui.draw_waterfall(app)
        path = "/tmp/bricksdr-selftest-wodospad-%s.png" % name
        pygame.image.save(app.screen, path)
        print("selftest: wodospad %s %s: %d linii, %.1f linii/s, "
              "szum %.1f dB, blad=%r -> %s"
              % (name, fmt_freq(freq), lines, lines / elapsed,
                 app.waterfall.noise_db or 0, app.waterfall.error, path))

    # preset Radio FM: od razu WFM + wodospad z jednego strumienia IQ
    app.start_job([i for i in menu_items() if i["title"].startswith("Radio FM")][0])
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
    print("selftest: preset Radio FM: tryb=%s pasmo=%s, %d linii/%.0f s "
          "(%.1f/s), szczyt widma %.1f dB, szczyt PCM %d/32767, "
          "helper=%s aplay=%s sink-inputs=%d (%s), CPU aplikacji+dzieci "
          "%.0f%% jednego rdzenia, blad=%r audio_blad=%r"
          % (MODES[app.mode_idx], fmt_bandwidth(app.current_bandwidth()),
             app.waterfall.lines, elapsed, app.waterfall.lines / elapsed,
             max(spec), app.waterfall.audio_peak_max, helper_alive,
             aplay_alive, sink_count, sink_detail, cpu_pct,
             app.waterfall.error, app.waterfall.audio_error))
    pygame.image.save(app.screen, "/tmp/bricksdr-selftest-audio.png")
    pygame.image.save(app.screen, "/tmp/bricksdr-selftest-fm-preset.png")

    # RDS na prawdziwej stacji: 100,7 WFM, PS/RT z helpera C
    app.freq = 100_700_000
    app.mode_idx = MODES.index("WFM")
    app.start_stream(delay=0.0)
    app.wait_stream()
    _draw_for(app, 10)
    rds = app.waterfall.rds
    print("selftest: RDS 100,7: PS=%r PI=%s PTY=%s RT=%r sync=%s "
          "grup=%d bledow=%d"
          % (rds.ps, rds.pi, rds.pty_name, rds.rt, rds.sync,
             rds.groups, rds.errors))
    pygame.image.save(app.screen, "/tmp/bricksdr-selftest-rds.png")

    # regulacja pasma: R2 200 -> 240 kHz, L2 z powrotem; filtr helpera
    # dostaje nową szerokość przy restarcie strumienia (debounce)
    app.on_button(11)
    app.wait_stream()
    lines0 = app.waterfall.lines
    _draw_for(app, 3)
    print("selftest: pasmo R2: %s (helper %s), +%d linii/3 s, "
          "szczyt PCM %d, blad=%r"
          % (fmt_bandwidth(app.current_bandwidth()),
             fmt_bandwidth(app.waterfall.bandwidth),
             app.waterfall.lines - lines0, app.waterfall.audio_peak_max,
             app.waterfall.error))
    pygame.image.save(app.screen, "/tmp/bricksdr-selftest-pasmo.png")
    app.on_button(10)
    app.wait_stream()
    print("selftest: pasmo L2 z powrotem: %s"
          % fmt_bandwidth(app.current_bandwidth()))

    # szybkie strojenie D-padem w trybie WFM: 43 naciśnięcia góra/dół
    # (zmiana podkreślonej cyfry), UI bez blokad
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
    print("selftest: strojenie 43x D-pad w %.2f s, najgorsze naciśnięcie "
          "%.0f ms, freq=%.1f MHz, tryb=%s"
          % (time.time() - t0, worst * 1000, app.freq / 1e6,
             MODES[app.mode_idx]))
    app.wait_stream()
    lines0 = app.waterfall.lines
    _draw_for(app, 4)
    print("selftest: po strojeniu na %.1f MHz: +%d linii/4 s, "
          "szczyt PCM %d, blad=%r"
          % (app.freq / 1e6, app.waterfall.lines - lines0,
             app.waterfall.audio_peak_max, app.waterfall.error))
    pygame.image.save(app.screen, "/tmp/bricksdr-selftest-fm-strojenie.png")

    # marker: B wchodzi, D-pad rusza kreską (freq stoi), B akceptuje
    freq0 = app.freq
    app.on_back()
    for _ in range(3):
        app.on_nav(1, 0)
    ui.draw_waterfall(app)
    pygame.image.save(app.screen, "/tmp/bricksdr-selftest-marker.png")
    print("selftest: marker: aktywny=%s freq=%.1f MHz marker=%.1f MHz "
          "(offset %+d Hz)"
          % (app.marker_mode, app.freq / 1e6, app.marker_freq() / 1e6,
             app.marker_offset))
    app.on_back()
    app.wait_stream()
    lines0 = app.waterfall.lines
    _draw_for(app, 3)
    print("selftest: marker akceptacja: freq %.1f -> %.1f MHz, "
          "marker=%s, +%d linii/3 s, blad=%r"
          % (freq0 / 1e6, app.freq / 1e6, app.marker_mode,
             app.waterfall.lines - lines0, app.waterfall.error))

    # cykl Y: WFM -> NFM -> AM -> brak -> WFM; wodospad leci w każdym
    for _ in range(4):
        app.on_button(7)
        app.wait_stream()
        lines0 = app.waterfall.lines
        _draw_for(app, 2)
        mode = MODES[app.mode_idx]
        bw = fmt_bandwidth(app.current_bandwidth(mode)) \
            if mode != "brak" else "-"
        print("selftest: Y tryb=%s pasmo=%s: +%d linii/2 s, "
              "szczyt PCM %d, blad=%r audio_blad=%r"
              % (mode, bw, app.waterfall.lines - lines0,
                 app.waterfall.audio_peak_max, app.waterfall.error,
                 app.waterfall.audio_error))

    # pauza SELECT w WFM: wodospad I dźwięk stoją (procesy strumienia
    # ubite, brak nowych linii/PCM), strojenie w pauzie nie restartuje
    # audio, ponowny SELECT wznawia oba
    _draw_for(app, 1)
    app.on_button(14)                   # SELECT solo = pauza
    helper = app.waterfall.helper
    procs_dead = helper.rtl_proc is None and helper.helper_proc is None \
        and helper.aplay_proc is None and app.audio.fm_proc is None \
        and app.audio.ff_proc is None
    lines0 = app.waterfall.lines
    peak0 = app.waterfall.audio_peak_max
    freq0 = app.freq
    app.on_nav(0, 1)                    # strojenie w pauzie: tylko ekran
    _draw_for(app, 2)
    pause_ok = app.paused and app.waterfall.paused and procs_dead \
        and app.waterfall.lines == lines0 \
        and app.waterfall.audio_peak_max == peak0 \
        and app.freq != freq0 and helper.helper_proc is None
    print("selftest: pauza SELECT w WFM: paused=%s procesy_ubite=%s "
          "linie +%d/2 s szczyt PCM %d->%d freq %.1f->%.1f MHz -> %s"
          % (app.paused, procs_dead, app.waterfall.lines - lines0,
             peak0, app.waterfall.audio_peak_max, freq0 / 1e6,
             app.freq / 1e6, "OK" if pause_ok else "FAIL"))
    pygame.image.save(app.screen, "/tmp/bricksdr-selftest-pauza.png")
    app.on_button(14)                   # SELECT solo = wznowienie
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
    print("selftest: wznowienie SELECT: paused=%s +%d linii/3 s "
          "szczyt PCM %d helper=%s aplay=%s blad=%r -> %s"
          % (app.paused, app.waterfall.lines - lines0,
             app.waterfall.audio_peak_max, helper_alive, aplay_alive,
             app.waterfall.error, "OK" if resume_ok else "FAIL"))
    app.stop_stream()

    # cyfra jak w SDR#: lewo/prawo przesuwa podkreślenie na cyfrę
    # w lewo/prawo (krok x10//10), góra/dół zmienia wartość
    # podkreślonej cyfry, X cyklicznie; marker i menu bez zmian.
    # retune zastąpione pustką — test samej logiki, bez dongla.
    from .config import fmt_step
    app.state = "waterfall"
    app.marker_mode = False
    app.retune = lambda delay=0.4: None
    app.freq = 99_600_000
    app.step_idx = STEPS.index(100_000)
    app.on_nav(0, 1)                       # góra: 99,6 -> 99,7 (cyfra 100 kHz)
    ok1 = app.freq == 99_700_000
    app.on_nav(-1, 0)                      # lewo: podkreślenie na 1 MHz
    ok2 = STEPS[app.step_idx] == 1_000_000 and app.freq == 99_700_000
    app.on_nav(0, 1)                       # góra: przeniesienie 99,7 -> 100,7
    ok3 = app.freq == 100_700_000
    app.on_nav(1, 0)
    app.on_nav(1, 0)                       # prawo x2: podkreślenie na 10 kHz
    ok4 = STEPS[app.step_idx] == 10_000
    app.on_nav(0, -1)                      # dół: 100,70 -> 100,69
    ok5 = app.freq == 100_690_000
    for _ in range(12):
        app.on_nav(-1, 0)                  # lewo: sufit 100 MHz, bez zawijania
    ok6 = STEPS[app.step_idx] == 100_000_000
    ui.draw_waterfall(app)
    pygame.image.save(app.screen, "/tmp/bricksdr-selftest-cyfra.png")
    for _ in range(12):
        app.on_nav(1, 0)                   # prawo: podłoga 1 Hz
    ok7 = STEPS[app.step_idx] == 1
    app.on_button(6)                       # X: 1 Hz -> 10 Hz, podkreślenie za
    ok8 = STEPS[app.step_idx] == 10
    # marker: góra rusza kreską o 10 kroków, cyfra/krok bez zmian
    app.step_idx = STEPS.index(10_000)
    app.freq = 99_600_000
    app.on_back()
    app.on_nav(0, 1)
    ok9 = (app.marker_offset == 100_000
           and STEPS[app.step_idx] == 10_000 and app.freq == 99_600_000)
    app.marker_mode = False
    app.marker_offset = 0
    # menu: góra/dół nawiguje listę, krok bez zmian
    app.state = "menu"
    app.menu_sel = 0
    app.on_nav(0, -1)
    ok10 = app.menu_sel == 1 and STEPS[app.step_idx] == 10_000
    del app.retune
    print("selftest: cyfra SDR#: gora=%s lewo=%s przeniesienie=%s "
          "prawo=%s dol=%s sufit100M=%s podloga1Hz=%s X=%s marker=%s "
          "menu=%s (krok teraz %s) -> /tmp/bricksdr-selftest-cyfra.png"
          % (ok1, ok2, ok3, ok4, ok5, ok6, ok7, ok8, ok9, ok10,
             fmt_step(STEPS[app.step_idx])))

    # ulubione (Frequency Manager): zasiew, dodaj, dedupe, usuń,
    # zapis/odczyt JSON, wybór z menu, X usuwa. Plik tymczasowy —
    # prawdziwej listy Łukasza selftest nie rusza.
    from .favorites import Favorites
    fav_path = "/tmp/bricksdr-selftest-ulubione.json"
    if os.path.exists(fav_path):
        os.remove(fav_path)
    favs = Favorites(fav_path)             # brak pliku -> zasiew
    ok_seed = len(favs.items) == 6
    st, _e = favs.add(145_500_000, "NFM", 12_500, 38.6)
    ok_add = st == "dodano" and len(favs.items) == 7
    st, e = favs.add(145_500_000, "NFM", 16_000, 40.2)
    ok_dup = st == "zaktualizowano" and len(favs.items) == 7 \
        and e["bandwidth"] == 16_000 and e["gain"] == 40.2
    ok_reload = len(Favorites(fav_path).items) == 7
    real_favs = app.favorites
    app.favorites = favs
    app.state = "waterfall"
    app.freq, app.mode_idx, app.gain_idx = 101_100_000, MODES.index("WFM"), 22
    app.on_button(13)                      # START solo = dodaj bieżącą
    ok_start = favs.contains(101_100_000, "WFM") \
        and "Dodano" in app.fav_msg
    app.state = "menu"
    app.menu_sel = 1                       # pierwsza ulubiona (0=nagłówek)
    ui.draw_menu(app, app.menu_items())
    pygame.image.save(app.screen, "/tmp/bricksdr-selftest-ulubione.png")
    # nawigacja przeskakuje nagłówki sekcji
    items = app.menu_items()
    app.menu_sel = len(favs.items)         # ostatnia ulubiona
    app.on_nav(0, -1)
    ok_skip = app.menu_items()[app.menu_sel]["kind"] == "fav_add"
    app.on_nav(0, -1)
    ok_skip = ok_skip and \
        app.menu_items()[app.menu_sel]["kind"] == "preset"
    # wybór ulubionej z menu: freq + tryb + pasmo + gain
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
    # X w menu usuwa zaznaczoną ulubioną i zapisuje plik
    app.state = "menu"
    target = [i for i, it in enumerate(app.menu_items())
              if it["kind"] == "favorite" and it["freq"] == 101_100_000][0]
    app.menu_sel = target
    before = len(favs.items)
    app.on_button(6)
    ok_del = len(favs.items) == before - 1 \
        and not favs.contains(101_100_000, "WFM") \
        and len(Favorites(fav_path).items) == before - 1
    app.favorites = real_favs
    print("selftest: ulubione: zasiew=%s dodaj=%s dedupe=%s odczyt=%s "
          "START=%s naglowki=%s wybor=%s X-usuwa=%s (%d wpisow) "
          "-> /tmp/bricksdr-selftest-ulubione.png"
          % (ok_seed, ok_add, ok_dup, ok_reload, ok_start, ok_skip,
             ok_apply, ok_del, len(favs.items)))

    # skaner ulubionych + RDS (stan) + ADS-B (wektory): bez dongla
    from .adsb import AircraftStore, decode_message
    app.favorites = favs
    app.state = "menu"
    real_start = app.start_stream
    app.start_stream = lambda delay=0.4: None
    app.start_job({"kind": "scanner"})
    ok_scan_start = app.scanner.active and app.state == "waterfall" \
        and app.freq == favs.items[0]["freq"]
    # cisza: po 1,5 s przeskakuje; sygnał: trzyma 6 s
    app.waterfall.spec_line = [0.0] * 512
    app.waterfall.noise_db = 0.0
    app.waterfall.last_line_at = time.time()
    app.scanner.hop_at = time.time() - 2.0
    app.poll_scanner()
    ok_scan_skip = app.scanner.index == 1
    app.waterfall.spec_line[256] = 30.0     # sygnał w środku pasma
    app.waterfall.last_line_at = time.time()
    app.poll_scanner()
    ok_scan_sig = app.scanner.signal_seen and app.scanner.index == 1
    app.scanner.hop_at = time.time() - 7.0
    app.waterfall.last_line_at = time.time()
    app.poll_scanner()
    ok_scan_dwell = app.scanner.index == 2
    app.on_nav(1, 0)                        # ręcznie następna
    ok_scan_next = app.scanner.index == 3
    app.on_nav(-1, 0)                       # ręcznie poprzednia
    ok_scan_prev = app.scanner.index == 2
    ui.draw_waterfall(app)
    pygame.image.save(app.screen, "/tmp/bricksdr-selftest-skaner.png")
    app.on_back()                           # B stop na bieżącej
    ok_scan_stop = not app.scanner.active and app.state == "waterfall"
    del app.start_stream
    app.favorites = real_favs
    print("selftest: skaner: start=%s cisza-skip=%s sygnal=%s dwell=%s "
          "next=%s prev=%s B-stop=%s -> /tmp/bricksdr-selftest-skaner.png"
          % (ok_scan_start, ok_scan_skip, ok_scan_sig, ok_scan_dwell,
             ok_scan_next, ok_scan_prev, ok_scan_stop))

    # RDS: parsowanie rekordu BRD1 + rysowanie nazwy stacji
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
    pygame.image.save(app.screen, "/tmp/bricksdr-selftest-rds-stan.png")
    app.waterfall.rds.clear(app.freq)
    print("selftest: RDS stan: parsowanie=%s -> "
          "/tmp/bricksdr-selftest-rds-stan.png" % ok_rds)

    # ADS-B: znane wektory Mode S (callsign/pozycja CPR/prędkość/CRC)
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
    print("selftest: ADS-B wektory: pozycja=%s predkosc=%s crc=%s "
          "samolotow=%d -> /tmp/bricksdr-selftest-adsb.png"
          % (ok_adsb_pos, ok_adsb_vel, ok_adsb_crc, len(store.aircraft)))

    # B nigdy nie zamyka; A anuluje marker; SELECT+START zamyka
    app.state = "waterfall"
    app.running = True
    app.on_back()
    print("selftest: B marker: running=%s marker=%s (ma być True/True)"
          % (app.running, app.marker_mode))
    app.on_action()
    print("selftest: A anuluje marker: stan=%s marker=%s"
          % (app.state, app.marker_mode))
    app.on_back()
    app.wait_stream()
    app.stop_stream()
    app._buttons_held = {13, 14}
    print("selftest: SEL+START combo=%s (ma być True)"
          % app.exit_combo_pressed())
    app._buttons_held = set()

    # test dongla przez zadanie aplikacji: twardy timeout 5 s + kill grupy
    test_item = [i for i in menu_items() if i["kind"] == "test"][0]
    app.start_job(test_item)
    t0 = time.time()
    while app.state == "running" and time.time() - t0 < 9:
        app.poll_job()
        ui.draw_running(app)
        time.sleep(0.05)
    print("selftest: test dongla: stan=%s po %.1f s, proc=%s, linii=%d"
          % (app.state, time.time() - t0, app.proc, len(app.text_lines)))
    ui.draw_text(app)
    pygame.image.save(app.screen, "/tmp/bricksdr-selftest-test.png")

    # ekran bledu zajetego dongla (symulacja) — nie pustka
    app.state = "waterfall"
    app.mode_idx = MODES.index("brak")
    app.waterfall.error = ("rtl_sdr zakonczyl sie (kod 1). Dongle moze byc "
                           "zajety przez inny proces. usb_claim_interface "
                           "error -6")
    ui.draw_waterfall(app)
    pygame.image.save(app.screen, "/tmp/bricksdr-selftest-blad.png")
    app.waterfall.error = ""
    print("selftest: ekran bledu -> /tmp/bricksdr-selftest-blad.png")

    app.state = "menu"
    app.menu_sel = 1
    ui.draw_menu(app, app.menu_items())
    pygame.image.save(app.screen, "/tmp/bricksdr-selftest-menu.png")
    print("selftest: menu -> /tmp/bricksdr-selftest-menu.png")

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
    pygame.image.save(app.screen, "/tmp/bricksdr-selftest-dekoder.png")
    print("selftest: dekoder -> /tmp/bricksdr-selftest-dekoder.png")

    # ADS-B na żywo: 10 s nasłuchu rtl_adsb (brak samolotów = OK,
    # antena 868 przy 1090 jest słaba; ważne: proces żyje bez błędu)
    app.stop_stream()
    if app.adsb.start(49.6):
        t0 = time.time()
        while time.time() - t0 < 10:
            app.adsb.poll_error()
            app.state = "adsb"
            ui.draw_adsb(app)
            time.sleep(0.1)
        print("selftest: ADS-B live 10 s: wiadomosci=%d samolotow=%d "
              "blad=%r" % (app.adsb.store.messages,
                           len(app.adsb.store.list()), app.adsb.error))
        pygame.image.save(app.screen, "/tmp/bricksdr-selftest-adsb-live.png")
        app.adsb.stop()
    else:
        print("selftest: ADS-B live: start nieudany:", app.adsb.error)

    try:
        r = subprocess.run([os.path.join(BIN_DIR, "rtl_433"), "-V"],
                           capture_output=True, timeout=15, env=tool_env())
        out = (r.stdout + r.stderr).decode("utf-8", "replace").strip()
        print("selftest: rtl_433 -V rc=%d: %s" % (r.returncode,
                                                  out.splitlines()[0]))
    except Exception as e:
        print("selftest: rtl_433 -V BLAD:", e)
    app.cleanup()
    left = subprocess.run(
        ["sh", "-c",
         "ps aux | grep -E 'rtl_(sdr|fm|test|power|433|adsb)|bricksdr_iq|aplay' "
         "| grep -v grep | grep -v selftest"],
        capture_output=True, text=True).stdout.strip()
    print("selftest: pozostale procesy rtl_*/helper/aplay:", left or "brak")
    pygame.quit()
    return 0
