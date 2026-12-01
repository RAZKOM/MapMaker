"""Routing on water, for paddling and sailing: rivers, lakes and the sea.

Two free sources, no keys:

- rivers and canals follow OpenStreetMap waterway centre lines (BRouter's "river" profile);
- lakes, wide rivers and coastal water are routed over a grid of the mapped water surface
  (OpenStreetMap water areas and coastlines, via Overpass), keeping off the shore where there
  is room.

Neither source knows depth, tides, currents, rapids or traffic rules. The line is a sketch to
check against a chart or a river guide, and the result says so.
"""
from __future__ import annotations

import heapq
import math

import numpy as np
from PIL import Image, ImageDraw

from . import dem, geo, osm
from .config import BROUTER_URL
from .runtime import run_cpu
from .tiles import http

# Cruising speeds for the time estimate, km/h: flat-water touring pace, and 5 knots.
MODES = {"paddle": 4.5, "sail": 9.26}
NM = 1852.0
GRID = 520                # cells along the longer side of the routing grid
MAX_SPAN_M = 160_000      # beyond this the grid is too coarse to trust near land
CAVEAT = ("Drawn from mapped water only: depth, tides, currents, rapids, locks and closures are not "
          "checked. Compare with a chart or river guide.")
# How far (in cells) each mode likes to stay from the shore, and what hugging it costs.
_SHORE_COST = {"paddle": (2.6, 1.4), "sail": (14.0, 7.0, 3.5, 1.8)}
HAZARDS = {"weir": "Weir", "dam": "Dam", "waterfall": "Waterfall", "rapids": "Rapids", "lock_gate": "Lock"}


# ------------------------------------------------------------------ helpers
def _metres(lonlats, lat0: float, lon0: float) -> np.ndarray:
    a = np.asarray([p[:2] for p in lonlats], dtype=float)
    return np.column_stack([(a[:, 0] - lon0) * 111320.0 * math.cos(math.radians(lat0)),
                            (a[:, 1] - lat0) * 110540.0])


def distance_to_line(points, line) -> np.ndarray:
    """Metres from each [lon, lat] point to the nearest part of a [lon, lat] polyline."""
    lat0, lon0 = float(line[0][1]), float(line[0][0])
    p, l_ = _metres(points, lat0, lon0), _metres(line, lat0, lon0)
    if len(l_) < 2:
        return np.hypot(*(p - l_[0]).T)
    a, d = l_[:-1], l_[1:] - l_[:-1]
    den = np.maximum((d ** 2).sum(1), 1e-9)
    out = np.empty(len(p))
    for i, q in enumerate(p):  # one row at a time keeps memory flat on long routes
        t = np.clip(((q - a) * d).sum(1) / den, 0.0, 1.0)
        out[i] = np.sqrt((((a + d * t[:, None]) - q) ** 2).sum(1).min())
    return out


def along_line(point, line) -> float:
    """Metres from the start of a polyline to the point on it nearest to `point`."""
    lat0, lon0 = float(line[0][1]), float(line[0][0])
    q, l_ = _metres([point], lat0, lon0)[0], _metres(line, lat0, lon0)
    a, d = l_[:-1], l_[1:] - l_[:-1]
    seg = np.sqrt((d ** 2).sum(1))
    t = np.clip(((q - a) * d).sum(1) / np.maximum(seg ** 2, 1e-9), 0.0, 1.0)
    i = int((((a + d * t[:, None]) - q) ** 2).sum(1).argmin())
    return float(seg[:i].sum() + seg[i] * t[i])


def _bbox(pts, margin_frac: float = 0.25, margin_min_m: float = 1500.0):
    lons, lats = [p[0] for p in pts], [p[1] for p in pts]
    lat0 = (min(lats) + max(lats)) / 2
    kx = 111320.0 * max(0.05, math.cos(math.radians(lat0)))
    w_m, h_m = (max(lons) - min(lons)) * kx, (max(lats) - min(lats)) * 110540.0
    pad = max(margin_min_m, margin_frac * max(w_m, h_m))
    return (min(lats) - pad / 110540.0, min(lons) - pad / kx, max(lats) + pad / 110540.0, max(lons) + pad / kx),         max(w_m, h_m)


