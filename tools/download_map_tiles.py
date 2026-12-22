#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Download offline map tiles for the BrickSDR MeshCore map.

Tiles land in <output>/<z>/<x>/<y>.png (default: maps/ next to
the app) and are read locally by bricksdr/mapview.py — the map
screen itself never touches the network.  Tile files are NOT
committed to the repo (maps/ is gitignored); run this once on a
machine with internet, then copy maps/ to the device:

  tools/download_map_tiles.py --contacts meshcore-contacts.json \
      -o /userdata/system/apps/rtlsdr/maps --zip

--zip packs the tiles into <output>/tiles.zip (one file: the
Brick's exFAT card would allocate ~150 MB of clusters for the
~1100 loose PNGs).  The app reads tiles.zip or loose files.

Default coverage (western Poland, where the operator's contacts
live): zoom 8-10 for the whole region, zoom 11 around every
contact with a position (plus the neighbouring tiles), zoom 12
around Gorzow Wielkopolski and on contact tiles.  Where a tile
is missing the app scales up the parent tile, so panning outside
the detailed area still shows a (softer) map.

Source: OpenFreeMap vector tiles (OpenMapTiles schema), rendered
to PNG locally by tools/mvt_render.py (needs Pillow).  The
tile.openstreetmap.org raster server blocks bulk/offline
downloads, so it is deliberately not used.  OpenFreeMap allows
offline downloads of up to 3000 tiles / 50 MB with at most 4
parallel requests and a unique User-Agent — the default plan
(~1100 tiles) stays inside that; this script sends an
identifying User-Agent, uses 4 workers, rate-limits overall and
skips tiles already on disk.  Attribution (shown in the app):
OpenFreeMap (c) OpenMapTiles, data (c) OpenStreetMap
contributors (ODbL).
"""
import argparse
import json
import math
import os
import sys
import threading
import time
import urllib.request
import zipfile
from concurrent.futures import ThreadPoolExecutor

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from mvt_render import render_tile  # noqa: E402

# region bbox: lat_min, lat_max, lon_min, lon_max
REGION = (49.9, 53.0, 12.9, 19.8)
# detailed bbox around Gorzow Wielkopolski
GORZOW = (52.55, 52.90, 14.90, 15.60)
USER_AGENT = ("BrickSDR/1.0 (offline map for a personal handheld; "
              "https://github.com/kawaczek/BrickSDR)")


def tile_x(lon, z):
    return int((lon + 180.0) / 360.0 * (1 << z))


def tile_y(lat, z):
    r = math.radians(max(-85.05, min(85.05, lat)))
    return int((1.0 - math.log(math.tan(r) + 1.0 / math.cos(r))
                / math.pi) / 2.0 * (1 << z))


def bbox_tiles(bbox, z):
    lat_min, lat_max, lon_min, lon_max = bbox
    out = set()
    for x in range(tile_x(lon_min, z), tile_x(lon_max, z) + 1):
        for y in range(tile_y(lat_max, z), tile_y(lat_min, z) + 1):
            out.add((z, x, y))
    return out


def contact_tiles(contacts_path, z, ring):
    with open(contacts_path, encoding="utf-8") as f:
        data = json.load(f)
    entries = data if isinstance(data, list) \
        else data.get("contacts") or []
    out = set()
    for c in entries:
        lat = c.get("lat", c.get("adv_lat"))
        lon = c.get("lon", c.get("adv_lon"))
        if not lat or not lon:
            continue
        x, y = tile_x(float(lon), z), tile_y(float(lat), z)
        for dx in range(-ring, ring + 1):
            for dy in range(-ring, ring + 1):
                out.add((z, x + dx, y + dy))
    return out


def plan(contacts_path):
    tiles = set()
    for z in (8, 9, 10):
        tiles |= bbox_tiles(REGION, z)
    if contacts_path:
        tiles |= contact_tiles(contacts_path, 11, ring=1)
        tiles |= contact_tiles(contacts_path, 12, ring=0)
    else:
        tiles |= bbox_tiles(GORZOW, 11)
    tiles |= bbox_tiles(GORZOW, 12)
    return sorted(tiles)


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("-o", "--output", default="maps",
                    help="tile directory (default: maps/)")
    ap.add_argument("--contacts", default="",
                    help="meshcore-contacts.json: zoom 11/12 "
                         "tiles around contacts with positions")
    ap.add_argument("--rate", type=float, default=8.0,
                    help="max downloads per second (default 8)")
    ap.add_argument("--force", action="store_true",
                    help="re-download tiles already on disk")
    ap.add_argument("--zip", action="store_true",
                    help="pack tiles into <output>/tiles.zip")
    ap.add_argument("--dry-run", action="store_true",
                    help="only print the tile plan")
    args = ap.parse_args()

    tiles = plan(args.contacts or None)
    by_zoom = {}
    for z, _x, _y in tiles:
        by_zoom[z] = by_zoom.get(z, 0) + 1
    print("plan: %d tiles %s -> %s" % (len(tiles), by_zoom,
                                       args.output))
    if args.dry_run:
        return 0
    # overall rate limit shared by the worker threads: each
    # download reserves the next slot, so --rate is the total
    # request rate, not per-connection
    lock = threading.Lock()
    next_slot = [0.0]
    interval = 1.0 / max(0.1, args.rate)

    def fetch(tile):
        z, x, y = tile
        path = os.path.join(args.output, str(z), str(x),
                            "%d.png" % y)
        if not args.force and os.path.isfile(path) and os.path.getsize(path) > 0:
            return "skip", os.path.getsize(path), ""
        with lock:
            slot = max(time.time(), next_slot[0])
            next_slot[0] = slot + interval
        wait = slot - time.time()
        if wait > 0:
            time.sleep(wait)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        url = ("https://tiles.openfreemap.org/planet/latest/"
               "%d/%d/%d.pbf" % (z, x, y))
        req = urllib.request.Request(
            url, headers={"User-Agent": USER_AGENT})
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                data = resp.read()
        except Exception as e:                     # noqa: BLE001
            return "fail", 0, "%s: %s" % (url, e)
        try:
            data = render_tile(data, z)
        except Exception as e:                     # noqa: BLE001
            return "fail", 0, "%s: render failed: %s" % (url, e)
        with open(path, "wb") as f:
            f.write(data)
        return "done", len(data), ""

    done = skipped = failed = 0
    total_bytes = 0
    with ThreadPoolExecutor(max_workers=4) as pool:
        for status, size, err in pool.map(fetch, tiles):
            total_bytes += size
            if status == "done":
                done += 1
                if done % 100 == 0:
                    print("  %d downloaded, %d skipped, %d failed"
                          % (done, skipped, failed), flush=True)
            elif status == "skip":
                skipped += 1
            else:
                failed += 1
                print("FAIL %s" % err, file=sys.stderr)
    print("done: %d downloaded, %d already present, %d failed; "
          "%.1f MB in %s" % (done, skipped, failed,
                             total_bytes / 1e6, args.output))
    if args.zip and not failed:
        zip_path = os.path.join(args.output, "tiles.zip")
        with zipfile.ZipFile(zip_path, "w",
                             zipfile.ZIP_STORED) as zf:
            for z, x, y in tiles:
                path = os.path.join(args.output, str(z), str(x),
                                    "%d.png" % y)
                if os.path.isfile(path):
                    zf.write(path, "%d/%d/%d.png" % (z, x, y))
        print("packed %s (%.1f MB) — copy just this file to "
              "maps/ on the device"
              % (zip_path, os.path.getsize(zip_path) / 1e6))
    print("OpenFreeMap (c) OpenMapTiles, data (c) OpenStreetMap "
          "contributors (ODbL).")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
