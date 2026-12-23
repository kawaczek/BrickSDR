# -*- coding: utf-8 -*-
"""BrickSDR — grouped tile menu model.

The main menu is a small set of category tiles.  This module owns
only the grouping metadata and the mapping from existing menu items
to those categories; app.py owns navigation/state and ui.py owns
drawing.  Keeping the mapping here makes it hard to lose a function
when another decoder or tool is added: every actionable item must
land in exactly one group (unknown function items fall back to
Tools instead of disappearing).
"""

MENU_GROUPS = (
    {
        "id": "favorites",
        "title": "Favorites",
        "subtitle": "Your saved spots, one press away",
        "icon": "star",
        "color": (255, 210, 63),
    },
    {
        "id": "bands",
        "title": "Bands",
        "subtitle": "Ready-made spots: FM, planes, PMR",
        "icon": "bands",
        "color": (64, 170, 255),
    },
    {
        "id": "meshcore",
        "title": "MeshCore",
        "subtitle": "Our LoRa mesh: chat, nodes, map",
        "icon": "mesh",
        "color": (63, 200, 90),
    },
    {
        "id": "decoders",
        "title": "Decoders",
        "subtitle": "Pagers, ships, planes, sensors",
        "icon": "decoder",
        "color": (190, 130, 255),
    },
    {
        "id": "tools",
        "title": "Tools",
        "subtitle": "Scanner, what-is-this-signal, scans",
        "icon": "tools",
        "color": (255, 150, 40),
    },
    {
        "id": "settings",
        "title": "Settings",
        "subtitle": "Quiet hiss, waterfall speed, help",
        "icon": "settings",
        "color": (130, 225, 255),
    },
)

GROUP_BY_ID = {group["id"]: group for group in MENU_GROUPS}
GROUP_INDEX = {group["id"]: idx for idx, group in enumerate(MENU_GROUPS)}

MESHCORE_IDS = {
    "meshcore_decoder",
    "meshcore_contacts",
    "meshcore_map",
    "meshcore_channels",
    "meshcore_log",
}

DECODER_IDS = {
    "decoder433",
    "adsb",
    "tpms",
    "lorawan",
    "aprs",
    "pocsag",
    "pocsag_scan",
    "ais",
    "acars",
    "sonde",
    "noaa",
    "dmr",
    "meshtastic",
}

TOOL_IDS = {
    "scanner",
    "actscan_fav",
    "actscan_voice",
    "iqrecord",
    "rds_scan",
    "rds_log",
    "identify",
    "meshcore",       # MeshCore band scan (rtl_power), not the decoder
    "scan868",
    "scan433",
    "fm",
    "test",
}


def group_for_item(item):
    """Category id for one existing actionable menu item."""
    kind = item.get("kind")
    item_id = item.get("id")
    if kind in ("favorite", "fav_add"):
        return "favorites"
    if kind == "preset":
        return "bands"
    if kind in ("contacts", "map", "meshcore", "meshcore_channels",
                "meshcore_log") or item_id in MESHCORE_IDS:
        return "meshcore"
    if kind in ("decoder", "adsb", "extdecoder") \
            or item_id in DECODER_IDS:
        return "decoders"
    if kind in ("squelch", "waterfall_speed", "help"):
        return "settings"
    if kind in ("scanner", "actscan", "iqrecord", "rds_scan",
                "rds_log", "identify", "record", "scan", "test") \
            or item_id in TOOL_IDS:
        return "tools"
    # A future function should remain reachable even before its
    # category is added above.
    return "tools"


def grouped_items(items):
    """{group_id: [items]} with every group present, order kept."""
    groups = {group["id"]: [] for group in MENU_GROUPS}
    for item in items:
        if item.get("kind") == "header":
            continue
        groups[group_for_item(item)].append(item)
    return groups


def _count_label(group_id, items):
    count = len(items)
    if group_id == "favorites":
        saved = sum(1 for item in items if item.get("kind") == "favorite")
        return "%d saved" % saved
    if group_id == "bands":
        return "%d presets" % count
    return "%d item%s" % (count, "" if count == 1 else "s")


def menu_tiles(items):
    """Tile dictionaries for ui.draw_menu_tiles(), counts included."""
    groups = grouped_items(items)
    tiles = []
    for group in MENU_GROUPS:
        tile = dict(group)
        tile["items"] = groups[group["id"]]
        tile["count_label"] = _count_label(group["id"], tile["items"])
        tiles.append(tile)
    return tiles