# ------------------------------------------------------------ river routing
async def _river(pts: list[list[float]]):
    """Follow waterway centre lines. Returns (coords, metres each point is off the line) or None."""
    lonlats = "|".join(f"{p[0]:.6f},{p[1]:.6f}" for p in pts)
    try:
        r = await http().get(BROUTER_URL, params={"lonlats": lonlats, "profile": "river", "alternativeidx": 0,
                                                  "format": "geojson"}, timeout=45.0)
        if r.status_code != 200 or not r.text.lstrip().startswith("{"):
            return None
        feat = r.json()["features"][0]
        props = feat["properties"]
        coords = [[c[0], c[1]] for c in feat["geometry"]["coordinates"]]
        # Anything that is not a waterway costs 100,000 per metre in this profile, so a cost well
        # above the length means the router left the water (a road round a gap in the river).
        if len(coords) < 2 or float(props["cost"]) > float(props["track-length"]) * 1.3 + 100:
            return None
        return coords, distance_to_line(pts, coords)
    except Exception:
        return None


# ------------------------------------------------------- water surface grid
class _Grid:
    def __init__(self, bbox, cell: float, w: int, h: int):
        self.s, self.w, self.n, self.e = bbox
        self.cell, self.W, self.H = cell, w, h
        self.kx = 111320.0 * math.cos(math.radians((self.s + self.n) / 2))

    def px(self, lon: float, lat: float) -> tuple[float, float]:
        return (lon - self.w) * self.kx / self.cell, (self.n - lat) * 110540.0 / self.cell

    def ll(self, x: float, y: float) -> list[float]:
        return [self.w + x * self.cell / self.kx, self.n - y * self.cell / 110540.0]


def _fill(open_: bytearray, labels: list, w: int, h: int, start: int, lab: int) -> None:
    """4-connected flood fill. Coastlines are drawn 8-connected, so the fill cannot leak through."""
    labels[start] = lab
    stack = [start]
    top = w * (h - 1)
    while stack:
        i = stack.pop()
        x = i % w
        if x and open_[i - 1] and not labels[i - 1]:
            labels[i - 1] = lab
            stack.append(i - 1)
        if x < w - 1 and open_[i + 1] and not labels[i + 1]:
            labels[i + 1] = lab
            stack.append(i + 1)
        if i >= w and open_[i - w] and not labels[i - w]:
            labels[i - w] = lab
            stack.append(i - w)
        if i < top and open_[i + w] and not labels[i + w]:
            labels[i + w] = lab
            stack.append(i + w)


def _sea(g: _Grid, coasts: list[list[tuple[float, float]]], barrier: np.ndarray) -> np.ndarray:
    """Which cells are sea. OpenStreetMap draws coastlines with land on the left and water on the
    right, so every stretch of coast votes for the region on each side of it; a region is sea when
    most of the coast around it says so. Voting keeps one mis-drawn stretch from flooding the land."""
    w, h = g.W, g.H
    open_ = bytearray((barrier == 0).astype(np.uint8).tobytes())
    labels = [0] * (w * h)
    votes: dict[int, int] = {}
    nxt = 1
    for line in coasts:
        for (x0, y0), (x1, y1) in zip(line, line[1:]):
            dx, dy = x1 - x0, y1 - y0
            length = math.hypot(dx, dy)
            if length < 1e-6:
                continue
            rx, ry = -dy / length, dx / length  # right-hand side, in image coordinates (y down)
            for k in range(max(1, int(length / 3))):
                t = (k + 0.5) / max(1, int(length / 3))
                mx, my = x0 + dx * t, y0 + dy * t
                for sign in (1, -1):
                    sx, sy = math.floor(mx + sign * rx * 1.5), math.floor(my + sign * ry * 1.5)
                    if not (0 <= sx < w and 0 <= sy < h):
                        continue
                    i = sy * w + sx
                    if not open_[i]:
                        continue
                    if not labels[i]:
                        _fill(open_, labels, w, h, i, nxt)
                        nxt += 1
                    votes[labels[i]] = votes.get(labels[i], 0) + sign
    sea_labels = [lab for lab, v in votes.items() if v > 0]
    if not sea_labels:
        return np.zeros((h, w), dtype=bool)
    return np.isin(np.asarray(labels, dtype=np.int32).reshape(h, w), sea_labels)


