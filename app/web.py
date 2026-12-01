"""Entry point for the static site: the same engine, running inside the browser (Pyodide).

The page's worker calls `handle(path, body, progress)` with the same paths the FastAPI
server exposes, so the front end talks to either one without knowing which it has.
There is no trip planner here: an API key cannot be kept private on a static page.
"""
from __future__ import annotations

import json
from urllib.parse import parse_qs, urlsplit

from . import osm, render, routing, service, weather
from .models import MapRequest, RouteIn, WaypointIn

AI_STATUS = {"enabled": False, "model": "",
             "reason": "The trip planner needs the self-hosted version: a Claude API key cannot be kept private "
                       "on a static page. Everything else works here."}


async def handle(path: str, body: str | None = None, progress=None):
    """Returns (json_text, payload_bytes_or_None). Errors come back as {"error": "..."}."""
    try:
        return await _dispatch(path, json.loads(body) if body else None, progress)
    except Exception as e:  # the page shows the reason instead of a stack trace
        return json.dumps({"error": f"{e}" if isinstance(e, (ValueError, LookupError, RuntimeError))
                           else f"{type(e).__name__}: {e}"}), None


async def _dispatch(path: str, body, progress):
    url = urlsplit(path)
    q = {k: v[0] for k, v in parse_qs(url.query).items()}
    route = url.path

    def ok(data) -> tuple[str, None]:
        return json.dumps(data, default=float), None

    if route == "/api/config":
        return ok(service.config_payload(AI_STATUS))
    if route == "/api/layout":
        return ok(service.layout_payload(MapRequest(**body)))
    if route == "/api/geocode":
        return ok({"results": await osm.geocode(q.get("q", ""))})
    if route == "/api/point":
        return ok(await service.point_payload(float(q["lat"]), float(q["lon"])))
    if route == "/api/sheet-features":
        return ok(await service.sheet_features(MapRequest(**body)))
    if route == "/api/weather":
        return ok(await weather.forecast(float(q["lat"]), float(q["lon"]), q.get("units", "imperial")))
    if route == "/api/route":
        return ok(await service.route_payload(body["points"], body.get("profile", "hiking"), body.get("snap", True)))
    if route == "/api/route/stats":
        return ok(await routing.route_stats(body["coords"], mode=routing.mode_of(body.get("mode"))))
    if route == "/api/gpx/import":
        return ok(routing.parse_gpx(body["text"]))
    if route == "/api/gpx/export":
        routes = [RouteIn(**r).model_dump() for r in body.get("routes", [])]
        wps = [WaypointIn(**w).model_dump() for w in body.get("waypoints", [])]
        return json.dumps({}), routing.build_gpx(routes, wps, body.get("name", "Hiking map")).encode("utf-8")
    if route == "/api/render":
        req = MapRequest(**body["request"])
        report = (lambda msg: progress(msg)) if progress is not None else None
        pdf, warnings, meta = await render.render_pdf(req, report, preview=bool(body.get("preview")))
        return json.dumps({"warnings": warnings, "meta": meta, "size": len(pdf)}, default=float), pdf
    raise LookupError(f"Not available in the browser version: {route}")
