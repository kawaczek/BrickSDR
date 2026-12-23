# -*- coding: utf-8 -*-
"""BrickSDR — plain-language descriptions for every menu item.

One home for the "what is this, in human words" line shown under
each menu title (e.g. POCSAG = pagers, AIS = ships).  The older
technical ``desc`` stays as the smaller third line.  Keyed by menu
item id first, then kind, then preset title, so a new decoder or
tool only needs one entry here to stop looking cryptic.
"""

# by menu item id (presets.py MENU_FUNCS + ext decoder ids)
ABOUT_BY_ID = {
    # MeshCore group
    "meshcore_decoder":
        "Our LoRa mesh chat, live: who talks to whom, which way",
    "meshcore_contacts":
        "People and repeaters our mesh knows, with details",
    "meshcore_map":
        "Offline map of mesh repeaters around Gorzow and beyond",
    "meshcore_channels":
        "Group chat channels we can read: Public, hashtags, local",
    "meshcore_log":
        "Recent mesh frames from the daily log file",
    # Decoders group
    "decoder433":
        "Remotes and home sensors: weather stations, plugs, TPMS",
    "adsb":
        "Airplanes overhead: callsign, height, speed, map [Y]",
    "tpms":
        "Car tires talking: pressure and temperature per wheel",
    "lorawan":
        "IoT sensors and meters whispering to gateways (encrypted)",
    "aprs":
        "Ham radio positions, weather stations and short messages",
    "pocsag":
        "Pagers: text messages sent to pager receivers (DAPNET)",
    "pocsag_scan":
        "Pagers, hopping channels to catch any paging traffic",
    "ais":
        "Ships and barges: name, position, course and speed",
    "acars":
        "Airplanes texting the ground: flight reports and weather",
    "sonde":
        "Weather balloons: GPS track, height, temperature, wind",
    "noaa":
        "Weather satellites passing overhead (Meteor / NOAA)",
    "dmr":
        "Digital ham voice (DMR/D-STAR/YSF): who calls, no audio",
    "meshtastic":
        "The other LoRa mesh chat: nodes and hops (encrypted)",
    # Tools group
    "scanner":
        "Hops through your Favorites and stops where someone talks",
    "actscan_fav":
        "Scanner with a channel list: who was heard, and when",
    "actscan_voice":
        "Railway, walkie-talkies, pilots: stops where someone talks",
    "iqrecord":
        "Save the raw radio signal to a file for later analysis",
    "rds_scan":
        "Find every FM station and learn its name automatically",
    "rds_log":
        "FM stations found so far, with names: pick one to listen",
    "identify":
        "What is this signal? Point at it and get a plain answer",
    "meshcore":
        "Picture of the whole MeshCore band: how busy is it?",
    "scan868":
        "Picture of the 868 band: LoRa, sensors, meters at a glance",
    "scan433":
        "Picture of the 433 band: remotes and sensors at a glance",
    "fm":
        "Picture of the FM band: every radio station at a glance",
    "test":
        "Is the dongle alive? Quick health check of the receiver",
}

# by menu item kind (items built in app.py / favorites.py)
ABOUT_BY_KIND = {
    "favorite":
        "Your saved spot: one press tunes the radio right there",
    "fav_add":
        "Save the frequency you are on for one-press tuning later",
    "record":
        "Record what you hear to a WAV file you can play later",
    "squelch":
        "Silence the hiss: sound only when a real signal is there",
    "waterfall_speed":
        "How fast the waterfall scrolls: stretch short packets",
    "help":
        "What every button does, all on one screen",
}

# band presets, by title (presets.py PRESETS)
ABOUT_BY_PRESET = {
    "CB channel 20 AM":
        "Truckers and CB chatter, at the very edge of the dongle",
    "FM Radio WFM":
        "Normal FM radio stations, with station names (RDS)",
    "Aviation emergency AM":
        "The pilots' emergency frequency: mostly silence, by design",
    "Aviation AM":
        "Pilots talking to towers and each other overhead",
    "NOAA satellites WFM":
        "Weather satellites beeping as they pass overhead",
    "2 m calling NFM":
        "Ham radio meeting spot on the 2 m band",
    "Railway 150.575 NFM":
        "Railway dispatchers and train drivers on 150.575 MHz",
    "70 cm calling NFM":
        "Ham radio meeting spot on the 70 cm band",
    "433.92 remotes":
        "Garage remotes, doorbells and home sensors live here",
    "PMR446 channel 1 NFM":
        "Walkie-talkies anyone can buy: channel 1",
    "PMR446 center NFM":
        "Walkie-talkies anyone can buy: middle of the band",
    "868 band":
        "LoRa, smart meters and sensors: the busy 868 neighborhood",
    "MeshCore 869.618":
        "Our LoRa mesh network: chat frames fly through here",
    "ADS-B 1090 spectrum":
        "Airplanes announcing themselves: see them in Decoders",
}

# a favorite whose name/frequency we recognize gets a warmer line
_FAVORITE_SPOTS = (
    (27_000_000, 28_000_000, "CB chatter, saved for one-press tuning"),
    (87_500_000, 108_000_000, "An FM radio station you saved"),
    (118_000_000, 137_000_000, "Pilots overhead, saved for listening"),
    (137_000_000, 138_000_000, "Weather satellites passing overhead"),
    (144_000_000, 146_000_000, "Ham radio on the 2 m band"),
    (150_000_000, 151_000_000, "Railway radio, drivers and dispatchers"),
    (400_000_000, 406_000_000, "Weather balloons climb through here"),
    (433_000_000, 435_000_000, "Remotes and home sensors live here"),
    (446_000_000, 446_200_000, "Walkie-talkies anyone can buy"),
    (868_000_000, 870_000_000, "LoRa mesh and sensors: our neighborhood"),
    (1_090_000_000, 1_090_000_000, "Airplanes announcing themselves"),
)


def about_for(item):
    """Plain-language line for one menu item (never empty)."""
    if item.get("about"):
        return item["about"]
    about = ABOUT_BY_ID.get(item.get("id"))
    if about:
        return about
    if item.get("kind") == "preset":
        about = ABOUT_BY_PRESET.get(item.get("title"))
        if about:
            return about
    if item.get("kind") == "favorite":
        freq = item.get("freq") or 0
        for lo, hi, text in _FAVORITE_SPOTS:
            if lo <= freq <= hi:
                return text
    return ABOUT_BY_KIND.get(item.get("kind"),
                             "Open it and see what is on the air")


def apply_about(items):
    """Fill item['about'] in place for a whole menu list."""
    for item in items:
        item["about"] = about_for(item)
    return items
