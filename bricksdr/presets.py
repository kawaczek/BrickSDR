# -*- coding: utf-8 -*-
"""BrickSDR — presety pasm i pozycje menu funkcji dodatkowych.

Presety to skróty, nie ograniczenie: strojenie D-padem działa na cały
zakres tunera. Dodanie pasma = jeden wpis w PRESETS. Menu przewija
listę (7 pozycji na ekran + pasek przewijania), więc długa lista
presetów nie jest problemem.
"""
from .config import fmt_bandwidth, fmt_freq

# (nazwa, freq_hz, tryb, pasmo kanału Hz albo None,
#  indeks gainu albo None, opis)
PRESETS = [
    ("CB kanał 20 AM", 27_205_000, "AM", 10_000, None,
     "krawędź zakresu R820T, potrzebna długa antena CB"),
    ("Radio FM WFM", 98_000_000, "WFM", 200_000, None,
     "88–108 MHz, wodospad + dźwięk + RDS"),
    ("Lotnictwo awaryjna AM", 121_500_000, "AM", 10_000, None,
     "121,500 MHz — częstotliwość awaryjna"),
    ("Lotnictwo AM", 124_000_000, "AM", 10_000, None,
     "118–137 MHz, wodospad + dźwięk AM"),
    ("NOAA satelity WFM", 137_620_000, "WFM", 80_000, None,
     "137,620 MHz — satelity pogodowe NOAA"),
    ("2 m wywoławcza NFM", 145_500_000, "NFM", 12_500, None,
     "145,500 MHz — wywoławcza FM pasma 2 m"),
    ("Kolej NFM", 150_575_000, "NFM", 12_500, None,
     "ok. 150 MHz — kolej, bez gwarancji trafienia w kanał"),
    ("70 cm wywoławcza NFM", 433_500_000, "NFM", 12_500, None,
     "433,500 MHz — wywoławcza FM pasma 70 cm"),
    ("433,92 piloty", 433_920_000, "brak", None, None,
     "piloty i czujniki, dekoder w FUNKCJACH"),
    ("PMR446 kanał 1 NFM", 446_006_250, "NFM", 12_500, None,
     "446,00625 MHz — PMR kanał 1"),
    ("PMR446 środek NFM", 446_093_750, "NFM", 12_500, None,
     "446,09375 MHz — PMR kanał 8, środek pasma"),
    ("Pasmo 868", 868_300_000, "brak", None, None,
     "868–870 MHz ISM"),
    ("MeshCore 869,618", 869_618_000, "brak", None, 22,
     "nasza sieć LoRa"),
    ("ADS-B 1090 widmo", 1_090_000_000, "brak", None, None,
     "samoloty 1090 MHz, dekoder w FUNKCJACH"),
]

# funkcje dodatkowe w menu (po presetach)
MENU_FUNCS = [
    {"id": "skaner", "title": "Skaner ulubionych",
     "desc": "przeskakuje po ulubionych; cisza 1,5 s, sygnał 6 s; "
             "←→ ręcznie, B stop", "kind": "scanner"},
    {"id": "dekoder433", "title": "Dekoder 433 MHz",
     "desc": "rtl_433 na żywo — czujniki, piloty, gniazdka, TPMS",
     "kind": "decoder"},
    {"id": "adsb", "title": "Dekoder ADS-B 1090 MHz",
     "desc": "samoloty Mode S: callsign, wysokość, prędkość, pozycja",
     "kind": "adsb"},
    {"id": "meshcore", "title": "Skan MeshCore 869,3–869,9",
     "desc": "rtl_power 60 s, widmo peak-hold", "kind": "scan",
     "args": ["-f", "869.3M:869.9M:1k", "-g", "40", "-i", "5", "-e", "60"],
     "duration": 60, "marker_mhz": 869.618},
    {"id": "skan868", "title": "Skan 860–880 MHz",
     "desc": "rtl_power 60 s — całe pasmo 868", "kind": "scan",
     "args": ["-f", "860M:880M:10k", "-g", "40", "-i", "5", "-e", "60"],
     "duration": 60, "marker_mhz": 869.618},
    {"id": "skan433", "title": "Skan 430–440 MHz",
     "desc": "rtl_power 60 s — piloty, czujniki, LPD", "kind": "scan",
     "args": ["-f", "430M:440M:5k", "-g", "40", "-i", "5", "-e", "60"],
     "duration": 60, "marker_mhz": 433.92},
    {"id": "fm", "title": "Skan FM 88–108 MHz",
     "desc": "rtl_power 30 s — radio UKF", "kind": "scan",
     "args": ["-f", "88M:108M:100k", "-g", "40", "-i", "3", "-e", "30"],
     "duration": 30, "marker_mhz": None},
    {"id": "test", "title": "Test dongla",
     "desc": "rtl_test -t — czy RTL-SDR żyje", "kind": "test"},
]


def preset_items():
    items = []
    for name, freq, mode, bandwidth, gain_idx, desc in PRESETS:
        full_desc = "%s — %s" % (fmt_freq(freq), desc)
        if bandwidth:
            full_desc += " · pasmo %s" % fmt_bandwidth(bandwidth)
        items.append({"title": name, "desc": full_desc,
                      "kind": "preset", "freq": freq, "mode": mode,
                      "bandwidth": bandwidth, "gain_idx": gain_idx})
    return items


def func_items():
    return list(MENU_FUNCS)


def menu_items():
    """Presety + funkcje (bez ulubionych — te dokłada app.py)."""
    return preset_items() + func_items()
