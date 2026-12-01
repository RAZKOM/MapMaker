"""Request handlers shared by the FastAPI server (main.py) and the in-browser engine (web.py)."""
from __future__ import annotations

import asyncio
import datetime as dt

from . import dem, geo, magnetic, osm, render, routing
from .config import LAYERS, PAPERS, SCALES
from .models import MapRequest


def config_payload(ai_status: dict) -> dict:
    return {
        "layers": [{"id": k, "name": v["name"], "maxzoom": v["maxzoom"], "contours": v["contours"],
                    "trails": v["trails"], "dark": v["dark"], "coverage": v["coverage"],
                    "attribution": v["attribution"], "has_tiles": bool(v.get("url")), "url": v.get("url"),
                    "subdomains": v.get("subdomains", "")} for k, v in LAYERS.items()],
        "papers": [{"id": k, "name": v[2], "w": v[0], "h": v[1]} for k, v in PAPERS.items()],
        "scales": SCALES,
        "ai": ai_status,
        "route_colors": render.ROUTE_COLORS,
    }


def layout_payload(req: MapRequest) -> dict:
    out = render.layout_summary(req)
    try:
        date = dt.date.fromisoformat(req.date) if req.date else dt.date.today()
    except ValueError:
        date = dt.date.today()
    out["declination"] = magnetic.declination(req.lat, req.lon, 0.0, date)
    out["utm"] = geo.utm_string(req.lat, req.lon)
    out["usng"] = geo.usng_string(req.lat, req.lon)
    out["contours_drawn"] = render.contours_enabled(req)
    out["contour_interval_auto"] = dem.auto_interval(req.scale, req.units)
    return out


async def point_payload(lat: float, lon: float) -> dict:
    try:
        ele = (await dem.sample_elevations([[lon, lat]]))[0]
    except Exception:
        ele = None
    return {"lat": lat, "lon": lon, "elevation_m": ele, "utm": geo.utm_string(lat, lon),
            "usng": geo.usng_string(lat, lon), "declination": magnetic.declination(lat, lon, ele or 0.0)}


async def sheet_features(req: MapRequest) -> dict:
    """Trail/water/POI data for the sheet, fetched exactly as the renderer will fetch it.

    Because the queries are identical, whatever the screen shows is already cached when the PDF
    is made: looking at the trails costs the OpenStreetMap servers nothing extra.
    """
    pages = render.layout_pages(req)
    if len(pages) > 9:
        raise ValueError("On-screen trail data is limited to 9 pages; the PDF still includes it.")
    roads = req.base == "blank" or bool(LAYERS[req.base]["dark"])
    seen, feats = set(), []
    for fc in await asyncio.gather(*(osm.fetch_features(*p.bbox_ll(), roads=roads) for p in pages)):
        for f in fc["features"]:
            if f["properties"]["id"] not in seen and not f["properties"]["kind"].startswith("road"):
                seen.add(f["properties"]["id"])
                feats.append(f)
    return {"type": "FeatureCollection", "features": feats}


async def route_payload(points: list[list[float]], profile: str = "hiking", snap: bool = True) -> dict:
    if len(points) < 2:
        raise ValueError("Need at least two points")
    if snap:
        res = await routing.snap_route(points, profile)
    else:
        res = {"coords": [p[:2] for p in points], "snapped": False, "note": None}
    res["stats"] = await routing.route_stats(res["coords"])
    return res