def _build(data: dict, g: _Grid, mode: str):
    """Rasterise the Overpass answer into (shore-distance levels, has_coast)."""
    def line_px(geom):
        return [g.px(p["lon"], p["lat"]) for p in geom]

    coasts, areas, holes, centre = [], [], [], []
    for el in data.get("elements", []):
        t = el.get("tags") or {}
        if el["type"] == "way" and el.get("geometry"):
            pts = line_px(el["geometry"])
            if t.get("natural") == "coastline":
                coasts.append(pts)
            elif t.get("natural") == "water":
                if len(pts) >= 4 and el["geometry"][0] == el["geometry"][-1]:
                    areas.append(pts)
            elif t.get("waterway") and t.get("tunnel") in (None, "no"):
                centre.append(pts)
        elif el["type"] == "relation":
            ring = lambda role: osm._assemble_rings(  # noqa: E731
                [[[p["lon"], p["lat"]] for p in m["geometry"]] for m in el.get("members", [])
                 if m.get("type") == "way" and m.get("geometry") and (m.get("role") or "outer") == role])
            areas += [[g.px(*p) for p in r] for r in ring("outer")]
            holes += [[g.px(*p) for p in r] for r in ring("inner")]

    size = (g.W, g.H)
    img = Image.new("L", size, 0)
    d = ImageDraw.Draw(img)
    for pts in coasts:
        d.line(pts, fill=1, width=1)
    barrier = np.asarray(img, dtype=np.uint8)
    water = _sea(g, coasts, barrier) if coasts else np.zeros((g.H, g.W), dtype=bool)

    img = Image.new("L", size, 0)
    d = ImageDraw.Draw(img)
    for pts in areas:
        d.polygon(pts, fill=1, outline=1)
    for pts in holes:
        d.polygon(pts, fill=0)
    water = (water | (np.asarray(img, dtype=np.uint8) > 0)) & (barrier == 0)

    # Centre lines go on last: they keep narrow rivers connected and carry a river through the
    # coastline at its mouth.
    img = Image.new("L", size, 0)
    d = ImageDraw.Draw(img)
    for pts in centre:
        d.line(pts, fill=1, width=3)
    water |= np.asarray(img, dtype=np.uint8) > 0

    level = water.astype(np.uint8)
    inner = water
    for _ in _SHORE_COST[mode]:
        p = np.pad(inner, 1)
        inner = inner & p[:-2, 1:-1] & p[2:, 1:-1] & p[1:-1, :-2] & p[1:-1, 2:]
        level += inner
    return level, bool(coasts)


def _nearest_water(level: np.ndarray, x: float, y: float, reach: int):
    h, w = level.shape
    cx, cy = int(x), int(y)
    if 0 <= cx < w and 0 <= cy < h and level[cy, cx]:
        return cx, cy
    x0, x1, y0, y1 = max(0, cx - reach), min(w, cx + reach + 1), max(0, cy - reach), min(h, cy + reach + 1)
    if x0 >= x1 or y0 >= y1:
        return None
    ys, xs = np.nonzero(level[y0:y1, x0:x1])
    if not len(xs):
        return None
    d2 = (xs + x0 + 0.5 - x) ** 2 + (ys + y0 + 0.5 - y) ** 2
    i = int(d2.argmin())
    if d2[i] > reach * reach:
        return None
    return int(xs[i] + x0), int(ys[i] + y0)


