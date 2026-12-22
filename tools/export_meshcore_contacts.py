#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Export MeshCore contacts to BrickSDR's meshcore-contacts.json.

Reads a MeshCore service contacts.json (list of contacts with
public_key/type/adv_name/adv_lat/adv_lon/last_advert) and writes
the compact BrickSDR format.  The output is the operator's own
network data: keep it on the device, it is gitignored and must
not be committed to the public repo.

Examples:
  export_meshcore_contacts.py ~/meshcore/data/contacts.json \
      -o /userdata/system/apps/rtlsdr/meshcore-contacts.json \
      --self-name Leszy --self-key-prefix 7383deda \
      --origin-name FG-ZAW01-RPT

--self-* adds the operator's own companion (not present in its
own contact list) so its frames resolve to a name; a key prefix
is enough.  --origin-name picks a contact whose position is the
reference point for distances on the decoder/contacts screens.
"""
import argparse
import json
import sys


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("source", help="MeshCore contacts.json")
    ap.add_argument("-o", "--output", default="meshcore-contacts.json")
    ap.add_argument("--self-name", default="")
    ap.add_argument("--self-key-prefix", default="")
    ap.add_argument("--self-type", type=int, default=1)
    ap.add_argument("--origin-name", default="",
                    help="contact name used as distance origin")
    args = ap.parse_args()

    with open(args.source, encoding="utf-8") as f:
        raw = json.load(f)
    entries = raw if isinstance(raw, list) else raw.get("contacts", [])
    contacts = []
    for e in entries:
        key = str(e.get("public_key") or e.get("key") or "").lower()
        if len(key) < 2:
            continue
        lat = e.get("adv_lat", e.get("lat")) or None
        lon = e.get("adv_lon", e.get("lon")) or None
        contacts.append({
            "name": e.get("adv_name") or e.get("name") or key[:8],
            "type": int(e.get("type", 0)),
            "key": key,
            "lat": lat, "lon": lon,
            "last_advert": int(e.get("last_advert") or 0),
        })
    if args.self_name and args.self_key_prefix:
        prefix = args.self_key_prefix.lower()
        if not any(c["key"].startswith(prefix) for c in contacts):
            contacts.append({"name": args.self_name,
                             "type": args.self_type, "key": prefix,
                             "lat": None, "lon": None,
                             "last_advert": 0})
    out = {"contacts": contacts}
    if args.origin_name:
        for c in contacts:
            if c["name"] == args.origin_name and c["lat"]:
                out["origin"] = {"name": c["name"], "lat": c["lat"],
                                 "lon": c["lon"]}
                break
        else:
            print("warning: origin %r not found / no position"
                  % args.origin_name, file=sys.stderr)
    with open(args.output, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=1)
        f.write("\n")
    counts = {}
    for c in contacts:
        counts[c["type"]] = counts.get(c["type"], 0) + 1
    print("wrote %s: %d contacts %s" % (args.output, len(contacts),
                                        counts))
    return 0


if __name__ == "__main__":
    sys.exit(main())
