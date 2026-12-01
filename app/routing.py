"""Trail routing (BRouter), water routing, route statistics, elevation profiles, GPX import/export."""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import math
import time
import xml.etree.ElementTree as ET
from xml.sax.saxutils import escape

import numpy as np

from . import dem, geo
from .config import BROUTER_URL, CACHE_DIR
from .tiles import http

ROUTE_CACHE = CACHE_DIR / "routes"
ROUTE_CACHE.mkdir(parents=True, exist_ok=True)

# Friendly name -> BRouter profile (public brouter.de instance, no key needed).
PROFILES = {
    "hiking": "hiking-mountain",
    "trekking": "trekking",
    "shortest": "shortest",
    # On the water: handled by water.py (river centre lines, lakes and sea), not a foot profile.
    "paddle": "paddle",
    "sail": "sail",
}
WATER_MODES = ("paddle", "sail")


def mode_of(profile: str | None) -> str:
    """Which kind of travel a routing profile is: "foot", "paddle" or "sail"."""
    return profile if profile in WATER_MODES else "foot"


async def snap_route(points: list[list[float]], profile: str = "hiking") -> dict:
    """Route along OSM trails through [lon, lat] points.

    Returns {"coords": [[lon, lat], ...], "snapped": bool, "note": str | None, "mode": str}.
    Falls back to straight segments when routing is impossible. The paddle and sail profiles
    route over water instead (rivers, lakes, sea).
    """
    pts = [[float(p[0]), float(p[1])] for p in points]
    if len(pts) < 2:
        return {"coords": pts, "snapped": False, "note": "Need at least two points.", "mode": mode_of(profile)}
    if profile in WATER_MODES:
        from . import water
        lonlats = "|".join(f"{p[0]:.6f},{p[1]:.6f}" for p in pts)
        cache = ROUTE_CACHE / f"w{hashlib.sha1(f'{profile}|{lonlats}'.encode()).hexdigest()[:24]}.json"
        if cache.exists() and time.time() - cache.stat().st_mtime < 30 * 86400:
            return json.loads(cache.read_text("utf-8"))
        out = await water.route(pts, profile)
        if out["snapped"]:
            out["hazards"] = await water.hazards(out["coords"]) if profile == "paddle" else []
            cache.write_text(json.dumps(out), "utf-8")
        return out
    prof = PROFILES.get(profile, profile)
    lonlats = "|".join(f"{p[0]:.6f},{p[1]:.6f}" for p in pts)
    key = hashlib.sha1(f"{prof}|{lonlats}".encode()).hexdigest()[:24]
    cache = ROUTE_CACHE / f"{key}.json"
    if cache.exists() and time.time() - cache.stat().st_mtime < 30 * 86400:
        return {"mode": "foot", **json.loads(cache.read_text("utf-8"))}  # entries cached before modes existed
    note = None
    try:
        r = await http().get(BROUTER_URL, params={
            "lonlats": lonlats, "profile": prof, "alternativeidx": 0, "format": "geojson"}, timeout=45.0)
        if r.status_code == 200 and r.text.lstrip().startswith("{"):
            feat = r.json()["features"][0]
            coords = [[c[0], c[1]] for c in feat["geometry"]["coordinates"]]
            if len(coords) >= 2:
                out = {"coords": coords, "snapped": True, "note": None, "mode": "foot"}
                cache.write_text(json.dumps(out), "utf-8")
                return out
        note = (r.text or "").strip()[:200] or f"HTTP {r.status_code}"
    except Exception as e:
        note = f"routing service unreachable ({type(e).__name__})"
    return {"coords": pts, "snapped": False, "mode": "foot",
            "note": f"Could not follow trails ({note}); drew straight lines instead."}


def _resample(coords, max_points: int = 600):
    """Evenly spaced points along a line (by distance), keeping the ends."""
    arr = np.asarray([c[:2] for c in coords], dtype=float)
    cum = geo.cumulative_distance(arr)
    total = float(cum[-1]) if len(cum) else 0.0
    if len(arr) < 2 or total <= 0:
        return arr, cum
    # ~25 m spacing is as fine as the elevation data supports.
    n = int(min(max_points, max(2, total / 25.0)))
    d = np.linspace(0, total, n)
    lon = np.interp(d, cum, arr[:, 0])
    lat = np.interp(d, cum, arr[:, 1])
    return np.column_stack([lon, lat]), d


def _gain_loss(elev: np.ndarray, threshold: float = 3.0) -> tuple[float, float]:
    """Ascent/descent with hysteresis so DEM noise does not inflate the totals."""
    up = down = 0.0
    ref = elev[0]
    for e in elev[1:]:
        diff = e - ref
        if diff >= threshold:
            up += diff
            ref = e
        elif diff <= -threshold:
            down -= diff
            ref = e
    return up, down


