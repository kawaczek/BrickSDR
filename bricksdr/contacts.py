# -*- coding: utf-8 -*-
"""BrickSDR — MeshCore contact book for the decoder screen.

The contact list is the operator's own network data, so it lives
in a local file (meshcore-contacts.json in the app directory,
gitignored) and never in the public repo — the repo only ships
meshcore-contacts.example.json with the format.  Generate the
real file from a MeshCore service contacts.json with
tools/export_meshcore_contacts.py.

Format:
  {"origin": {"name": "home", "lat": 52.72, "lon": 15.24},
   "contacts": [{"name": "FG-ZAW01-RPT", "type": 2,
                 "key": "839ab2a4...", "lat": 52.7234,
                 "lon": 15.2451, "last_advert": 1797164239}, ...]}

"key" may be a full public key or just a prefix (e.g. the
operator's own companion, which is not in its own contact list).
"origin" is optional and only used for distances.  Types follow
MeshCore: 1 companion, 2 repeater, 3 room, 4 sensor.

Addressing note: MeshCore dest/src hashes are the first byte of
the public key and path hashes are the first 1-4 bytes, so a
1-byte hash often matches several contacts.  resolve() reports
that honestly ("73 x4") instead of guessing a name; 2-3 byte
path hashes and full advert/ANON_REQ keys resolve uniquely.
"""
import json
import math
import os

from .config import APP_DIR

CONTACTS_PATH = os.environ.get(
    "BRICKSDR_MESHCORE_CONTACTS",
    os.path.join(APP_DIR, "meshcore-contacts.json"))

CONTACT_TYPES = {0: "node", 1: "companion", 2: "repeater",
                 3: "room", 4: "sensor"}
# filter tabs for the contacts screen: (type or None for all, label)
CONTACT_FILTERS = [(None, "All"), (1, "Companion"), (2, "Repeater"),
                   (3, "Room"), (4, "Sensor")]


def _pos(lat, lon):
    try:
        lat, lon = float(lat), float(lon)
    except (TypeError, ValueError):
        return None, None
    if not lat and not lon:            # MeshCore "no position"
        return None, None
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        return None, None
    return lat, lon


def _norm(entry):
    if not isinstance(entry, dict):
        return None
    key = str(entry.get("key") or entry.get("public_key") or "")
    key = "".join(c for c in key.lower() if c in "0123456789abcdef")
    if len(key) < 2:
        return None
    name = str(entry.get("name") or entry.get("adv_name") or "").strip()
    # DejaVu on the Brick has no emoji/dingbat glyphs — they would
    # draw as tofu boxes, so drop them from display names
    name = "".join(c for c in name
                   if (ord(c) < 0x2600 or 0x27C0 <= ord(c) < 0x1F000)
                   and not 0xFE00 <= ord(c) <= 0xFE0F
                   and ord(c) not in (0x200D, 0x2122))
    name = " ".join(name.split())
    try:
        ctype = int(entry.get("type", 0))
    except (TypeError, ValueError):
        ctype = 0
    lat, lon = _pos(entry.get("lat", entry.get("adv_lat")),
                    entry.get("lon", entry.get("adv_lon")))
    try:
        last = int(entry.get("last_advert") or 0)
    except (TypeError, ValueError):
        last = 0
    return {"name": name or ("node %s" % key[:8]), "type": ctype,
            "key": key, "lat": lat, "lon": lon, "last_advert": last}


