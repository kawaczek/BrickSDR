# -*- coding: utf-8 -*-
"""BrickSDR — odbiornik SDR (RTL-SDR / R820T, ok. 24–1766 MHz)
dla Trimui Brick (Knulli, 1024x768), modularnie jak BrickMesh:

  config.py      stałe, ścieżki, kolory, zakres tunera
  presets.py     presety pasm i menu funkcji
  sdr.py         FFT, paleta, strumień rtl_sdr -> wodospad, CSV rtl_power
  demod.py       demodulacja audio WFM/NFM/AM (rtl_fm -> ffmpeg -> ALSA)
  decoder433.py  dekoder 433 MHz (rtl_433)
  ui.py          rysowanie ekranów pygame
  app.py         pętla, stany, przyciski, zadania
  selftest.py    weryfikacja przez SSH (screenshoty, FPS)
"""