async def route_stats(coords: list[list[float]], max_points: int = 600, mode: str = "foot") -> dict:
    """Distance, climb, time estimate and an elevation profile for a line.

    On the water (mode "paddle" or "sail") there is no climb and no profile: the time comes from
    a cruising speed, and "naismith_hours" carries it so every caller shows it the same way.
    """
    if len(coords) < 2:
        return {"distance_m": 0, "ascent_m": 0, "descent_m": 0, "profile": [], "mode": mode}
    if mode in WATER_MODES:
        from . import water
        total = float(geo.cumulative_distance(coords)[-1])
        out = {"distance_m": round(total), "ascent_m": None, "descent_m": None, "profile": [], "mode": mode,
               "speed_kmh": water.MODES[mode], "naismith_hours": round(total / 1000.0 / water.MODES[mode], 2)}
        if mode == "paddle":  # a river's drop says more about its character than any profile
            try:
                a, b = await dem.sample_elevations([coords[0][:2], coords[-1][:2]])
                if a is not None and b is not None:
                    out.update({"start_ele_m": round(a), "end_ele_m": round(b)})
            except Exception:
                pass
        return out
    pts, dist = _resample(coords, max_points)
    elev_raw = await dem.sample_elevations(pts.tolist())
    known = [e for e in elev_raw if e is not None]
    total = float(dist[-1])
    if not known:
        return {"distance_m": round(total), "ascent_m": None, "descent_m": None, "profile": [], "mode": "foot",
                "naismith_hours": round(total / 5000.0, 2)}
    fill = float(np.mean(known))
    elev = np.asarray([fill if e is None else e for e in elev_raw], dtype=float)
    if len(elev) >= 5:  # light smoothing
        k = np.array([1, 2, 3, 2, 1], dtype=float)
        k /= k.sum()
        elev_s = np.convolve(np.pad(elev, 2, mode="edge"), k, mode="valid")
    else:
        elev_s = elev
    up, down = _gain_loss(elev_s)
    # Naismith's rule: 5 km/h plus one hour per 600 m of ascent.
    hours = total / 5000.0 + up / 600.0
    return {
        "mode": "foot",
        "distance_m": round(total),
        "ascent_m": round(up),
        "descent_m": round(down),
        "min_ele_m": round(float(elev_s.min())),
        "max_ele_m": round(float(elev_s.max())),
        "start_ele_m": round(float(elev_s[0])),
        "end_ele_m": round(float(elev_s[-1])),
        "naismith_hours": round(float(hours), 2),
        "profile": [[round(float(d)), round(float(e), 1)] for d, e in zip(dist, elev_s)],
    }


def point_at_distance(coords, metres: float):
    """[lon, lat] at a distance along the line."""
    arr = np.asarray([c[:2] for c in coords], dtype=float)
    cum = geo.cumulative_distance(arr)
    return [float(np.interp(metres, cum, arr[:, 0])), float(np.interp(metres, cum, arr[:, 1]))]


def fmt_hours(h: float | None) -> str:
    if h is None:
        return "-"
    m = int(round(h * 60))
    return f"{m // 60} h {m % 60:02d} min"


# ---------------------------------------------------------------------- GPX
def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def parse_gpx(text: str | bytes) -> dict:
    """Tracks/routes/waypoints from a GPX file. Raises ValueError on bad input."""
    try:
        root = ET.fromstring(text)
    except ET.ParseError as e:
        raise ValueError(f"Not a valid GPX file: {e}") from e
    routes, waypoints = [], []

    def name_of(el, default):
        for ch in el:
            if _local(ch.tag) == "name" and (ch.text or "").strip():
                return ch.text.strip()
        return default

    def pt(el):
        return [float(el.attrib["lon"]), float(el.attrib["lat"])]

    for el in root.iter():
        tag = _local(el.tag)
        if tag == "trk":
            nm = name_of(el, f"Track {len(routes) + 1}")
            for seg in el.iter():
                if _local(seg.tag) == "trkseg":
                    coords = [pt(p) for p in seg if _local(p.tag) == "trkpt"]
                    if len(coords) >= 2:
                        routes.append({"name": nm, "coords": coords})
        elif tag == "rte":
            coords = [pt(p) for p in el if _local(p.tag) == "rtept"]
            if len(coords) >= 2:
                routes.append({"name": name_of(el, f"Route {len(routes) + 1}"), "coords": coords})
        elif tag == "wpt":
            lon, lat = pt(el)
            note = ""
            for ch in el:
                if _local(ch.tag) in ("desc", "cmt") and (ch.text or "").strip():
                    note = ch.text.strip()
            waypoints.append({"name": name_of(el, f"WP{len(waypoints) + 1}"), "lat": lat, "lon": lon, "note": note})
    if not routes and not waypoints:
        raise ValueError("GPX file contains no tracks, routes or waypoints.")
    # Very dense tracks only slow everything down.
    for r in routes:
        if len(r["coords"]) > 6000:
            step = math.ceil(len(r["coords"]) / 6000)
            r["coords"] = r["coords"][::step] + [r["coords"][-1]]
    return {"routes": routes, "waypoints": waypoints}


def build_gpx(routes: list[dict], waypoints: list[dict], name: str = "Hiking map") -> str:
    now = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    out = ['<?xml version="1.0" encoding="UTF-8"?>',
           '<gpx version="1.1" creator="HikeMapPrinter" xmlns="http://www.topografix.com/GPX/1/1">',
           f"  <metadata><name>{escape(name)}</name><time>{now}</time></metadata>"]
    for w in waypoints or []:
        out.append(f'  <wpt lat="{float(w["lat"]):.6f}" lon="{float(w["lon"]):.6f}">'
                   f'<name>{escape(str(w.get("name") or "Waypoint"))}</name>'
                   + (f'<desc>{escape(str(w["note"]))}</desc>' if w.get("note") else "") + "</wpt>")
    for r in routes or []:
        out.append(f'  <trk><name>{escape(str(r.get("name") or "Route"))}</name><trkseg>')
        for c in r.get("coords", []):
            ele = f"<ele>{float(c[2]):.1f}</ele>" if len(c) > 2 and c[2] is not None else ""
            out.append(f'    <trkpt lat="{float(c[1]):.6f}" lon="{float(c[0]):.6f}">{ele}</trkpt>')
        out.append("  </trkseg></trk>")
    out.append("</gpx>")
    return "\n".join(out)
