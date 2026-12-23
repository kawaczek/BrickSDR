# -*- coding: utf-8 -*-
"""BrickSDR — offline map: local OSM tiles + MeshCore points.

Tiles live in maps/tiles.zip (or loose maps/<z>/<x>/<y>.png)
next to the app, downloaded once with
tools/download_map_tiles.py and gitignored — the map screen
never touches the network.  A single zip matters on the Brick:
the exFAT card has 128 KiB clusters, so ~1100 loose tile files
would allocate ~150 MB for 7 MB of PNGs.  Coverage is zoom 8-10 for
western Poland, 11-15 around contacts, 13-17 over Gorzow down
to street level (z15-17 rendered from z14 vector data, see
tools/download_map_tiles.py); where a tile is missing the
parent tile is scaled up, so panning outside the detailed area
still shows a softer map instead of holes.  Without any tiles the screen
still draws the points on a plain background with a hint.

Points come from the local contact book (meshcore-contacts.json,
positions from adverts).  This is the operator's private
handheld, so every type can be shown; the default filter is
repeaters, companions/rooms/sensors get their own colors.
Attribution drawn on the map screen: OpenFreeMap
(c) OpenMapTiles, data (c) OpenStreetMap contributors (ODbL).
"""
import io
import math
import os
import zipfile

import pygame

from .config import APP_DIR

MAP_DIR = os.environ.get("BRICKSDR_MAP_TILES",
                         os.path.join(APP_DIR, "maps"))
TILE = 256
ZOOM_MIN, ZOOM_MAX = 8, 17
# filter tabs: (contact type or None for all, label); repeaters
# first — that is the default view
MAP_FILTERS = [(2, "Repeater"), (None, "All"), (1, "Companion"),
               (3, "Room"), (4, "Sensor")]
TYPE_COLORS = {1: (64, 170, 255),      # companion: blue
               2: (63, 200, 90),       # repeater: green
               3: (255, 150, 40),      # room: orange
               4: (200, 120, 255)}     # sensor: violet
HOME_COLOR = (255, 64, 64)


def latlon_to_world(lat, lon, zoom):
    """Web-Mercator world pixel coordinates at a zoom level."""
    scale = TILE * (1 << zoom)
    x = (lon + 180.0) / 360.0 * scale
    r = math.radians(max(-85.05, min(85.05, lat)))
    y = (1.0 - math.log(math.tan(r) + 1.0 / math.cos(r))
         / math.pi) / 2.0 * scale
    return x, y


def world_to_latlon(x, y, zoom):
    scale = TILE * (1 << zoom)
    lon = x / scale * 360.0 - 180.0
    n = math.pi * (1.0 - 2.0 * y / scale)
    lat = math.degrees(math.atan(math.sinh(n)))
    return lat, lon


def meters_per_pixel(lat, zoom):
    return 156543.03 * math.cos(math.radians(lat)) / (1 << zoom)


