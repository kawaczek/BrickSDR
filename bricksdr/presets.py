# -*- coding: utf-8 -*-
"""BrickSDR — band presets and extra tool menu entries.

Presets are shortcuts, not a limit: D-pad tuning covers the whole
tuner range. Adding a band = one entry in PRESETS. The menu scrolls
the list (7 entries per screen + a scrollbar), so a long preset
list is not a problem.
"""
from .config import fmt_bandwidth, fmt_freq

# (name, freq_hz, mode, channel bandwidth Hz or None,
#  gain index or None, description)
PRESETS = [
    ("CB channel 20 AM", 27_205_000, "AM", 10_000, None,
     "edge of the R820T range, needs a long CB antenna"),
    ("FM Radio WFM", 98_000_000, "WFM", 200_000, None,
     "88–108 MHz, waterfall + audio + RDS"),
    ("Aviation emergency AM", 121_500_000, "AM", 10_000, None,
     "121.500 MHz — emergency frequency"),
    ("Aviation AM", 124_000_000, "AM", 10_000, None,
     "118–137 MHz, waterfall + AM audio"),
    ("NOAA satellites WFM", 137_620_000, "WFM", 80_000, None,
     "137.620 MHz — NOAA weather satellites"),
    ("2 m calling NFM", 145_500_000, "NFM", 12_500, None,
     "145.500 MHz — 2 m band FM calling frequency"),
    ("Railway NFM", 150_575_000, "NFM", 12_500, None,
     "around 150 MHz — railway, no guarantee of hitting a channel"),
    ("70 cm calling NFM", 433_500_000, "NFM", 12_500, None,
     "433.500 MHz — 70 cm band FM calling frequency"),
    ("433.92 remotes", 433_920_000, "off", None, None,
     "remotes and sensors, decoder in Decoders"),
    ("PMR446 channel 1 NFM", 446_006_250, "NFM", 12_500, None,
     "446.00625 MHz — PMR channel 1"),
    ("PMR446 center NFM", 446_093_750, "NFM", 12_500, None,
     "446.09375 MHz — PMR channel 8, band center"),
    ("868 band", 868_300_000, "off", None, None,
     "868–870 MHz ISM"),
    ("MeshCore 869.618", 869_618_000, "off", None, 22,
     "our LoRa network"),
    ("ADS-B 1090 spectrum", 1_090_000_000, "off", None, None,
     "aircraft 1090 MHz, decoder in Decoders"),
]

