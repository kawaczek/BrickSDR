# -*- coding: utf-8 -*-
"""Minimal Mapbox Vector Tile (OpenMapTiles schema) renderer.

Used by download_map_tiles.py to turn OpenFreeMap vector tiles
into plain 256x256 PNGs the Brick can blit without a GL stack.
Deliberately small: land/water/landcover fills, roads with
casing, boundaries and place labels — enough to read a map and
see where the MeshCore nodes are.  Requires Pillow.

OpenFreeMap planet tiles stop at zoom 14 (z15+ answers empty),
but the z14 vector data already carries buildings, street
names, house numbers and POIs, so zooms 15-17 are rendered by
subdividing a z14 tile: render_tile(data, 16, sub=(dx, dy))
draws the (dx, dy) sixteenth of the z14 tile at street level.

MVT is protobuf; decoded here by hand (varint fields) so the
tool needs no protobuf/mapbox dependencies.
"""
import io
import math

from PIL import Image, ImageDraw, ImageFont

SS = 2                      # supersample factor (antialiasing)
SIZE = 256 * SS

LAND = (238, 242, 228)
WATER = (168, 208, 240)
LANDCOVER = {
    "wood": (196, 224, 180), "forest": (196, 224, 180),
    "grass": (216, 236, 192), "meadow": (216, 236, 192),
    "wetland": (200, 228, 210), "sand": (240, 232, 200),
    "rock": (220, 216, 208), "ice": (240, 248, 252),
}
LANDUSE = {
    "residential": (242, 232, 216), "industrial": (232, 220, 200),
    "commercial": (240, 224, 208), "cemetery": (210, 230, 200),
    "hospital": (244, 224, 224), "school": (240, 232, 210),
    "military": (228, 222, 200), "railway": (230, 226, 218),
}
ROAD_STYLE = {              # class -> (casing, fill, width@z12)
    "motorway": ((200, 130, 80), (250, 180, 110), 7),
    "trunk": ((200, 140, 90), (250, 200, 130), 6),
    "primary": ((190, 160, 90), (252, 222, 150), 5),
    "secondary": ((180, 170, 140), (250, 240, 200), 4),
    "tertiary": ((185, 185, 175), (255, 255, 250), 3),
    "minor": ((195, 195, 190), (255, 255, 255), 2),
    "service": ((205, 205, 200), (255, 255, 255), 1),
    "track": ((200, 185, 160), (245, 238, 220), 1),
    "path": ((200, 185, 160), (245, 238, 220), 1),
    "rail": ((150, 150, 155), (210, 210, 215), 2),
    "transit": ((150, 150, 155), (210, 210, 215), 2),
}
PLACE_RANK = {"city": 0, "town": 1, "village": 2, "suburb": 3,
              "hamlet": 4, "neighbourhood": 5, "isolated_dwelling": 6}
_FONTS = {}


def _font(size, bold=False):
    key = (size, bold)
    if key not in _FONTS:
        name = "DejaVuSans-Bold.ttf" if bold else "DejaVuSans.ttf"
        for base in ("/usr/share/fonts/truetype/dejavu/",
                     "/usr/share/fonts/"):
            try:
                _FONTS[key] = ImageFont.truetype(base + name, size)
                break
            except OSError:
                continue
        else:
            _FONTS[key] = ImageFont.load_default()
    return _FONTS[key]


# ---------- protobuf / MVT decoding ----------
def _varint(data, pos):
    result, shift = 0, 0
    while True:
        b = data[pos]
        pos += 1
        result |= (b & 0x7F) << shift
        if not b & 0x80:
            return result, pos
        shift += 7


def _fields(data):
    """Yield (field_number, wire_type, value) from a message."""
    pos, end = 0, len(data)
    while pos < end:
        key, pos = _varint(data, pos)
        num, wire = key >> 3, key & 7
        if wire == 0:
            value, pos = _varint(data, pos)
        elif wire == 2:
            length, pos = _varint(data, pos)
            value = data[pos:pos + length]
            pos += length
        elif wire == 5:
            value = data[pos:pos + 4]
            pos += 4
        elif wire == 1:
            value = data[pos:pos + 8]
            pos += 8
        else:
            break
        yield num, wire, value


def _packed(data):
    out, pos = [], 0
    while pos < len(data):
        value, pos = _varint(data, pos)
        out.append(value)
    return out


def _value(data):
    import struct
    for num, _wire, value in _fields(data):
        if num == 1:
            return value.decode("utf-8", "replace")
        if num == 2:
            return struct.unpack("<f", value)[0]
        if num == 3:
            return struct.unpack("<d", value)[0]
        if num in (4, 5):
            return value
        if num == 6:
            return (value >> 1) ^ -(value & 1)
        if num == 7:
            return bool(value)
    return None