class TileStore:
    """Local tile files with a small surface cache.  get() returns
    a 256x256 surface for (z, x, y): the tile itself, a scaled-up
    crop of an ancestor tile, or None when nothing covers it."""

    def __init__(self, root=None):
        self.root = root or MAP_DIR
        self._cache = {}
        self._missing = set()
        self._zip = None
        self._zip_names = {}
        zip_path = self.root if self.root.endswith(".zip") \
            else os.path.join(self.root, "tiles.zip")
        if os.path.isfile(zip_path):
            try:
                self._zip = zipfile.ZipFile(zip_path)
                for name in self._zip.namelist():
                    # accept "11/1108/674.png" and "maps/11/..."
                    parts = name.split("/")
                    if len(parts) >= 3 and parts[-1].endswith(".png"):
                        key = "/".join(parts[-3:])
                        self._zip_names[key] = name
            except (OSError, zipfile.BadZipFile):
                self._zip = None

    def _path(self, z, x, y):
        return os.path.join(self.root, str(z), str(x),
                            "%d.png" % y)

    def has_tiles(self):
        if self._zip_names:
            return True
        for z in range(ZOOM_MIN, ZOOM_MAX + 1):
            if os.path.isdir(os.path.join(self.root, str(z))):
                return True
        return False

    def _load(self, z, x, y):
        key = (z, x, y)
        surf = self._cache.get(key)
        if surf is not None:
            return surf
        if key in self._missing:
            return None
        try:
            name = self._zip_names.get("%d/%d/%d.png" % (z, x, y))
            if name is not None:
                surf = pygame.image.load(
                    io.BytesIO(self._zip.read(name)))
            else:
                surf = pygame.image.load(self._path(z, x, y))
            if surf.get_size() != (TILE, TILE):
                surf = pygame.transform.scale(surf, (TILE, TILE))
            try:
                surf = surf.convert()
            except pygame.error:
                pass        # no display surface (selftest)
        except (pygame.error, OSError, KeyError,
                zipfile.BadZipFile):
            self._missing.add(key)
            return None
        if len(self._cache) > 96:
            self._cache.clear()
        self._cache[key] = surf
        return surf

    def get(self, z, x, y):
        surf = self._load(z, x, y)
        if surf is not None:
            return surf
        # scale up the nearest ancestor tile that exists
        for dz in range(1, z - ZOOM_MIN + 2):
            az = z - dz
            if az < 0:
                break
            ax, ay = x >> dz, y >> dz
            parent = self._load(az, ax, ay)
            if parent is None:
                continue
            size = TILE >> dz
            if size < 1:
                break
            sub = parent.subsurface(
                ((x - (ax << dz)) * size, (y - (ay << dz)) * size,
                 size, size))
            scaled = pygame.transform.scale(sub, (TILE, TILE))
            if len(self._cache) > 96:
                self._cache.clear()
            self._cache[(z, x, y)] = scaled
            return scaled
        return None