class ContactBook:
    """Local MeshCore contacts: lookup by key prefix / path hash."""

    def __init__(self, path=None):
        self.path = path or CONTACTS_PATH
        self.contacts = []
        self.origin = None             # {"name","lat","lon"} or None
        self.error = ""
        self._mtime = None
        self.reload(force=True)

    def reload(self, force=False):
        """(Re)load the file when it changed; never raises."""
        try:
            mtime = os.path.getmtime(self.path)
        except OSError:
            if force or self._mtime is not None:
                self.contacts, self.origin = [], None
                self.error = "no meshcore-contacts.json"
                self._mtime = None
            return False
        if not force and mtime == self._mtime:
            return False
        try:
            with open(self.path, encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError) as e:
            self.error = str(e)
            return False
        if isinstance(data, list):
            entries, origin = data, None
        else:
            entries = data.get("contacts") or []
            origin = data.get("origin")
        contacts = [c for c in (_norm(e) for e in entries) if c]
        # one entry per key prefix identity, longest key wins
        by_key = {}
        for c in contacts:
            old = by_key.get(c["key"])
            if old is None or c["last_advert"] > old["last_advert"]:
                by_key[c["key"]] = c
        self.contacts = sorted(by_key.values(),
                               key=lambda c: c["name"].lower())
        self.origin = None
        if isinstance(origin, dict):
            lat, lon = _pos(origin.get("lat"), origin.get("lon"))
            if lat is not None:
                self.origin = {"name": str(origin.get("name") or "origin"),
                               "lat": lat, "lon": lon}
        self.error = ""
        self._mtime = mtime
        return True

    def __len__(self):
        return len(self.contacts)

    def counts(self):
        out = {}
        for c in self.contacts:
            out[c["type"]] = out.get(c["type"], 0) + 1
        return out

    def filtered(self, ctype=None, recent_first=False):
        items = [c for c in self.contacts
                 if ctype is None or c["type"] == ctype]
        if recent_first:
            items.sort(key=lambda c: (-c["last_advert"],
                                      c["name"].lower(), c["key"]))
        else:
            items.sort(key=lambda c: (c["name"].lower(), c["key"]))
        return items

    def matches(self, prefix, types=None):
        """Contacts whose key starts with prefix (or whose stored
        prefix starts the given full key)."""
        prefix = "".join(c for c in str(prefix).lower()
                         if c in "0123456789abcdef")
        if len(prefix) < 2:
            return []
        out = []
        for c in self.contacts:
            if types is not None and c["type"] not in types:
                continue
            if c["key"].startswith(prefix) or \
                    prefix.startswith(c["key"]):
                out.append(c)
        # longest stored key = most specific match first
        out.sort(key=lambda c: -len(c["key"]))
        return out

    def resolve(self, prefix, types=None):
        """(contact or None, match count).  A name is only returned
        when the prefix identifies exactly one contact."""
        found = self.matches(prefix, types=types)
        if len(found) == 1:
            return found[0], 1
        return None, len(found)

    def label(self, prefix, types=None):
        """Display label for a hash: node name when unique,
        'ab x3' when ambiguous, the hash itself when unknown."""
        contact, n = self.resolve(prefix, types=types)
        if contact is not None:
            return contact["name"]
        if n > 1:
            return "%s x%d" % (prefix, n)
        return str(prefix)

    def candidates(self, prefix, types=None):
        """Ambiguous-hash candidates, nearest to origin first,
        then most recently advertised — for the frame detail line
        when a 1-byte hash matches several contacts."""
        found = self.matches(prefix, types=types)
        def rank(c):
            dist = self.distance_km(c)
            return (dist is None, dist or 0.0, -c["last_advert"])
        return sorted(found, key=rank)

    def distance_km(self, contact):
        if not self.origin or contact.get("lat") is None:
            return None
        lat1, lon1 = math.radians(self.origin["lat"]), \
            math.radians(self.origin["lon"])
        lat2, lon2 = math.radians(contact["lat"]), \
            math.radians(contact["lon"])
        h = (math.sin((lat2 - lat1) / 2) ** 2 +
             math.cos(lat1) * math.cos(lat2) *
             math.sin((lon2 - lon1) / 2) ** 2)
        return 6371.0 * 2 * math.asin(min(1.0, math.sqrt(h)))

    def describe(self, contact):
        """'repeater, 1.2 km' / 'companion, 52.72340, 15.24510'."""
        parts = [CONTACT_TYPES.get(contact["type"],
                                   "type %d" % contact["type"])]
        dist = self.distance_km(contact)
        if dist is not None:
            parts.append("%.1f km" % dist if dist >= 1
                         else "%d m" % round(dist * 1000))
        elif contact.get("lat") is not None:
            parts.append("%.5f, %.5f" % (contact["lat"],
                                         contact["lon"]))
        return ", ".join(parts)
