# -*- coding: utf-8 -*-
"""BrickSDR — aplikacja: pętla główna, stany ekranów, wejście (przyciski),
zadania rtl_power/rtl_test. Rysowanie: ui.py, SDR: sdr.py,
audio: demod.py, dekoder: decoder433.py, presety: presets.py.

Obsługa (Trimui Brick / Knulli):
  Jak w SDR#: podkreślona cyfra wyświetlacza = miejsce kroku.
  D-pad lewo/prawo  przesuwa podkreślenie na cyfrę w lewo/prawo
                    (krok x10 / /10, zakres 1 Hz–100 MHz)
  D-pad góra/dół    zmienia wartość podkreślonej cyfry w górę/w dół
                    (strojenie o krok z przeniesieniem,
                    np. 99,6 + 100 kHz = 99,7)
  (przytrzymanie D-pada = płynne powtarzanie; w menu góra/dół
   nawiguje listę, w markerze D-pad rusza kreską — to ma pierwszeństwo)
  X krok cyklicznie (podkreślenie podąża)   L1/R1 gain -/+
  L2/R2 pasmo kanału -/+
  Y tryb (brak/WFM/NFM/AM) — wodospad działa też z dźwiękiem
  A menu (anuluje marker)   B marker: wejście / akceptacja na środek
  (B NIGDY nie zamyka aplikacji; w menu/ekranach B = powrót)
  START (solo) dodaj bieżącą częstotliwość do ulubionych
  w menu: sekcja Ulubione na górze, X usuwa zaznaczoną ulubioną
  RDS: w WFM nazwa stacji (PS) i RadioText pod częstotliwością
  Skaner ulubionych (menu): cisza 1,5 s / sygnał 6 s na wpis,
    D-pad lewo/prawo ręcznie poprzednia/następna, B stop na bieżącej,
    A menu
  Dekoder ADS-B (menu): samoloty 1090 MHz, L1/R1 gain, B menu
  SELECT pauza wodospadu i dźwięku (strumień IQ zatrzymany,
    ponowny SELECT wznawia)   SELECT+START wyjście z aplikacji
Klawiatura: strzałki, Enter/Z=A, Esc/X=B, Q=krok, W=tryb, A/S=gain,
  ,/. = pasmo kanału -/+, F=dodaj do ulubionych, Delete=usuń ulubioną.

Strojenie: częstotliwość na ekranie zmienia się od razu, a restart
rtl_sdr/rtl_fm robi wątek roboczy po ~400 ms bez naciśnięć (debounce).
Pętla UI nigdy nie czeka na kill/wait procesów rtl_* — wcześniej każde
naciśnięcie D-pada blokowało UI na sekundy i aplikacja "zawieszała się".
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
                     FREQ_MIN, GAINS, H, MODES, OUT_DIR, SELFTEST, STEPS, W,
                     dongle_status, tool_env)
from .adsb import AdsbDecoder
from .decoder433 import Decoder433
from .demod import AudioDemod, helper_available
from .favorites import Favorites, fmt_mhz, nearest_bandwidth_idx
from .presets import func_items, preset_items
from .scanner import FavoriteScanner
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
            # bez pygame.init(): mixer SDL otwierał ALSA/PipeWire i
            # kłócił się z ffmpeg o wyjście audio (underrun, cisza)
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
        self.state = "waterfall"     # waterfall|menu|running|text|spectrum|decoder|adsb
        self.dongle_ok, self.dongle_txt = dongle_status()

        # SDR
        self.freq = 98_000_000
        self.step_idx = STEPS.index(100_000)   # podkreślona cyfra 100 kHz
        self.gain_idx = 22           # 40,2 dB
        self.mode_idx = 0            # brak = wodospad od startu (widać FM)
        self.paused = False          # SELECT: wodospad i dźwięk stoją
        self.marker_mode = False     # B: kreska na widmie, D-pad ją rusza
        self.marker_offset = 0       # Hz względem częstotliwości środkowej
        self.suggested_mode_idx = 1  # WFM — pierwszy Y włącza dźwięk
        self.bandwidth_idx = dict(BANDWIDTH_DEFAULT_IDX)
        self.unified = helper_available()  # wodospad+dźwięk z jednego IQ
        self.waterfall = WaterfallStream()
        self.audio = AudioDemod()    # tylko fallback bez helpera C
        self.decoder = Decoder433()
        self.adsb = AdsbDecoder()
        self.scanner = FavoriteScanner()

        # ulubione (Frequency Manager) + komunikat-toast
        self.favorites = Favorites()
        self.fav_msg = ""
        self.fav_msg_until = 0.0

        # menu / zadania
        self.menu_sel = 1        # 0 = nagłówek sekcji Ulubione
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

        # menedżer strumienia: debounce + restart w wątku roboczym
        self._stream_cond = threading.Condition()
        self._stream_pending = None     # (freq, gain, mode) do zastosowania
        self._stream_deadline = 0.0
        self._stream_thread = None
        self._stream_busy = False
        self.tuning = False             # UI: "strojenie…" do restartu

        # wejście: przytrzymany D-pad/klawisz = powtarzanie; combo wyjścia
        self._hat = (0, 0)
        self._keys_held = set()
        self._buttons_held = set()
        self._repeat_dir = (0, 0)
        self._repeat_next = 0.0
        self._dongle_next_check = 0.0
        self._spec_cache = None
        self._spec_cache_key = None

        os.makedirs(OUT_DIR, exist_ok=True)

    def current_bandwidth(self, mode=None):
        mode = mode or MODES[self.mode_idx]
        if mode not in BANDWIDTHS:
            mode = "WFM"
        return BANDWIDTHS[mode][self.bandwidth_idx[mode]]

    # ---------- ulubione / menu z sekcjami ----------
    def menu_items(self):
        """Menu jak Frequency Manager w SDR#: ulubione na górze,
        potem presety pasm i funkcje. Nagłówki sekcji (kind=header)
        są pomijane przy nawigacji."""
        mode = MODES[self.mode_idx]
        items = [{"title": "★ ULUBIONE", "kind": "header",
                  "desc": "Frequency Manager — zapisane w ulubione.json"}]
        items.extend(self.favorites.menu_items())
        items.append({
            "title": "+ Dodaj bieżącą do ulubionych", "kind": "fav_add",
            "desc": "%s · %s — albo START na wodospadzie"
                    % (fmt_mhz(self.freq), mode)})
        items.append({"title": "PRESETY PASM", "kind": "header",
                      "desc": "skróty do pasm, strojenie działa wszędzie"})
        items.extend(preset_items())
        items.append({"title": "FUNKCJE", "kind": "header",
                      "desc": "dekoder, skany widma, test dongla"})
        items.extend(func_items())
        return items

    def _selectable(self, items, idx):
        return 0 <= idx < len(items) and items[idx]["kind"] != "header"

    def _clamp_menu_sel(self):
        items = self.menu_items()
        if self._selectable(items, self.menu_sel):
            return
        for idx in range(min(self.menu_sel, len(items) - 1), -1, -1):
            if self._selectable(items, idx):
                self.menu_sel = idx
                return
        for idx in range(len(items)):
            if self._selectable(items, idx):
                self.menu_sel = idx
                return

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
        if status == "dodano":
            self.toast("Dodano do ulubionych: %s" % entry["name"])
        elif status == "zaktualizowano":
            self.toast("Zaktualizowano ulubioną: %s" % entry["name"])
        elif status == "pelna":
            self.toast("Ulubione pełne — usuń coś w menu [X]")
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
            self.toast("Usunięto z ulubionych: %s" % entry["name"])
        self._clamp_menu_sel()

    # ---------- strumień: wodospad + audio z jednego IQ ----------
    def start_stream(self, delay=0.4):
        """Poproś o (re)start strumienia po debounce; nie blokuje UI.
        Helper C: wodospad i demodulacja jednocześnie. Bez helpera
        fallback: brak -> wodospad, WFM/NFM/AM -> samo audio rtl_fm.
        W pauzie nic nie startuje — parametry zastosuje wznowienie."""
        if self.paused:
            return
        with self._stream_cond:
            self._stream_pending = (self.freq, GAINS[self.gain_idx],
                                    MODES[self.mode_idx],
                                    self.current_bandwidth())
            self._stream_deadline = time.time() + delay
            self.tuning = True
            if self._stream_thread is None or \
                    not self._stream_thread.is_alive():
                self._stream_thread = threading.Thread(
                    target=self._stream_worker, daemon=True)
                self._stream_thread.start()
            self._stream_cond.notify_all()

    def _stream_worker(self):
        """Jedyny wątek robiący kill/start rtl_*; scala szybkie zmiany
        w jeden restart z ostatnimi parametrami."""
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
                freq, gain, mode, bandwidth = self._stream_pending
                self._stream_pending = None
                self._stream_busy = True
            try:
                self.waterfall.stop()
                self.audio.stop()
                if self.unified:
                    self.audio.status = ""
                    self.waterfall.start(freq, gain, mode, bandwidth)
                elif mode == "brak":
                    self.audio.status = ""
                    self.waterfall.start(freq, gain, mode, bandwidth)
                else:
                    self.audio.start(freq, gain, mode)
            except Exception:
                pass
            with self._stream_cond:
                self._stream_busy = False
                self.tuning = self._stream_pending is not None
                self._stream_cond.notify_all()

    def wait_stream(self, timeout=10.0):
        """Selftest: poczekaj, aż pending restart się zastosuje."""
        deadline = time.time() + timeout
        with self._stream_cond:
            while (self._stream_pending is not None or self._stream_busy) \
                    and time.time() < deadline:
                self._stream_cond.wait(timeout=0.2)
        return self._stream_pending is None and not self._stream_busy

    def stop_stream(self):
        """Natychmiastowe zatrzymanie (menu/zadania/wyjście).
        Anuluje pending restart i czeka na wątek roboczy, żeby dongle
        był wolny dla rtl_433/rtl_power/rtl_test."""
        with self._stream_cond:
            self._stream_pending = None
            self.tuning = False
            self._stream_cond.notify_all()
        self.wait_stream(timeout=3)
        self.waterfall.stop()
        self.audio.stop()

    def toggle_pause(self):
        """SELECT solo: pauza wodospadu I dźwięku.

        Samo waterfall.paused tylko odrzucało linie widma, a helper C
        dalej demodulował do aplay — radio grało mimo pauzy. Dlatego
        pauza zatrzymuje cały strumień IQ (rtl_sdr + helper + aplay,
        w fallbacku rtl_fm + aplay), a wznowienie startuje go od nowa
        z bieżącymi parametrami. Strojenie/gain/pasmo/tryb w pauzie
        zmieniają tylko ustawienia na ekranie (start_stream w pauzie
        nic nie robi), więc dźwięk nie wraca sam."""
        self.paused = not self.paused
        self.waterfall.paused = self.paused
        if self.paused:
            self.stop_stream()
            self.waterfall.audio_peak = 0
        else:
            if self.scanner.active:
                # skaner nie przeskakuje od razu po wznowieniu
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
        """B na wodospadzie: wejście w marker / akceptacja na środek."""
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

    def apply_tuning_item(self, item):
        """Preset/ulubiona/skaner: freq + tryb + pasmo + gain od razu,
        wodospad z dźwiękiem, RDS czyszczony dla nowej stacji.
        Jawny wybór presetu/ulubionej zdejmuje pauzę."""
        self.paused = False
        self.waterfall.paused = False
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
        self.state = "waterfall"
        self.start_stream(delay=0.05)

    def center_snr_db(self):
        """SNR środka pasma z ostatniej linii widma (skaner):
        szczyt w oknie kanału minus mediana szumu."""
        wf = self.waterfall
        if not wf.spec_line or wf.noise_db is None:
            return None
        if wf.last_line_at < self.scanner.hop_at:
            return None         # linie jeszcze ze starej częstotliwości
        mode = MODES[self.mode_idx]
        span_hz = self.current_bandwidth(mode) if mode in BANDWIDTHS \
            else 50_000
        half = max(2, int(span_hz / 2 / wf.sample_rate * len(wf.spec_line)))
        center = len(wf.spec_line) // 2
        window = sorted(wf.spec_line[center - half:center + half + 1])
        # kwartyl górny zamiast szczytu: pojedynczy pik szumu w AM/NFM
        # nie udaje sygnału, a wypełniony kanał FM/LoRa nadal widać
        level = window[int(len(window) * 0.75)]
        return level - wf.noise_db

    def poll_scanner(self):
        if self.paused or not self.scanner.active \
                or self.state != "waterfall":
            return
        item = self.scanner.poll(time.time(), self.center_snr_db())
        if item is not None:
            self.apply_tuning_item(item)

    # ---------- zadania z menu ----------
    def start_job(self, item):
        if item["kind"] == "fav_add":
            status, entry = self.add_current_favorite()
            if entry is not None:
                # zaznacz świeżo dodaną/zaktualizowaną ulubioną w menu
                for idx, it in enumerate(self.menu_items()):
                    if it["kind"] == "favorite" \
                            and it["freq"] == entry["freq"] \
                            and it["mode"] == entry["mode"]:
                        self.menu_sel = idx
                        break
            return
        if item["kind"] in ("preset", "favorite"):
            self.scanner.stop()
            self.apply_tuning_item(item)
            return
        if item["kind"] == "scanner":
            items = self.favorites.menu_items()
            if not items:
                self.toast("Brak ulubionych — dodaj START na wodospadzie")
                return
            first = self.scanner.start(items, time.time())
            self.apply_tuning_item(first)
            self.toast("Skaner ulubionych: %d wpisów" % len(items))
            return
        self.scanner.stop()
        self.stop_stream()
        if item["kind"] == "adsb":
            if not self.adsb.start(GAINS[self.gain_idx]):
                self.show_text("Dekoder ADS-B — błąd",
                               ["Nie udało się uruchomić rtl_adsb:",
                                self.adsb.error])
                return
            self.job = item
            self.state = "adsb"
            return
        if item["kind"] == "decoder":
            if not self.decoder.start():
                self.show_text("Dekoder 433 MHz — błąd",
                               ["Nie udało się uruchomić rtl_433:",
                                self.decoder.error])
                return
            self.job = item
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
            # twardy limit: test 5 s, skan = czas skanu + zapas
            self.job_timeout = 5.0 if item["kind"] == "test" \
                else float(item.get("duration", 60)) + 20.0
        except OSError as e:
            self.show_text(item["title"], ["Nie udało się uruchomić:", str(e)])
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
            kill_tree(self.proc)        # SIGTERM -> SIGKILL grupy + reap
        else:
            kill_tree(self.proc)        # reap (bez zombie)
        self.proc = None
        if self.job_thread is not None:
            self.job_thread.join(timeout=0.3)
            self.job_thread = None
        text = b"".join(self.job_out).decode("utf-8", "replace")
        self.job_out = []
        if item["kind"] == "test":
            lines = [ln.rstrip() for ln in text.splitlines() if ln.strip()]
            if timed_out:
                lines += ["", "rtl_test nie zakończył się w %d s — "
                          "zabity, dongle zwolniony." % int(self.job_timeout)]
            if not lines:
                lines = ["Brak wyjścia z rtl_test — dongle zajęty "
                         "albo odpięty."]
            self.show_text("Test dongla — wynik", lines)
            self.dongle_ok, self.dongle_txt = dongle_status()
            return
        spec = parse_rtl_power_csv(self.job_csv) if self.job_csv else None
        if spec is None:
            lines = ["Skan nie dał danych widma — dongle może być zajęty "
                     "przez inny proces.", ""]
            lines += [ln.rstrip() for ln in text.splitlines() if ln.strip()][-12:]
            self.show_text(item["title"] + " — błąd", lines)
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
        self.state = "menu"
        self.dongle_ok, self.dongle_txt = dongle_status()

    def cleanup(self):
        """Sprzątanie WSZYSTKICH dzieci — też z atexit/sygnału
        i przy wyjściu SELECT+START."""
        self.running = False
        proc, self.proc = self.proc, None
        kill_tree(proc)
        self.decoder.stop()
        self.adsb.stop()
        self.scanner.stop()
        self.stop_stream()
        with self._stream_cond:
            self._stream_cond.notify_all()

    def show_text(self, title, lines):
        self.text_title = title
        self.text_lines = lines
        self.state = "text"

    # ---------- wejście ----------
    def on_action(self):      # A
        if self.state == "waterfall":
            self.scanner.stop()         # A kończy skaner i otwiera menu
            self.marker_mode = False    # A anuluje marker i otwiera menu
            self.marker_offset = 0
            self.stop_stream()
            self._clamp_menu_sel()
            self.state = "menu"
        elif self.state == "menu":
            self._clamp_menu_sel()
            self.start_job(self.menu_items()[self.menu_sel])

    def on_back(self):        # B: marker/powrót, NIGDY wyjście z aplikacji
        if self.state == "waterfall" and self.scanner.active:
            self.scanner.stop()         # B zatrzymuje skaner na bieżącej
            item = self.scanner.current()
            if item:
                self.toast("Skaner stop: %s"
                           % item["title"].lstrip("★ ").strip())
        elif self.state == "waterfall":
            self.toggle_marker()
        elif self.state == "menu":
            self.state = "waterfall"
            self.start_stream(delay=0.05)
        elif self.state in ("running", "decoder", "adsb"):
            self.cancel_job()
        else:
            self.state = "menu"
            self.dongle_ok, self.dongle_txt = dongle_status()

    def exit_combo_pressed(self):
        """SELECT (14) + START (13) — mapowanie z BrickMesh."""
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
        """Lewo/prawo: podkreślenie na cyfrę wyższą (direction>0,
        krok x10, podkreślenie w lewo) albo niższą (direction<0,
        krok /10, w prawo). Bez zawijania — na skrajnych cyfrach
        podkreślenie stoi."""
        self.step_idx = max(0, min(len(STEPS) - 1,
                                   self.step_idx + direction))
        if self.waterfall.error:
            self.retune(delay=0.05)     # D-pad = ponowna próba dongla

    def on_nav(self, dx, dy):
        if self.state == "waterfall" and self.scanner.active:
            # skaner ma pierwszeństwo: lewo/prawo (i dół/góra)
            # poprzednia/następna ulubiona
            now = time.time()
            item = self.scanner.next(now) if (dx > 0 or dy > 0) \
                else self.scanner.prev(now)
            if item is not None:
                self.apply_tuning_item(item)
        elif self.state == "waterfall":
            step = STEPS[self.step_idx]
            if self.marker_mode:
                # marker ma pierwszeństwo: D-pad rusza kreską po widmie,
                # nie cyfrą ani strojeniem; lewo/prawo o krok,
                # góra/dół o 10 kroków; marker trzyma się widocznego
                # okna (sample_rate) i zakresu tunera
                delta = dx * step if dx else dy * step * 10
                span = self.waterfall.sample_rate // 2
                self.marker_offset = max(-span, min(span,
                                                    self.marker_offset + delta))
                self.marker_offset = max(FREQ_MIN - self.freq,
                                         min(FREQ_MAX - self.freq,
                                             self.marker_offset))
            elif dx:
                # lewo/prawo przesuwa podkreślenie na cyfrę w lewo
                # (wyższą, krok x10) / w prawo (niższą, krok /10)
                self.shift_digit(-dx)
            elif dy:
                # góra/dół zmienia wartość podkreślonej cyfry
                # w górę/w dół (z przeniesieniem)
                self.tune(dy * step)
        elif self.state == "menu" and dy:
            # menu ma pierwszeństwo: góra/dół nawiguje listę, nie cyfrę;
            # nagłówki sekcji są przeskakiwane
            items = self.menu_items()
            idx = self.menu_sel
            for _ in range(len(items)):
                idx = (idx - dy) % len(items)
                if items[idx]["kind"] != "header":
                    break
            self.menu_sel = idx

    def on_button(self, btn):
        # 4=B 5=A 6=X 7=Y 8=L1 9=R1 10=L2 11=R2 12=Menu 13=Start 14=Select
        if btn == 5:
            self.on_action()
        elif btn == 4:
            self.on_back()
        elif btn == 13 and 14 not in self._buttons_held:
            # START solo: dodaj bieżącą do ulubionych
            # (SELECT+START = wyjście, obsługuje pętla przed on_button)
            if self.state in ("waterfall", "menu"):
                self.add_current_favorite()
        elif self.state == "menu" and btn == 6:
            self.delete_selected_favorite()   # X usuwa ulubioną z listy
        elif self.state == "adsb" and btn in (8, 9):
            # L1/R1 gain dekodera ADS-B (restart rtl_adsb)
            self.gain_idx = max(0, min(len(GAINS) - 1,
                                       self.gain_idx + (1 if btn == 9 else -1)))
            self.adsb.start(GAINS[self.gain_idx])
        elif self.state == "waterfall":
            if btn == 6:                      # X: krok
                self.step_idx = (self.step_idx + 1) % len(STEPS)
            elif btn == 7:                    # Y: tryb demodulacji
                self.scanner.stop()           # ręczne przejęcie ze skanera
                self.waterfall.rds.clear(self.freq)
                if self.mode_idx == 0 and self.suggested_mode_idx not in (0, 1):
                    self.mode_idx = self.suggested_mode_idx
                else:
                    self.mode_idx = (self.mode_idx + 1) % len(MODES)
                self.retune(delay=0.15)
            elif btn == 8:                    # L1: gain -
                self.gain_idx = max(0, self.gain_idx - 1)
                self.retune()
            elif btn == 9:                    # R1: gain +
                self.gain_idx = min(len(GAINS) - 1, self.gain_idx + 1)
                self.retune()
            elif btn in (10, 11):             # L2/R2: pasmo kanału -/+
                mode = MODES[self.mode_idx]
                if mode in BANDWIDTHS:
                    delta = -1 if btn == 10 else 1
                    self.bandwidth_idx[mode] = max(
                        0, min(len(BANDWIDTHS[mode]) - 1,
                               self.bandwidth_idx[mode] + delta))
                    self.retune()
            elif btn == 14 and 13 not in self._buttons_held:
                # SELECT: pauza wodospadu i dźwięku
                # (z START = wyjście, obsługuje pętla)
                self.toggle_pause()

    _ARROWS = {pygame.K_LEFT: (-1, 0), pygame.K_RIGHT: (1, 0),
               pygame.K_UP: (0, 1), pygame.K_DOWN: (0, -1)}

    def _nav_press(self, dx, dy):
        """Naciśnięcie kierunku: akcja od razu + powtarzanie przy
        przytrzymaniu (poll_repeat w pętli)."""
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
                self.on_action()
            elif k in (pygame.K_ESCAPE, pygame.K_x):
                self.on_back()
            elif k == pygame.K_q:
                self.on_button(6)
            elif k == pygame.K_w:
                self.on_button(7)
            elif k == pygame.K_a:
                self.on_button(8)
            elif k == pygame.K_s:
                self.on_button(9)
            elif k == pygame.K_COMMA:
                self.on_button(10)
            elif k == pygame.K_PERIOD:
                self.on_button(11)
            elif k == pygame.K_f:
                self.on_button(13)      # dodaj do ulubionych
            elif k == pygame.K_DELETE:
                self.on_button(6)       # usuń ulubioną (w menu)
        elif event.type == pygame.KEYUP:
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
                self.running = False    # SELECT+START z każdego ekranu
            else:
                self.on_button(event.button)
        elif event.type == pygame.JOYBUTTONUP:
            self._buttons_held.discard(event.button)

    def draw(self):
        if self.state == "waterfall":
            ui.draw_waterfall(self)
        elif self.state == "menu":
            ui.draw_menu(self, self.menu_items())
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

    def run(self):
        atexit.register(self.cleanup)
        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                signal.signal(sig, lambda *_: setattr(self, "running", False))
            except (ValueError, OSError):
                pass
        self.start_stream(delay=0.0)
        clock = pygame.time.Clock()
        try:
            while self.running:
                for event in pygame.event.get():
                    self.handle_event(event)
                if self.exit_combo_pressed():
                    self.running = False
                    break
                self.poll_repeat()
                if time.time() >= self._dongle_next_check:
                    self._dongle_next_check = time.time() + 2.0
                    self.dongle_ok, self.dongle_txt = dongle_status()
                if self.state == "running":
                    self.poll_job()
                if self.state == "adsb":
                    self.adsb.poll_error()
                self.poll_scanner()
                if self.state == "waterfall" and not self.tuning \
                        and not self.paused:
                    if self.unified or MODES[self.mode_idx] == "brak":
                        self.waterfall.poll_error()
                    else:
                        self.audio.poll_error()
                self.draw()
                clock.tick(20)      # wodospad ~6 linii/s, 20 fps starcza
        finally:
            self.cleanup()
            pygame.quit()