def _astar(cost: list, w: int, h: int, a: int, b: int):
    """Cheapest path over water cells (cost 0 = land). Diagonal steps may not cut a land corner."""
    bx, by = b % w, b // w
    best = {a: 0.0}
    came: dict[int, int] = {}
    heap = [(0.0, a)]
    done = set()
    r2 = math.sqrt(2.0)
    while heap:
        _, i = heapq.heappop(heap)
        if i == b:
            path = [i]
            while i in came:
                i = came[i]
                path.append(i)
            return path[::-1]
        if i in done:
            continue
        done.add(i)
        x, y = i % w, i // w
        gi, ci = best[i], cost[i]
        for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1), (1, 1), (1, -1), (-1, 1), (-1, -1)):
            nx, ny = x + dx, y + dy
            if not (0 <= nx < w and 0 <= ny < h):
                continue
            j = ny * w + nx
            cj = cost[j]
            if not cj or j in done:
                continue
            if dx and dy and not (cost[i + dx] and cost[i + dy * w]):
                continue
            gj = gi + (r2 if dx and dy else 1.0) * (ci + cj) * 0.5
            if gj < best.get(j, 1e18):
                best[j] = gj
                came[j] = i
                ddx, ddy = abs(nx - bx), abs(ny - by)
                heapq.heappush(heap, (gj + max(ddx, ddy) + (r2 - 1.0) * min(ddx, ddy), j))
    return None


def _clear(level: np.ndarray, a, b, need: int) -> bool:
    """Is the straight line between two cell centres over water at least `need` cells from shore?"""
    n = int(max(abs(b[0] - a[0]), abs(b[1] - a[1])) * 2) + 1
    xs = np.rint(np.linspace(a[0], b[0], n + 1)).astype(int)
    ys = np.rint(np.linspace(a[1], b[1], n + 1)).astype(int)
    return bool((level[ys, xs] >= need).all())


def _straighten(level: np.ndarray, cells: list[tuple[int, int]], prefer: int) -> list[tuple[int, int]]:
    """Replace the grid staircase with the long straight legs a boat would actually steer.

    A straight leg may come no closer to the shore than the path it replaces. Open-water
    stretches and near-shore stretches (a river, the approach to a landing) are straightened
    separately, so the run-in to a beach does not drag the whole leg along the shoreline.
    """
    lv = [int(level[y, x]) for x, y in cells]
    out = [cells[0]]
    anchor = 0
    while anchor < len(cells) - 1:
        open_water = lv[anchor] >= prefer and lv[anchor + 1] >= prefer
        need = prefer if open_water else min(lv[anchor], lv[anchor + 1])
        last = k = anchor + 1
        while k < len(cells):
            if open_water and lv[k] < prefer:
                break
            if not open_water:
                if lv[k] >= prefer and k > anchor + 1:
                    break
                need = min(need, lv[k])
            if not _clear(level, cells[anchor], cells[k], max(1, need)):
                break
            last = k
            k += 1
        out.append(cells[last])
        anchor = last
    return out