def _geometry(cmds):
    """Geometry commands -> list of paths [(x, y), ...]."""
    paths, path = [], []
    x = y = 0
    i = 0
    while i < len(cmds):
        cmd = cmds[i] & 7
        count = cmds[i] >> 3
        i += 1
        if cmd in (1, 2):                    # MoveTo / LineTo
            for _ in range(count):
                dx = (cmds[i] >> 1) ^ -(cmds[i] & 1)
                dy = (cmds[i + 1] >> 1) ^ -(cmds[i + 1] & 1)
                i += 2
                x, y = x + dx, y + dy
                if cmd == 1:
                    if path:
                        paths.append(path)
                    path = [(x, y)]
                else:
                    path.append((x, y))
        elif cmd == 7:                       # ClosePath
            if path:
                if path[0] != path[-1]:
                    path.append(path[0])
                paths.append(path)
                path = []
    if path:
        paths.append(path)
    return paths


def decode_tile(data):
    """MVT bytes -> {layer_name: (extent, [feature, ...])} with
    feature = {"type": 1/2/3, "props": {...}, "paths": [...]}."""
    layers = {}
    for num, _wire, layer_data in _fields(data):
        if num != 3:
            continue
        name, extent, keys, values, raw_features = "", 4096, [], [], []
        for fnum, _w, value in _fields(layer_data):
            if fnum == 1:
                name = value.decode("utf-8", "replace")
            elif fnum == 2:
                raw_features.append(value)
            elif fnum == 3:
                keys.append(value.decode("utf-8", "replace"))
            elif fnum == 4:
                values.append(_value(value))
            elif fnum == 5:
                extent = value
        features = []
        for raw in raw_features:
            ftype, tags, geom = 0, [], []
            # Feature: id=1, tags=2 (packed), type=3, geometry=4
            for fnum, wire, value in _fields(raw):
                if fnum == 3:
                    ftype = value
                elif fnum == 2:
                    tags = _packed(value) if wire == 2 else [value]
                elif fnum == 4:
                    geom = _packed(value) if wire == 2 else [value]
            props = {}
            for i in range(0, len(tags) - 1, 2):
                if tags[i] < len(keys) and tags[i + 1] < len(values):
                    props[keys[tags[i]]] = values[tags[i + 1]]
            features.append({"type": ftype, "props": props,
                             "paths": _geometry(geom)})
        if name:
            layers[name] = (extent, features)
    return layers


# ---------- rendering ----------
def _scaled(paths, extent):
    k = SIZE / float(extent)
    return [[(x * k, y * k) for x, y in path] for path in paths]


def _fill(draw, paths, extent, color, hole_color=LAND):
    rings = [p for p in _scaled(paths, extent) if len(p) >= 3]
    # outer rings have positive signed area in tile coords
    # (y down); holes negative — fill outers, then punch holes
    def area(p):
        return sum((p[i][0] * p[i - 1][1] - p[i - 1][0] * p[i][1])
                   for i in range(len(p))) / 2.0
    for ring in rings:
        if area(ring) >= 0:
            draw.polygon(ring, fill=color)
    for ring in rings:
        if area(ring) < 0:
            draw.polygon(ring, fill=hole_color)


def _lines(draw, paths, extent, color, width):
    for path in _scaled(paths, extent):
        if len(path) >= 2:
            draw.line(path, fill=color, width=max(1, int(width)),
                      joint="curve")


def _subdivide(layers, sub, levels):
    """Crop/zoom decoded geometry to one sub-tile of the parent:
    sub=(dx, dy) in units of the sub-tile, levels = zoom steps
    above the parent (1 -> z15 quadrant, 3 -> z17).  Coordinates
    stay in parent extent units, just shifted and scaled, so the
    rest of the renderer does not care."""
    if not levels:
        return layers
    factor = 1 << levels
    out = {}
    for name, (extent, feats) in layers.items():
        step = extent / factor
        ox, oy = sub[0] * step, sub[1] * step
        new_feats = []
        for f in feats:
            paths = [[((x - ox) * factor, (y - oy) * factor)
                      for x, y in path] for path in f["paths"]]
            new_feats.append({"type": f["type"], "props": f["props"],
                              "paths": paths})
        out[name] = (extent, new_feats)
    return out



def _label_free(placed, rect):
    return not any(rect[0] < p[2] and rect[2] > p[0] and
                   rect[1] < p[3] and rect[3] > p[1] for p in placed)