class MapView:
    """Map state: center, zoom, type filter, selected point."""

    def __init__(self, contacts):
        self.contacts = contacts
        self.tiles = TileStore()
        self.lat, self.lon = 52.7234, 15.2451   # Gorzow default
        self.zoom = 11
        self.filter_idx = 0                     # repeaters
        self.selected = None                    # contact dict
        self.detail_open = False
        self.return_to = "menu"
        self.route = None       # route dict (route.py) or None
        self.live_provider = None   # callable -> live points (ADS-B)
        self.live_title = ""

    def open(self, return_to, center=None):
        self.contacts.reload()
        self.return_to = return_to
        self.route = None
        self.live_provider = None
        if center is not None:
            self.lat, self.lon = center
            if self.zoom < 13:
                self.zoom = 14      # a node deserves street zoom
        elif self.contacts.origin:
            self.lat = self.contacts.origin["lat"]
            self.lon = self.contacts.origin["lon"]
        self.detail_open = False
        self.selected = self.nearest()

    def open_live(self, return_to, provider, title, zoom=9):
        """Live-points mode (ADS-B aircraft): provider() returns
        fresh point dicts (name/lat/lon/detail/trail) on every
        draw, so planes move on the offline map while the decoder
        keeps running behind it."""
        self.return_to = return_to
        self.route = None
        self.live_provider = provider
        self.live_title = title
        self.detail_open = False
        pts = provider()
        if pts:
            self.lat = sum(p["lat"] for p in pts) / len(pts)
            self.lon = sum(p["lon"] for p in pts) / len(pts)
        self.zoom = zoom
        self.selected = self.nearest()

    def open_route(self, route, return_to, view_w=1024,
                   view_h=656):
        """Route mode: fit the route points (and advert trail)
        into the view at the highest zoom that holds them."""
        self.contacts.reload()
        self.return_to = return_to
        self.route = route
        self.live_provider = None
        self.detail_open = False
        pts = [(p["lat"], p["lon"]) for p in route["points"]]
        pts += [(t["lat"], t["lon"]) for t in route.get("trail")
                or []]
        if not pts:
            self.selected = None
            return
        if len(pts) == 1:
            self.lat, self.lon = pts[0]
            self.zoom = 15
        else:
            for zoom in range(ZOOM_MAX, ZOOM_MIN - 1, -1):
                xs, ys = zip(*(latlon_to_world(lat, lon, zoom)
                               for lat, lon in pts))
                if (max(xs) - min(xs) <= view_w - 300
                        and max(ys) - min(ys) <= view_h - 280):
                    break
            self.zoom = zoom
            cx = (min(xs) + max(xs)) / 2
            cy = (min(ys) + max(ys)) / 2
            # keep points clear of the status box / attribution
            top = min(ys) - cy + view_h / 2
            bottom = max(ys) - cy + view_h / 2
            if top < 110:
                cy -= 110 - top
            elif bottom > view_h - 80:
                cy += bottom - (view_h - 80)
            self.lat, self.lon = world_to_latlon(cx, cy, zoom)
        self.selected = self.nearest_route_point()

    def nearest_route_point(self):
        if not self.route or not self.route["points"]:
            return None
        cx, cy = latlon_to_world(self.lat, self.lon, self.zoom)
        best, best_d = None, None
        for p in self.route["points"]:
            x, y = latlon_to_world(p["lat"], p["lon"], self.zoom)
            d = (x - cx) ** 2 + (y - cy) ** 2
            if best_d is None or d < best_d:
                best, best_d = p, d
        return best

    def filter_type(self):
        return MAP_FILTERS[self.filter_idx][0]

    def points(self):
        """Contacts with a position, honoring the type filter
        (or the live provider's points in ADS-B map mode)."""
        if self.live_provider is not None:
            return self.live_provider()
        ctype = self.filter_type()
        return [c for c in self.contacts.contacts
                if c["lat"] is not None
                and (ctype is None or c["type"] == ctype)]

    def home(self):
        """(lat, lon, name) of the home/origin point, or None."""
        origin = self.contacts.origin
        if origin:
            return origin["lat"], origin["lon"], origin["name"]
        return None

    def pan(self, dx, dy, view_w, view_h):
        """D-pad pan by a quarter screen (dx right, dy up)."""
        cx, cy = latlon_to_world(self.lat, self.lon, self.zoom)
        cx += dx * view_w // 4
        cy -= dy * view_h // 4
        self.lat, self.lon = world_to_latlon(cx, cy, self.zoom)
        self.lat = max(-85.0, min(85.0, self.lat))
        self.lon = max(-180.0, min(180.0, self.lon))
        if not self.detail_open:
            self.selected = (self.nearest_route_point()
                             if self.route else self.nearest())

    def set_zoom(self, delta):
        self.zoom = max(ZOOM_MIN, min(ZOOM_MAX, self.zoom + delta))
        if not self.detail_open:
            self.selected = (self.nearest_route_point()
                             if self.route else self.nearest())

    def cycle_filter(self):
        if self.route or self.live_provider is not None:
            return              # route/live mode: filter n/a
        self.filter_idx = (self.filter_idx + 1) % len(MAP_FILTERS)
        self.selected = self.nearest()
        self.detail_open = False

    def nearest(self):
        """Visible point nearest to the map center (for A)."""
        best, best_d = None, None
        cx, cy = latlon_to_world(self.lat, self.lon, self.zoom)
        for c in self.points():
            x, y = latlon_to_world(c["lat"], c["lon"], self.zoom)
            d = (x - cx) ** 2 + (y - cy) ** 2
            if best_d is None or d < best_d:
                best, best_d = c, d
        return best

    def project(self, lat, lon, view_w, view_h):
        """Lat/lon -> screen xy for a view_w x view_h map area."""
        cx, cy = latlon_to_world(self.lat, self.lon, self.zoom)
        x, y = latlon_to_world(lat, lon, self.zoom)
        return (x - cx + view_w / 2.0, y - cy + view_h / 2.0)