def _route_grid(data: dict, bbox, pts: list[list[float]], mode: str, span_m: float):
    s, w, n, e = bbox
    kx = 111320.0 * math.cos(math.radians((s + n) / 2))
    width_m, height_m = (e - w) * kx, (n - s) * 110540.0
    cell = max(max(width_m, height_m) / GRID, 8.0)
    g = _Grid(bbox, cell, int(math.ceil(width_m / cell)) + 1, int(math.ceil(height_m / cell)) + 1)
    level, has_coast = _build(data, g, mode)
    if not level.any():
        return {"fail": "none"}
    mult = (0.0,) + _SHORE_COST[mode] + (1.0,)
    cost = [mult[v] for v in level.ravel().tolist()]
    reach = max(3, int(600.0 / cell))
    snapped = []
    for i, p in enumerate(pts):
        c = _nearest_water(level, *g.px(p[0], p[1]), reach)
        if c is None:
            return {"fail": "point", "index": i}
        snapped.append(c)
    prefer = len(_SHORE_COST[mode]) + 1
    coords: list[list[float]] = []
    n_cells = n_open = 0
    def afloat(p) -> bool:
        x, y = (int(v) for v in g.px(p[0], p[1]))
        return 0 <= x < g.W and 0 <= y < g.H and bool(level[y, x])

    for n_leg, (p, q) in enumerate(zip(pts, pts[1:])):
        a, b = snapped[n_leg], snapped[n_leg + 1]
        if a == b:
            leg = [a]
        else:
            path = _astar(cost, g.W, g.H, a[1] * g.W + a[0], b[1] * g.W + b[0])
            if path is None:
                return {"fail": "gap", "index": n_leg + 1}
            n_cells += len(path)
            n_open += sum(1 for i in path if cost[i] == 1.0)
            leg = _straighten(level, [(i % g.W, i // g.W) for i in path], prefer)
        ll = [g.ll(x + 0.5, y + 0.5) for x, y in leg]
        # The line starts and ends at the person's own points. A point on the bank keeps the hop
        # to the nearest water; a point already afloat replaces the grid cell it fell in.
        ll = [p[:2]] + ll[1 if afloat(p) else 0:len(ll) - 1 if afloat(q) else len(ll)] + [q[:2]]
        coords += ll if not coords else ll[1:]
    # Share of the way spent in water wide enough to be clear of both banks: near zero on a
    # narrow river, high on a lake or the sea.
    return {"coords": [[round(c[0], 6), round(c[1], 6)] for c in coords], "cell_m": cell, "has_coast": has_coast,
            "open": n_open / n_cells if n_cells else 0.0}


async def _surface(pts: list[list[float]], mode: str):
    """Route over mapped water areas. Returns a dict with "coords", or "fail" and a reason."""
    bbox, span = _bbox(pts)
    if span > MAX_SPAN_M:
        return {"fail": "big"}
    # Ask for a rounded-out area so that nearby routes (and each click while drawing one) reuse the
    # same cached answer. The grid covers only the part that is needed.
    s, w, n, e = osm._snap_bbox(*bbox, step=0.05 if span < 40_000 else 0.2)
    q = f"""[out:json][timeout:90][maxsize:268435456][bbox:{s:.2f},{w:.2f},{n:.2f},{e:.2f}];
(
  way["natural"="coastline"];
  way["natural"="water"];
  relation["natural"="water"]["type"="multipolygon"];
  way["waterway"~"^(river|canal|fairway)$"];
);
out geom qt;
"""
    try:
        data = await osm.overpass(q)
    except Exception:
        return {"fail": "data"}
    res = await run_cpu(_route_grid, data, bbox, pts, mode, span)
    if res.get("fail") not in ("none", "point"):
        return res

    # Nothing under the points. Out at sea that is expected: no coast is near enough to show up.
    try:
        ele = await dem.sample_elevations(pts)
        if all(v is not None and v <= 0.5 for v in ele):
            return {"fail": "sea"}
    except Exception:
        pass
    # Far out on a big lake it is expected too: a lake only comes back when part of its shore is
    # inside the search box. Look further afield for water bodies big enough to surround the points.
    kx = 111320.0 * max(0.05, math.cos(math.radians((bbox[0] + bbox[2]) / 2)))
    elements = list(data.get("elements", []))
    for grow_m, shore_m in ((20_000, 9_000), (75_000, 60_000)):
        s, w, n, e = osm._snap_bbox(bbox[0] - grow_m / 110540.0, bbox[1] - grow_m / kx,
                                    bbox[2] + grow_m / 110540.0, bbox[3] + grow_m / kx, step=0.2)
        q = f"""[out:json][timeout:90][maxsize:268435456][bbox:{s:.1f},{w:.1f},{n:.1f},{e:.1f}];
(
  way["natural"="water"](if: length() > {shore_m});
  relation["natural"="water"]["type"="multipolygon"](if: length() > {shore_m});
);
out geom qt;
"""
        try:
            elements += (await osm.overpass(q)).get("elements", [])
        except Exception:
            return res
        res = await run_cpu(_route_grid, {"elements": elements}, bbox, pts, mode, span)
        if res.get("fail") not in ("none", "point"):
            break
    return res


# ------------------------------------------------------------------ hazards
async def hazards(coords: list[list[float]], within_m: float = 70.0) -> list[dict]:
    """Weirs, dams, waterfalls, rapids and locks mapped on or beside a line, in travel order."""
    if len(coords) < 2:
        return []
    bbox, span = _bbox(coords, 0.02, 300.0)
    if span > 250_000:
        return []
    s, w, n, e = osm._snap_bbox(*bbox, step=0.05)
    q = f"""[out:json][timeout:60][bbox:{s:.2f},{w:.2f},{n:.2f},{e:.2f}];
nwr["waterway"~"^(weir|dam|waterfall|rapids|lock_gate)$"];
out geom tags qt;
"""
    try:
        data = await osm.overpass(q)
    except Exception:  # hazards are a bonus: never fail a route over them
        return []
    found = []
    for el in data.get("elements", []):
        t = el.get("tags") or {}
        if el["type"] == "node":
            geom = [[el["lon"], el["lat"]]]
        elif el.get("geometry"):
            raw = [[p["lon"], p["lat"]] for p in el["geometry"]]
            geom = []
            for a, b in zip(raw, raw[1:]):  # long dams have few corners: fill them in
                k = max(1, int(float(np.hypot(*(_metres([b], a[1], a[0])[0]))) / 30.0))
                geom += [[a[0] + (b[0] - a[0]) * j / k, a[1] + (b[1] - a[1]) * j / k] for j in range(k)]
            geom.append(raw[-1])
        else:
            continue
        dist = distance_to_line(geom, coords)
        i = int(dist.argmin())
        if dist[i] > within_m:
            continue
        kind = t.get("waterway")
        found.append({"kind": kind, "label": HAZARDS.get(kind, kind), "name": t.get("name"),
                      "lat": round(geom[i][1], 5), "lon": round(geom[i][0], 5),
                      "m_along": round(along_line(geom[i], coords)),
                      **({"grade": t["whitewater:section_grade"]} if t.get("whitewater:section_grade") else {})})
    found.sort(key=lambda h: h["m_along"])
    out = []
    for h in found:  # a weir mapped as both a line and a point is one weir
        if not any(o["kind"] == h["kind"] and abs(o["m_along"] - h["m_along"]) < 120 for o in out):
            out.append(h)
    return out[:40]


# -------------------------------------------------------------------- entry
async def route(points: list[list[float]], mode: str = "paddle") -> dict:
    """Route over water through [lon, lat] points.

    Returns {"coords", "snapped", "note", "mode", "method"}; method is "river" (waterway centre
    lines), "water" (open water grid), "open" (open sea, straight legs) or "direct" (could not
    check: straight legs, with a note saying why).
    """
    pts = [[float(p[0]), float(p[1])] for p in points]
    out = {"mode": mode, "snapped": True, "note": None}

    def length(line) -> float:
        return float(geo.cumulative_distance(line)[-1])

    river = await _river(pts) if mode == "paddle" else None
    off = float(river[1].max()) if river else 1e9

    def by_river() -> dict:
        coords = river[0]
        # Show the carry from a point on the bank to the channel.
        if river[1][0] > 30:
            coords = [pts[0]] + coords
        if river[1][-1] > 30:
            coords = coords + [pts[-1]]
        note = None if off <= 250 else f"Followed the nearest mapped river; one of your points is {off:.0f} m from it."
        return {**out, "coords": coords, "method": "river", "note": note}

    # A centre line that runs nearly straight between points on it cannot be beaten. One that
    # wanders may be a line through a lake, where open water offers a shorter crossing: look first.
    if off <= 250 and (length(river[0]) <= 1.15 * length(pts) or _bbox(pts)[1] > MAX_SPAN_M):
        return by_river()

    res = await _surface(pts, mode)
    if "coords" in res:
        if off <= 1500:
            # On a narrow river the mapped centre line is the truer drawing of the channel; the
            # grid only wins on open water, and only when it is clearly shorter or the points
            # are well away from the channel.
            narrow = res["open"] < 0.3
            if narrow or (off <= 250 and length(res["coords"]) >= 0.9 * length(river[0])):
                return by_river()
        return {**out, "coords": res["coords"], "method": "water"}
    if off <= 1500:
        return by_river()

    why = res.get("fail")
    if why == "sea":  # open sea, no coast near enough to matter: straight legs are the route
        return {**out, "coords": pts, "method": "open"}
    note = {
        "big": "Too large an area to check against the coastline; drew straight legs between your points.",
        "data": "OpenStreetMap water data is unavailable right now; drew straight legs between your points.",
        "none": "No water is mapped here; drew straight lines instead.",
        "point": f"Point {res.get('index', 0) + 1} is not on or near mapped water; drew straight lines instead.",
        "gap": f"No water connects to point {res.get('index', 0) + 1} (a dam, a portage or unmapped water); "
               "drew straight lines instead.",
    }.get(why, "Could not route over water; drew straight lines instead.")
    return {**out, "coords": pts, "snapped": False, "method": "direct", "note": note}


def bearing(a, b) -> float:
    """Initial true bearing in degrees from [lon, lat] a to b."""
    la1, la2 = math.radians(a[1]), math.radians(b[1])
    dlon = math.radians(b[0] - a[0])
    y = math.sin(dlon) * math.cos(la2)
    x = math.cos(la1) * math.sin(la2) - math.sin(la1) * math.cos(la2) * math.cos(dlon)
    return (math.degrees(math.atan2(y, x)) + 360.0) % 360.0


def _simplify(xy: np.ndarray, tol: float) -> list[int]:
    """Douglas-Peucker: indices of the vertices to keep."""
    keep = {0, len(xy) - 1}
    stack = [(0, len(xy) - 1)]
    while stack:
        i, j = stack.pop()
        if j - i < 2:
            continue
        d = xy[j] - xy[i]
        rel = xy[i + 1:j] - xy[i]
        norm = float(np.hypot(*d))
        dist = np.abs(rel[:, 0] * d[1] - rel[:, 1] * d[0]) / norm if norm > 1e-9 else np.hypot(rel[:, 0], rel[:, 1])
        k = int(dist.argmax())
        if dist[k] > tol:
            keep.add(i + 1 + k)
            stack += [(i, i + 1 + k), (i + 1 + k, j)]
    return sorted(keep)


def legs(coords: list[list[float]], max_legs: int = 16):
    """Straight legs of a water route for a course table: [{"from", "to", "bearing", "distance_m"}].

    Kinks smaller than about 1% of the route are smoothed away so the table lists courses worth
    steering; the map still shows the exact line. Returns [] when the line is too winding to be
    a set of courses (a river).
    """
    if len(coords) < 2:
        return []
    total = float(geo.cumulative_distance(coords)[-1])
    xy = _metres(coords, float(coords[0][1]), float(coords[0][0]))
    keep = [coords[i] for i in _simplify(xy, min(250.0, max(30.0, total * 0.01)))]
    if len(keep) - 1 > max_legs:
        return []
    return [{"from": a, "to": b, "bearing": bearing(a, b),
             "distance_m": float(geo.haversine(a[1], a[0], b[1], b[0]))} for a, b in zip(keep, keep[1:])]