def _street_labels(img, draw, layer, zoom, placed):
    """Street names along the longest segment of each named road
    (transportation_name), rotated to the road direction."""
    extent, feats = layer("transportation_name")
    k = SIZE / float(extent)
    major = ("motorway", "trunk", "primary", "secondary",
             "tertiary")
    cands = []
    for f in feats:
        cls = str(f["props"].get("class", ""))
        if zoom == 14 and cls not in major:
            continue
        name = str(f["props"].get("name:pl")
                   or f["props"].get("name") or "")
        if not name:
            continue
        best = None
        for path in f["paths"]:
            for a, b in zip(path, path[1:]):
                seg = math.hypot(b[0] - a[0], b[1] - a[1]) * k
                if best is None or seg > best[0]:
                    best = (seg, a, b)
        if best:
            cands.append((cls not in major, -best[0], name,
                          best[1], best[2], best[0]))
    font = _font(21 if zoom >= 16 else 20)
    for _minor, _neg, name, a, b, seg in sorted(cands):
        if len(placed) >= 40:
            break
        bbox = draw.textbbox((0, 0), name, font=font)
        w, h = bbox[2] - bbox[0], bbox[3] - bbox[1]
        if seg < w * 0.75:
            continue
        mx, my = (a[0] + b[0]) / 2 * k, (a[1] + b[1]) / 2 * k
        if not (0 <= mx <= SIZE and 0 <= my <= SIZE):
            continue
        rect = (mx - w / 2, my - h / 2, mx + w / 2, my + h / 2)
        if not _label_free(placed, rect):
            continue
        angle = math.degrees(math.atan2(-(b[1] - a[1]),
                                        b[0] - a[0]))
        if angle > 90:
            angle -= 180
        elif angle < -90:
            angle += 180
        label = Image.new("RGBA", (w + 8, h + 8), (0, 0, 0, 0))
        ld = ImageDraw.Draw(label)
        ld.text((4 - bbox[0], 4 - bbox[1]), name, font=font,
                fill=(70, 76, 88, 255), stroke_width=3,
                stroke_fill=(255, 255, 255, 220))
        label = label.rotate(angle, expand=True,
                             resample=Image.BICUBIC)
        img.paste(label, (int(mx - label.width / 2),
                          int(my - label.height / 2)), label)
        placed.append(rect)


def _poi_labels(draw, layer, zoom, placed):
    """Top-rank POI names at street zoom (rank 1 only, few)."""
    extent, feats = layer("poi")
    k = SIZE / float(extent)
    font = _font(19)
    drawn = 0
    for f in feats:
        if drawn >= 8 or len(placed) >= 44:
            break
        if f["props"].get("rank") != 1 or not f["paths"]:
            continue
        name = str(f["props"].get("name:pl")
                   or f["props"].get("name") or "")
        if not name or len(name) > 34:
            continue
        x, y = f["paths"][0][0]
        x, y = x * k, y * k
        if not (10 <= x <= SIZE - 10 and 10 <= y <= SIZE - 10):
            continue
        bbox = draw.textbbox((0, 0), name, font=font)
        w, h = bbox[2] - bbox[0], bbox[3] - bbox[1]
        rect = (x + 8, y - h / 2, x + 8 + w, y + h / 2)
        if rect[2] > SIZE or not _label_free(placed, rect):
            continue
        placed.append(rect)
        draw.ellipse((x - 4, y - 4, x + 4, y + 4),
                     fill=(150, 90, 170))
        draw.text((x + 8 - bbox[0], y - h / 2 - bbox[1]), name,
                  font=font, fill=(90, 60, 110), stroke_width=3,
                  stroke_fill=(255, 255, 255))
        drawn += 1


def _house_numbers(draw, layer):
    extent, feats = layer("housenumber")
    k = SIZE / float(extent)
    font = _font(17)
    for f in feats:
        if not f["paths"]:
            continue
        num = str(f["props"].get("housenumber") or "")
        x, y = f["paths"][0][0]
        x, y = x * k, y * k
        if not (0 <= x <= SIZE and 0 <= y <= SIZE):
            continue
        draw.text((x, y), num, font=font, fill=(120, 110, 100),
                  anchor="mm", stroke_width=2,
                  stroke_fill=(255, 255, 255))