# extra functions in the grouped menu
MENU_FUNCS = [
    {"id": "scanner", "title": "Favorites scanner",
     "desc": "hops through Favorites; 1.5 s silence, 6 s signal; "
             "←→ manual, B stop", "kind": "scanner"},
    {"id": "identify", "title": "Signal identifier",
     "desc": "what is transmitting here? 5 s capture at the tuned "
             "frequency: bandwidth, modulation, protocol guess",
     "kind": "identify"},
    {"id": "decoder433", "title": "433 MHz decoder",
     "desc": "rtl_433 live — sensors, remotes, smart plugs, TPMS",
     "kind": "decoder"},
    {"id": "adsb", "title": "ADS-B decoder 1090 MHz",
     "desc": "Mode S aircraft: callsign, altitude, speed, position",
     "kind": "adsb"},
    {"id": "meshcore_decoder", "title": "MeshCore decoder 869.618",
     "desc": "LoRa SF8/BW62.5 frames live: names, type, hops, path, SNR",
     "kind": "meshcore"},
    {"id": "meshcore_contacts", "title": "MeshCore contacts",
     "desc": "local contact list: filter companion/repeater/room, "
             "node details, A opens the map", "kind": "contacts"},
    {"id": "meshcore_map", "title": "MeshCore map (offline)",
     "desc": "local OSM tiles z8-17 + known nodes: repeaters by "
             "default, Y filter, A nearest point", "kind": "map"},
    {"id": "meshcore_channels", "title": "MeshCore channels",
     "desc": "known GRP_TXT channels decrypted live: Public + "
             "hashtags + local meshcore-channels.json",
     "kind": "meshcore_channels"},
    {"id": "meshcore_log", "title": "MeshCore frame log",
     "desc": "last frames from logs/meshcore-YYYY-MM-DD.jsonl "
             "(decoder appends every frame)", "kind": "meshcore_log"},
    {"id": "lorawan", "title": "LoRaWAN decoder 868 MHz",
     "desc": "TTN/EU868 scan SF7-SF12: DevAddr, FCnt, FPort (encrypted payload)",
     "kind": "extdecoder"},
    {"id": "aprs", "title": "APRS decoder 144.800 MHz",
     "desc": "ham positions/messages AFSK1200, lat/lon on the map [Y]",
     "kind": "extdecoder"},
    {"id": "pocsag", "title": "POCSAG pager 439.9875 MHz",
     "desc": "DAPNET paging 512/1200/2400: RIC address + message text",
     "kind": "extdecoder"},
    {"id": "pocsag_scan", "title": "POCSAG pager scan",
     "desc": "hops DAPNET + 466/465 MHz paging channels, 30 s dwell",
     "kind": "extdecoder"},
    {"id": "ais", "title": "AIS decoder 162 MHz",
     "desc": "ships: name, MMSI, position, speed on 161.975/162.025",
     "kind": "extdecoder"},
    {"id": "acars", "title": "ACARS decoder 131 MHz",
     "desc": "aircraft messages: flight id, label, text (5 EU channels)",
     "kind": "extdecoder"},
    {"id": "sonde", "title": "Radiosonde decoder 400-406 MHz",
     "desc": "scan + RS41: serial, GPS position, altitude, temperature",
     "kind": "extdecoder"},
    {"id": "noaa", "title": "NOAA / Meteor 137 MHz",
     "desc": "satellite passes: Meteor LRPT detection, legacy NOAA APT",
     "kind": "extdecoder"},
    {"id": "dmr", "title": "DMR/D-STAR/YSF decoder",
     "desc": "digital voice metadata at the tuned frequency (no AMBE audio)",
     "kind": "extdecoder"},
    {"id": "meshtastic", "title": "Meshtastic decoder 869.525",
     "desc": "EU868 LongFast SF11/BW250 frames: node ids, hops (encrypted)",
     "kind": "extdecoder"},
    {"id": "meshcore", "title": "Band scan: MeshCore 869.3–869.9",
     "desc": "rtl_power 60 s, peak-hold spectrum", "kind": "scan",
     "args": ["-f", "869.3M:869.9M:1k", "-g", "40", "-i", "5", "-e", "60"],
     "duration": 60, "marker_mhz": 869.618},
    {"id": "scan868", "title": "Band scan: 860–880 MHz",
     "desc": "rtl_power 60 s — the whole 868 band", "kind": "scan",
     "args": ["-f", "860M:880M:10k", "-g", "40", "-i", "5", "-e", "60"],
     "duration": 60, "marker_mhz": 869.618},
    {"id": "scan433", "title": "Band scan: 430–440 MHz",
     "desc": "rtl_power 60 s — remotes, sensors, LPD", "kind": "scan",
     "args": ["-f", "430M:440M:5k", "-g", "40", "-i", "5", "-e", "60"],
     "duration": 60, "marker_mhz": 433.92},
    {"id": "fm", "title": "Band scan: FM 88–108 MHz",
     "desc": "rtl_power 30 s — FM radio", "kind": "scan",
     "args": ["-f", "88M:108M:100k", "-g", "40", "-i", "3", "-e", "30"],
     "duration": 30, "marker_mhz": None},
    {"id": "test", "title": "Dongle test",
     "desc": "rtl_test -t — is the RTL-SDR alive", "kind": "test"},
]


def preset_items():
    items = []
    for name, freq, mode, bandwidth, gain_idx, desc in PRESETS:
        full_desc = "%s — %s" % (fmt_freq(freq), desc)
        if bandwidth:
            full_desc += " · bandwidth %s" % fmt_bandwidth(bandwidth)
        items.append({"title": name, "desc": full_desc,
                      "kind": "preset", "freq": freq, "mode": mode,
                      "bandwidth": bandwidth, "gain_idx": gain_idx})
    return items


def func_items():
    return list(MENU_FUNCS)


def menu_items():
    """Presets + tools (without Favorites — app.py adds those)."""
    return preset_items() + func_items()
