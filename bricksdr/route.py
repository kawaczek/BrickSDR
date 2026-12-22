# -*- coding: utf-8 -*-
"""BrickSDR — frame route: who sent it, which repeaters relayed
it, where it was going, drawn on the offline map.

Positions come from the frame itself (ADVERT carries GPS
coordinates) and from the local contact book (advert positions).
A 1-byte dest/src/path hash often matches several contacts —
ambiguous or unknown nodes are listed as missing with their
candidates instead of being guessed onto the map.  The receiving
end is home (the dongle heard the frame here), appended as the
last point when it is not already on the route.

Advert history: every decoded frame is logged to
logs/meshcore-YYYY-MM-DD.jsonl (see framelog.py), so past
ADVERT positions of the same node form a trail on the route
map when the log has them.
"""
import glob
import json
import math
import os

from .config import APP_DIR

LOG_DIR = os.environ.get("BRICKSDR_MESHCORE_LOGS",
                         os.path.join(APP_DIR, "logs"))


def haversine_km(lat1, lon1, lat2, lon2):
    lat1, lon1, lat2, lon2 = map(math.radians,
                                 (lat1, lon1, lat2, lon2))
    h = (math.sin((lat2 - lat1) / 2) ** 2 +
         math.cos(lat1) * math.cos(lat2) *
         math.sin((lon2 - lon1) / 2) ** 2)
    return 6371.0 * 2 * math.asin(min(1.0, math.sqrt(h)))


def fmt_km(km):
    if km is None:
        return "?"
    return "%.1f km" % km if km >= 1 else "%d m" % round(km * 1000)


def _point(name, lat, lon, role, hash_="", ctype=None):
    return {"name": name, "lat": lat, "lon": lon, "role": role,
            "hash": hash_, "type": ctype}


def _resolve_point(contacts, prefix, role, types=None):
    """(point or None, missing-note or None) for a key/hash."""
    if not prefix:
        return None, None
    if contacts is None or not len(contacts):
        return None, "%s %s: no contacts loaded" % (role, prefix)
    found = contacts.candidates(prefix, types=types)
    if len(found) == 1:
        c = found[0]
        if c["lat"] is None:
            return None, "%s %s: position unknown" % (role,
                                                      c["name"])
        return _point(c["name"], c["lat"], c["lon"], role,
                      prefix, c["type"]), None
    if len(found) > 1:
        names = " / ".join(c["name"] for c in found[:4])
        return None, "%s %s ambiguous: %s" % (role, prefix, names)
    return None, "%s %s: not in contacts" % (role, prefix)


def advert_trail(pubkey, log_dir=None, limit=200):
    """Past ADVERT positions of one node from the frame logs,
    oldest first: [{ts, lat, lon}, ...] with duplicates removed."""
    if not pubkey:
        return []
    log_dir = log_dir or LOG_DIR
    trail = []
    try:
        files = sorted(glob.glob(os.path.join(
            log_dir, "meshcore-*.jsonl")))[-14:]
    except OSError:
        return []
    for path in files:
        try:
            with open(path, encoding="utf-8") as f:
                for line in f:
                    if pubkey[:16] not in line:
                        continue
                    try:
                        rec = json.loads(line)
                    except ValueError:
                        continue
                    adv = rec.get("advert") or {}
                    if adv.get("pubkey") != pubkey:
                        continue
                    if adv.get("lat") is None:
                        continue
                    pos = (round(adv["lat"], 6),
                           round(adv["lon"], 6))
                    if trail and (trail[-1]["lat"],
                                  trail[-1]["lon"]) == pos:
                        continue
                    trail.append({"ts": rec.get("ts", ""),
                                  "lat": pos[0], "lon": pos[1]})
        except OSError:
            continue
    return trail[-limit:]


def build_route(frame, contacts, log_dir=None):
    """Frame dict (meshcore.parse_packet + decoder fields) ->
    route dict for the map screen:
      points   ordered [{name, lat, lon, role, hash, type}]
      segments [km between consecutive points]
      total_km sum of segments
      missing  notes for nodes without a usable position
      trail    past advert positions of the sender
      title    one-line summary
    """
    points, missing = [], []
    advert = frame.get("advert") or {}

    # --- sender ---
    sender = None
    if advert.get("lat") is not None:
        sender = _point(advert.get("name") or
                        frame.get("sender_label") or "advert",
                        advert["lat"], advert["lon"], "sender",
                        (advert.get("pubkey") or "")[:8])
    elif frame.get("sender_key"):
        sender, note = _resolve_point(contacts,
                                      frame["sender_key"],
                                      "sender")
        if note:
            missing.append(note)
    elif frame.get("src_hash"):
        sender, note = _resolve_point(contacts, frame["src_hash"],
                                      "sender")
        if sender:
            # 1-byte hash: unique in the book, but the real
            # sender may simply not be in the book
            sender["name"] += " ?"
        if note:
            missing.append(note)
    elif frame.get("channel_hash"):
        # decrypted channel frame: sender name is in the text;
        # place it only when exactly one contact has that name
        name = frame.get("channel_sender") or ""
        placed = False
        if name and contacts is not None:
            named = [c for c in contacts.contacts
                     if c["name"].lower() == name.lower()
                     and c["lat"] is not None]
            if len(named) == 1:
                c = named[0]
                sender = _point(c["name"] + " ?", c["lat"],
                                c["lon"], "sender", "", c["type"])
                placed = True
        if not placed:
            missing.append(
                "sender %s on %s: position unknown"
                % (name or "?", frame.get("channel_name")
                   or ("channel " + frame["channel_hash"])))
    if sender:
        points.append(sender)

    # --- relays from the path ---
    for h in frame.get("path") or []:
        pt, note = _resolve_point(contacts, h, "relay",
                                  types=(2, 3))
        if pt:
            if not points or (pt["lat"], pt["lon"]) != \
                    (points[-1]["lat"], points[-1]["lon"]):
                points.append(pt)
        elif note:
            missing.append(note)

    # --- destination ---
    if frame.get("dest_hash"):
        pt, note = _resolve_point(contacts, frame["dest_hash"],
                                  "dest")
        if pt:
            pt["name"] += " ?"      # 1-byte hash, see sender
            if not points or (pt["lat"], pt["lon"]) != \
                    (points[-1]["lat"], points[-1]["lon"]):
                points.append(pt)
        elif note:
            missing.append(note)

    # --- received here (home) ---
    origin = contacts.origin if contacts is not None else None
    if origin:
        home = _point("HOME %s" % origin["name"], origin["lat"],
                      origin["lon"], "receiver")
        if not points or (home["lat"], home["lon"]) != \
                (points[-1]["lat"], points[-1]["lon"]):
            points.append(home)

    segments = [haversine_km(a["lat"], a["lon"],
                             b["lat"], b["lon"])
                for a, b in zip(points, points[1:])]
    trail = advert_trail(advert.get("pubkey") or
                         frame.get("sender_key") or "",
                         log_dir=log_dir)
    # the current advert position is the trail head, not history
    if trail and sender and frame.get("type") == "ADVERT":
        trail = [t for t in trail
                 if (t["lat"], t["lon"]) !=
                 (round(sender["lat"], 6),
                  round(sender["lon"], 6))]
    names = " > ".join(p["name"] for p in points)
    title = "%s %s %s" % (frame.get("when", ""), frame.get("type", ""),
                          frame.get("route", ""))
    return {"points": points, "segments": segments,
            "total_km": sum(segments), "missing": missing,
            "trail": trail, "title": title.strip(),
            "names": names}