def render_tile(data, zoom, sub=None, parent_zoom=14):
    """MVT bytes -> 256x256 PNG bytes.  For zoom > parent_zoom,
    sub=(dx, dy) selects the sub-tile inside the parent tile."""
    layers = decode_tile(data)
    if sub is not None and zoom > parent_zoom:
        layers = _subdivide(layers, sub, zoom - parent_zoom)
    img = Image.new("RGB", (SIZE, SIZE), LAND)
    draw = ImageDraw.Draw(img)

    def layer(name):
        return layers.get(name, (4096, []))

    extent, feats = layer("landcover")
    for f in feats:
        color = LANDCOVER.get(str(f["props"].get("class", "")))
        if color:
            _fill(draw, f["paths"], extent, color)
    extent, feats = layer("landuse")
    for f in feats:
        color = LANDUSE.get(str(f["props"].get("class", "")))
        if color:
            _fill(draw, f["paths"], extent, color)
    extent, feats = layer("park")
    for f in feats:
        _fill(draw, f["paths"], extent, (205, 234, 192))
    extent, feats = layer("water")
    for f in feats:
        _fill(draw, f["paths"], extent, WATER)
    extent, feats = layer("waterway")
    for f in feats:
        _lines(draw, f["paths"], extent, WATER,
               3 if zoom >= 11 else 2)
    if zoom >= 12:
        extent, feats = layer("building")
        for f in feats:
            _fill(draw, f["paths"], extent, (216, 200, 184),
                  hole_color=(216, 200, 184))
    # boundaries under roads
    extent, feats = layer("boundary")
    for f in feats:
        level = f["props"].get("admin_level")
        if level in (2, 4, 6):
            _lines(draw, f["paths"], extent, (160, 130, 170),
                   3 if level == 2 else 2)
    # roads: casing pass, then fill pass, minor first
    extent, feats = layer("transportation")
    order = ["path", "track", "service", "minor", "tertiary",
             "secondary", "primary", "trunk", "motorway", "rail",
             "transit"]
    roads = []
    for f in feats:
        cls = str(f["props"].get("class", "minor"))
        if cls in ROAD_STYLE:
            roads.append((order.index(cls), cls, f))
    zoom_w = {8: 0.45, 9: 0.55, 10: 0.7, 11: 0.85, 12: 1.0,
              13: 1.2, 14: 1.45, 15: 1.8, 16: 2.3, 17: 3.0}.get(zoom, 1.0)
    for _rank, cls, f in sorted(roads, key=lambda r: r[0]):
        casing, _fill_c, width = ROAD_STYLE[cls]
        if zoom <= 9 and cls in ("minor", "service", "path",
                                 "track"):
            continue
        _lines(draw, f["paths"], extent, casing,
               max(1, round(width * zoom_w * SS) + SS))
    for _rank, cls, f in sorted(roads, key=lambda r: r[0]):
        _casing, fill_c, width = ROAD_STYLE[cls]
        if zoom <= 9 and cls in ("minor", "service", "path",
                                 "track"):
            continue
        _lines(draw, f["paths"], extent, fill_c,
               max(1, round(width * zoom_w * SS)))
    # place labels with simple collision avoidance
    extent, feats = layer("place")
    labels = []
    for f in feats:
        cls = str(f["props"].get("class", ""))
        if cls not in PLACE_RANK or not f["paths"]:
            continue
        if zoom <= 9 and PLACE_RANK[cls] > 1:
            continue
        if zoom == 10 and PLACE_RANK[cls] > 2:
            continue
        if zoom >= 15 and PLACE_RANK[cls] < 3:
            continue        # city/town names would repeat per tile
        if zoom >= 17 and PLACE_RANK[cls] < 5:
            continue
        name = (f["props"].get("name:pl") or f["props"].get("name")
                or "")
        if not name:
            continue
        x, y = f["paths"][0][0]
        k = SIZE / float(extent)
        if not (-40 <= x * k <= SIZE + 40
                and -40 <= y * k <= SIZE + 40):
            continue
        labels.append((PLACE_RANK[cls], str(name), x * k, y * k))
    placed = []
    for rank, name, x, y in sorted(labels):
        if len(placed) >= 14:
            break
        size = (30 if rank == 0 else 26 if rank == 1 else 22) \
            if zoom >= 10 else (28 if rank == 0 else 24)
        if zoom >= 15:
            size = 24 if rank <= 3 else 21
        font = _font(size, bold=rank <= 1)
        bbox = draw.textbbox((0, 0), name, font=font)
        w, h = bbox[2] - bbox[0], bbox[3] - bbox[1]
        rect = (x - w / 2, y - h / 2, x + w / 2, y + h / 2)
        if any(rect[0] < p[2] and rect[2] > p[0] and
               rect[1] < p[3] and rect[3] > p[1] for p in placed):
            continue
        placed.append(rect)
        draw.text((x - w / 2, y - h / 2), name, font=font,
                  fill=(40, 44, 52), stroke_width=3,
                  stroke_fill=(255, 255, 255))
    if zoom >= 14:
        _street_labels(img, draw, layer, zoom, placed)
    if zoom >= 16:
        _poi_labels(draw, layer, zoom, placed)
    if zoom >= 17:
        _house_numbers(draw, layer)
    img = img.resize((256, 256), Image.LANCZOS)
    img = img.quantize(colors=64)
    out = io.BytesIO()
    img.save(out, "PNG", optimize=True)
    return out.getvalue()
