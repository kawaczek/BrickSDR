# -*- coding: utf-8 -*-
"""BrickSDR — SDR receiver (RTL-SDR / R820T, approx. 24–1766 MHz)
for the Trimui Brick (Knulli, 1024x768), modular like BrickMesh:

  config.py      constants, paths, colors, tuner range
  presets.py     band presets and function menu
  sdr.py         FFT, palette, rtl_sdr stream -> waterfall, rtl_power CSV
  demod.py       WFM/NFM/AM audio demodulation (rtl_fm -> ffmpeg -> ALSA)
  decoder433.py  433 MHz decoder (rtl_433)
  ui.py          pygame screen drawing
  app.py         loop, states, buttons, jobs
  selftest.py    verification over SSH (screenshots, FPS)
"""
