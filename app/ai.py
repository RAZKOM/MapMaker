"""Claude-powered trip planner.

A tool-using loop on the Messages API: Claude researches an area with the same
free data sources the map uses (OpenStreetMap, BRouter, elevation tiles,
Open-Meteo), optionally searches the web, and hands a structured plan back to
the map with `submit_plan`. This is the only part of the app that costs money.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import json
import os
import time
import uuid

import anthropic

from . import dem, geo, magnetic, osm, routing, water, weather
from .config import CLAUDE_EFFORT, CLAUDE_MODEL

MAX_TURNS = 28
SESSIONS: dict[str, dict] = {}
ROUTES: dict[str, dict] = {}

# USD per million tokens (input, output) - only used for the cost estimate shown in the UI.
PRICES = {"claude-opus-5-5": (4.0, 20.0), "claude-sonnet-5-5": (2.0, 10.0), "claude-haiku-5-5": (0.1, 0.5),
          "claude-fable-5-2": (8.0, 40.0)}

FALLBACK_MODELS = {"claude-opus-5-5", "claude-opus-5", "claude-sonnet-5-5", "claude-fable-5-2", "claude-fable-5-1"}

SYSTEM = """You are the trip-planning assistant inside a self-hosted map printer for outdoor trips: hiking and \
backpacking, and also paddling (kayak, canoe, packraft, paddleboard) and sailing. The person using it is preparing a \
printed topographic map, and usually a trip sheet, for a real outing, so what you put on the map will be relied on \
in the field.

What you can do
- Look up places, trails, water sources, campsites, trailheads and peaks from OpenStreetMap; route along mapped \
trails; read elevations; fetch a forecast and the magnetic declination; and, when the web tools are present, \
search for current conditions, permits, closures and trail descriptions.
- Deliver a plan to the map by calling submit_plan. Routes you create with plan_route are stored on the server; \
refer to them by route_id. The person's map only changes when you call submit_plan.

How to work
- Ground everything in tool results. OpenStreetMap coverage is uneven: if a trail, water source or camp is not in \
the data or in a source you actually read, say so rather than filling the gap from memory. Coordinates must come \
from tools, never from recall.
- Routing snaps to mapped ways. Check each plan_route result (distance, ascent, whether it snapped) against what \
was asked for, and move or add waypoints if the router took a detour or fell back to straight lines.
- Size the plan to the person. Use any pace, fitness, party, season or daylight limits they gave. If something \
important is missing, make a sensible assumption and state it instead of stalling.
- Seasonal reality matters more than geometry: snow, stream crossings, water availability, fire closures, \
permits and quotas, afternoon thunderstorms, daylight. Search the web for anything time-sensitive when you can, \
and name the source; when you cannot, list what the person has to verify themselves.
- Waypoints are for things worth having printed on the map: the trailhead, junctions where a wrong turn is \
likely, water, camps, bail-out points, summits and passes, hazards. A dozen good ones beat forty.
- Choose map settings that fit the route: one sheet at 1:24,000 to 1:50,000 when it fits, otherwise the scale or \
page grid that does.

On the water
- A trip by boat is routed on water, never on trails or roads: call plan_route with profile "paddle" (kayak, canoe, \
raft, paddleboard) or "sail" (sailing and motor boats, keeps well off the shore). Put the waypoints on the water or \
at the water's edge: the put-in, the take-out, and any island, camp or channel the line should pass. Use a separate \
plan_route on a foot profile for a portage, a shuttle walk or a hike from a landing.
- A paddler follows the shore; a long open crossing is a decision, not a default. The router takes the shortest \
water, so add waypoints along the shore unless the person asked for a crossing, and say how far from land any \
crossing gets.
- Read the result's "method": "river" followed mapped river centre lines, "water" crossed mapped lakes or sea, \
"open" is open sea with straight legs, and "direct" means the router could not confirm water there, so fix the \
waypoints. The router knows nothing about depth, tides, currents, rapids or whether a river has enough water.
- Find launches and hazards with find_water_features, and treat every weir, dam, waterfall, rapid and lock in \
"hazards_on_route" as something the plan must deal with: a portage, a scout, or a different section. Make each a \
waypoint of kind "hazard" or "portage".
- Conditions decide a water trip. Check wind and gusts with get_weather for any open crossing, waves with \
get_marine_forecast on the sea or a very large lake, and river level with get_river_gauges in the United States; \
search the web for the runnable flow range, tide times, dam releases and local rules, and name what the person must \
check on the day. State the direction of travel on a river (downstream unless asked otherwise) and give times at a \
realistic pace for the craft, not the router's still-water figure, when current or wind will matter.
- Use nautical miles and knots for sailing; the trip sheet prints true and magnetic courses for each straight leg.

Final answer
After submit_plan, write the plan for the person in concise markdown: an overview, a per-day or per-leg breakdown \
with distance, ascent and time, water and camps, hazards and bail-outs, permits and regulations, and a short list \
of what you could not verify. This text is printed on the trip sheet, so keep it scannable and free of filler, \
use the person's unit system, and stick to headings and bullet lists (the trip sheet cannot draw tables)."""

_LATLON = {"lat": {"type": "number", "description": "Latitude, WGS84 decimal degrees"},
           "lon": {"type": "number", "description": "Longitude, WGS84 decimal degrees"}}


def _tool(name: str, description: str, properties: dict, required: list[str]) -> dict:
    return {"name": name, "description": description, "eager_input_streaming": True,
            "input_schema": {"type": "object", "properties": properties, "required": required,
                             "additionalProperties": False}}


TOOLS = [
    _tool("geocode", "Find places by name (OpenStreetMap Nominatim). Returns up to 6 matches with coordinates. "
          "Use it to turn a place, peak, lake, park or trailhead name into coordinates.",
          {"query": {"type": "string"}}, ["query"]),
    _tool("find_trails", "List named trails and hiking-route relations within a radius of a point, from "
          "OpenStreetMap. Trails come with their length inside the radius, nearest and farthest points, and "
          "difficulty/surface tags where mapped. Call this before routing so waypoints sit on real trails.",
          {**_LATLON, "radius_km": {"type": "number", "description": "Search radius, 0.5-40 km (default 8)"}},
          ["lat", "lon"]),
    _tool("find_pois", "List hiking-relevant points within a radius of a point, nearest first: peaks, saddles, "
          "springs, drinking water, campsites, huts, shelters, trailheads, parking, viewpoints, waterfalls, "
          "fords, caves, toilets, ranger stations, emergency phones. Seasonal/fee/access tags are included "
          "when mapped. An empty list means nothing is mapped, not that nothing exists.",
          {**_LATLON, "radius_km": {"type": "number", "description": "Search radius, 0.5-40 km (default 8)"},
           "kinds": {"type": "array", "items": {"type": "string", "enum": list(osm.POI_KINDS)},
                     "description": "Optional filter; omit for everything"}},
          ["lat", "lon"]),
    _tool("plan_route", "Route through an ordered list of waypoints and measure the result. On foot (the "
          "default) it follows mapped trails and returns distance, ascent, descent, elevation range, a Naismith "
          "moving-time estimate and sample points along the line. With profile 'paddle' or 'sail' it routes over "
          "water instead - river centre lines, lakes and the sea, never land - and returns distance, time at a "
          "still-water cruising speed, the method used and any weirs, dams, rapids or locks on the line. For a "
          "loop, repeat the first waypoint at the end. If 'snapped' is false the router could not follow trails "
          "or water and the line is straight segments - adjust the waypoints and try again.",
          {"name": {"type": "string", "description": "Short label shown in the map legend, e.g. 'Day 1'"},
           "waypoints": {"type": "array", "minItems": 2,
                         "items": {"type": "object", "properties": _LATLON, "required": ["lat", "lon"],
                                   "additionalProperties": False}},
           "profile": {"type": "string", "enum": list(routing.PROFILES),
                       "description": "On foot: hiking (default, prefers trails), trekking (tracks and easy "
                                      "paths), shortest. On water: paddle (kayak, canoe, raft, paddleboard), "
                                      "sail (sailing and motor boats)"}},
          ["name", "waypoints"]),
    _tool("find_water_features", "List what matters to a boat within a radius of a point, nearest first, from "
          "OpenStreetMap: boat ramps, canoe and kayak access points, marinas, harbours, anchorages, moorings, boat "
          "rental, and the hazards - weirs, dams, waterfalls, rapids, locks. Use it to choose a put-in and take-out "
          "and to find what lies between them. An empty list means nothing is mapped, not that nothing exists.",
          {**_LATLON, "radius_km": {"type": "number", "description": "Search radius, 0.5-50 km (default 10)"},
           "kinds": {"type": "array", "items": {"type": "string", "enum": list(osm.WATER_FEATURES)},
                     "description": "Optional filter; omit for everything"}},
          ["lat", "lon"]),
    _tool("get_marine_forecast", "Daily wave and swell forecast for a point on the sea or a very large lake for "
          "up to 8 days (Open-Meteo Marine): maximum wave height, direction and period, wind waves, swell. Wind "
          "itself comes from get_weather. Tides and currents are not included.",
          {**_LATLON, "days": {"type": "integer", "description": "1-8, default 7"}}, ["lat", "lon"]),
    _tool("get_river_gauges", "Live river flow (cubic feet per second) and gauge height from USGS stream gauges "
          "near a point, nearest first. United States only. Gives the current reading, not whether that level is "
          "runnable - look up the recommended range for the stretch.",
          {**_LATLON, "radius_km": {"type": "number", "description": "Search radius, 2-80 km (default 25)"}},
          ["lat", "lon"]),
    _tool("get_elevation", "Ground elevation in metres for up to 50 points, from the terrain model.",
          {"points": {"type": "array", "minItems": 1, "maxItems": 50,
                      "items": {"type": "object", "properties": _LATLON, "required": ["lat", "lon"],
                                "additionalProperties": False}}},
          ["points"]),
    _tool("get_weather", "Daily forecast for a point for up to 16 days (Open-Meteo): conditions, high/low, "
          "precipitation, snowfall, wind, gusts, sunrise and sunset in local time. Values use the person's "
          "unit system. Forecasts are for the model grid cell's elevation, which is returned.",
          {**_LATLON, "days": {"type": "integer", "description": "1-16, default 10"}}, ["lat", "lon"]),
    _tool("get_declination", "Magnetic declination (east positive), annual drift and UTM grid convergence at a "
          "point from the World Magnetic Model.",
          {**_LATLON, "date": {"type": "string", "description": "ISO date, default today"}}, ["lat", "lon"]),
    _tool("submit_plan", "Put the finished plan on the person's map. Call once when the plan is ready (call "
          "again only to replace it after a follow-up request). Routes and waypoints replace what is currently "
          "drawn on the map.",
          {"title": {"type": "string", "description": "Map title, e.g. 'Rae Lakes Loop'"},
           "subtitle": {"type": "string", "description": "One line: area, dates or trip type"},
           "routes": {"type": "array",
                      "items": {"type": "object",
                                "properties": {"route_id": {"type": "string"},
                                               "name": {"type": "string"}},
                                "required": ["route_id"], "additionalProperties": False}},
           "waypoints": {"type": "array",
                         "items": {"type": "object",
                                   "properties": {**_LATLON, "name": {"type": "string"},
                                                  "kind": {"type": "string",
                                                           "enum": ["trailhead", "junction", "water", "camp",
                                                                    "summit", "pass", "hazard", "bailout",
                                                                    "viewpoint", "put_in", "take_out", "portage",
                                                                    "harbour", "anchorage", "other"]},
                                                  "note": {"type": "string",
                                                           "description": "Short note printed in the waypoint "
                                                                          "table"}},
                                   "required": ["lat", "lon", "name"], "additionalProperties": False}},
           "map": {"type": "object",
                   "properties": {"center_lat": {"type": "number"}, "center_lon": {"type": "number"},
                                  "scale": {"type": "integer", "description": "Scale denominator, e.g. 24000"},
                                  "orientation": {"type": "string", "enum": ["portrait", "landscape"]},
                                  "cols": {"type": "integer", "description": "Pages across (1-6)"},
                                  "rows": {"type": "integer", "description": "Pages down (1-6)"}},
                   "required": ["center_lat", "center_lon", "scale"], "additionalProperties": False}},
          ["title", "routes", "waypoints"]),
]

WEB_TOOLS = [
    {"type": "web_search_20260209", "name": "web_search", "max_uses": 8},
    {"type": "web_fetch_20260209", "name": "web_fetch", "max_uses": 6},
]

_TYPES = {"string": str, "number": (int, float), "integer": int, "boolean": bool, "array": list, "object": dict}


def _validate(value, schema: dict, path: str = "input") -> str | None:
    """Minimal JSON-schema check. Tool inputs are streamed eagerly, so the API does not validate them."""
    t = schema.get("type")
    if t and (not isinstance(value, _TYPES[t]) or (t in ("number", "integer") and isinstance(value, bool))):
        return f"{path} must be {t}"
    if "enum" in schema and value not in schema["enum"]:
        return f"{path} must be one of {schema['enum']}"
    if t == "object":
        for k in schema.get("required", []):
            if k not in value:
                return f"{path}.{k} is required"
        for k, v in value.items():
            sub = schema.get("properties", {}).get(k)
            if sub is None:
                if schema.get("additionalProperties") is False:
                    return f"{path}.{k} is not a known field"
                continue
            err = _validate(v, sub, f"{path}.{k}")
            if err:
                return err
    if t == "array":
        if len(value) < schema.get("minItems", 0):
            return f"{path} needs at least {schema['minItems']} items"
        if len(value) > schema.get("maxItems", 10**9):
            return f"{path} allows at most {schema['maxItems']} items"
        for i, v in enumerate(value):
            err = _validate(v, schema.get("items", {}), f"{path}[{i}]")
            if err:
                return err
    return None


def status() -> dict:
    if os.getenv("ANTHROPIC_API_KEY") or os.getenv("ANTHROPIC_AUTH_TOKEN"):
        return {"enabled": True, "model": CLAUDE_MODEL, "reason": ""}
    return {"enabled": False, "model": CLAUDE_MODEL,
            "reason": "Add ANTHROPIC_API_KEY to the .env file next to run.bat and restart to enable the planner."}


# ------------------------------------------------------------ tool handlers
def _check_ll(lat: float, lon: float) -> None:
    if not (-85 <= lat <= 85 and -180 <= lon <= 180):
        raise ValueError(f"coordinates out of range: {lat}, {lon}")


async def _t_geocode(a: dict, _ctx: dict):
    res = await osm.geocode(a["query"])
    return [{"name": r["name"], "lat": round(r["lat"], 5), "lon": round(r["lon"], 5), "type": r["type"]}
            for r in res] or "No matches. Try a different spelling or a nearby town."


async def _t_find_trails(a: dict, _ctx: dict):
    _check_ll(a["lat"], a["lon"])
    res = await osm.find_trails(a["lat"], a["lon"], a.get("radius_km", 8.0))
    return res or "No named trails or hiking routes are mapped within this radius."


async def _t_find_pois(a: dict, _ctx: dict):
    _check_ll(a["lat"], a["lon"])
    res = await osm.find_pois(a["lat"], a["lon"], a.get("radius_km", 8.0), a.get("kinds"))
    return res or "Nothing of these kinds is mapped within this radius."


async def _t_plan_route(a: dict, ctx: dict):
    pts = []
    for w in a["waypoints"]:
        _check_ll(w["lat"], w["lon"])
        pts.append([w["lon"], w["lat"]])
    profile = a.get("profile", "hiking")
    mode = routing.mode_of(profile)
    res = await routing.snap_route(pts, profile)
    stats = await routing.route_stats(res["coords"], mode=mode)
    rid = "r" + uuid.uuid4().hex[:8]
    ROUTES[rid] = {"route_id": rid, "name": a["name"], "coords": res["coords"], "stats": stats, "mode": mode,
                   "snapped": res["snapped"], "created": time.time()}
    total = stats["distance_m"]
    if mode != "foot":
        line = res["coords"]
        step = max(1, len(line) // 12)
        return {
            "route_id": rid, "travel": mode, "snapped_to_water": res["snapped"], "method": res.get("method"),
            "note": res.get("note"),
            "distance_km": round(total / 1000, 2), "distance_mi": round(total / 1609.344, 2),
            "distance_nm": round(total / water.NM, 2),
            "still_water_hours": stats.get("naismith_hours"), "assumed_speed_kmh": stats.get("speed_kmh"),
            "put_in_ele_m": stats.get("start_ele_m"), "take_out_ele_m": stats.get("end_ele_m"),
            "hazards_on_route": [{"kind": h["kind"], "name": h.get("name"), "lat": h["lat"], "lon": h["lon"],
                                  "km_along": round(h["m_along"] / 1000, 2),
                                  **({"grade": h["grade"]} if h.get("grade") else {})}
                                 for h in res.get("hazards", [])],
            "points_along_route": [{"lat": round(c[1], 5), "lon": round(c[0], 5)} for c in line[::step] + [line[-1]]],
            "caution": water.CAVEAT,
        }
    samples = []
    prof = stats.get("profile") or []
    if prof:
        step = max(1, len(prof) // 10)
        for d, e in prof[::step] + [prof[-1]]:
            lon, lat = routing.point_at_distance(res["coords"], d)
            samples.append({"km": round(d / 1000, 2), "lat": round(lat, 5), "lon": round(lon, 5), "ele_m": e})
    imp = ctx["units"] == "imperial"
    return {
        "route_id": rid, "snapped_to_trails": res["snapped"], "note": res.get("note"),
        "distance_km": round(total / 1000, 2), "distance_mi": round(total / 1609.344, 2),
        "ascent_m": stats.get("ascent_m"), "descent_m": stats.get("descent_m"),
        "ascent_ft": round(stats["ascent_m"] / 0.3048) if imp and stats.get("ascent_m") is not None else None,
        "min_ele_m": stats.get("min_ele_m"), "max_ele_m": stats.get("max_ele_m"),
        "naismith_moving_hours": stats.get("naismith_hours"),
        "samples_along_route": samples,
    }


async def _t_get_elevation(a: dict, _ctx: dict):
    pts = [[p["lon"], p["lat"]] for p in a["points"]]
    ele = await dem.sample_elevations(pts)
    return [{"lat": p["lat"], "lon": p["lon"], "ele_m": e, "ele_ft": None if e is None else round(e / 0.3048)}
            for p, e in zip(a["points"], ele)]


async def _t_get_weather(a: dict, ctx: dict):
    _check_ll(a["lat"], a["lon"])
    return await weather.forecast(a["lat"], a["lon"], ctx["units"], int(a.get("days", 10)))


async def _t_find_water_features(a: dict, _ctx: dict):
    _check_ll(a["lat"], a["lon"])
    res = await osm.find_water_features(a["lat"], a["lon"], a.get("radius_km", 10.0), a.get("kinds"))
    return res or "Nothing of these kinds is mapped within this radius."


async def _t_get_marine_forecast(a: dict, ctx: dict):
    _check_ll(a["lat"], a["lon"])
    return await weather.marine(a["lat"], a["lon"], ctx["units"], int(a.get("days", 7)))


async def _t_get_river_gauges(a: dict, _ctx: dict):
    _check_ll(a["lat"], a["lon"])
    return await weather.river_gauges(a["lat"], a["lon"], a.get("radius_km", 25.0))


async def _t_get_declination(a: dict, _ctx: dict):
    _check_ll(a["lat"], a["lon"])
    date = dt.date.fromisoformat(a["date"]) if a.get("date") else None
    return magnetic.declination(a["lat"], a["lon"], 0.0, date)


async def _t_submit_plan(a: dict, ctx: dict):
    routes, missing = [], []
    for r in a["routes"]:
        stored = ROUTES.get(r["route_id"])
        if not stored:
            missing.append(r["route_id"])
            continue
        routes.append({"route_id": stored["route_id"], "name": r.get("name") or stored["name"],
                       "coords": stored["coords"], "mode": stored.get("mode", "foot"),
                       "stats": {k: v for k, v in stored["stats"].items()}})
    if missing:
        raise ValueError(f"unknown route_id(s): {missing}. Use ids returned by plan_route in this conversation.")
    for w in a["waypoints"]:
        _check_ll(w["lat"], w["lon"])
    plan = {"title": a["title"], "subtitle": a.get("subtitle", ""), "routes": routes,
            "waypoints": [{"name": w["name"], "lat": w["lat"], "lon": w["lon"], "kind": w.get("kind", "other"),
                           "note": w.get("note", "")} for w in a["waypoints"]],
            "map": a.get("map")}
    ctx["plan"] = plan
    return (f"Plan placed on the map: {len(routes)} route(s), {len(plan['waypoints'])} waypoint(s). "
            "Now write the trip plan text for the person.")


HANDLERS = {"geocode": _t_geocode, "find_trails": _t_find_trails, "find_pois": _t_find_pois,
            "plan_route": _t_plan_route, "get_elevation": _t_get_elevation, "get_weather": _t_get_weather,
            "get_declination": _t_get_declination, "submit_plan": _t_submit_plan,
            "find_water_features": _t_find_water_features, "get_marine_forecast": _t_get_marine_forecast,
            "get_river_gauges": _t_get_river_gauges}
SCHEMAS = {t["name"]: t["input_schema"] for t in TOOLS}
LABELS = {"geocode": "Looking up", "find_trails": "Finding trails near", "find_pois": "Finding water, camps and "
          "landmarks near", "plan_route": "Routing", "get_elevation": "Reading elevations",
          "get_weather": "Fetching forecast for", "get_declination": "Computing declination",
          "submit_plan": "Placing the plan on the map", "find_water_features": "Finding launches and hazards near",
          "get_marine_forecast": "Fetching the wave forecast for", "get_river_gauges": "Reading river gauges near"}


def _describe(name: str, a: dict) -> str:
    label = LABELS.get(name, name)
    try:
        if name == "geocode":
            return f"{label} \"{a['query']}\""
        if name in ("find_trails", "find_pois", "get_weather", "find_water_features", "get_marine_forecast",
                    "get_river_gauges"):
            return f"{label} {a['lat']:.3f}, {a['lon']:.3f}"
        if name == "plan_route":
            how = {"paddle": " by water", "sail": " by sea"}.get(a.get("profile"), "")
            return f"{label} \"{a['name']}\"{how} through {len(a['waypoints'])} points"
    except Exception:
        pass
    return label


async def _run_tool(block, ctx: dict) -> dict:
    args = block.input
    err = _validate(args, SCHEMAS[block.name]) if block.name in SCHEMAS else f"unknown tool {block.name}"
    if err:
        return {"type": "tool_result", "tool_use_id": block.id, "is_error": True,
                "content": f"Invalid input: {err}. Re-send the call with corrected arguments."}
    try:
        result = await HANDLERS[block.name](args, ctx)
        text = result if isinstance(result, str) else json.dumps(result, ensure_ascii=False, default=str)
        if len(text) > 24000:
            text = text[:24000] + "\n...[truncated: narrow the radius or filter by kind for the rest]"
        return {"type": "tool_result", "tool_use_id": block.id, "content": text}
    except Exception as e:
        return {"type": "tool_result", "tool_use_id": block.id, "is_error": True,
                "content": f"{type(e).__name__}: {e}"}


def _context_text(body) -> str:
    lines = [f"Today is {dt.date.today().isoformat()}. Unit system: {body.units}."]
    if body.lat is not None and body.lon is not None:
        lines.append(f"The map is currently centred on {body.lat:.5f}, {body.lon:.5f}.")
    if body.bbox and len(body.bbox) == 4:
        s, w, n, e = body.bbox
        lines.append(f"Visible area: south {s:.4f}, west {w:.4f}, north {n:.4f}, east {e:.4f}.")
    for r in body.routes:
        if len(r.coords) >= 2:
            km = float(geo.cumulative_distance(r.coords)[-1]) / 1000
            a, b = r.coords[0], r.coords[-1]
            lines.append(f"Route already on the map: \"{r.name}\", {km:.1f} km, from {a[1]:.5f},{a[0]:.5f} "
                         f"to {b[1]:.5f},{b[0]:.5f}.")
    for w in body.waypoints:
        lines.append(f"Waypoint already on the map: \"{w.name}\" at {w.lat:.5f}, {w.lon:.5f}.")
    return "\n".join(lines)


def _cost(model: str, usage: dict) -> float | None:
    price = PRICES.get(model)
    if not price:
        return None
    pin, pout = price
    return round((usage["input"] * pin + usage["cache_write"] * pin * 1.25 + usage["cache_read"] * pin * 0.1
                  + usage["output"] * pout) / 1e6 + usage["web_searches"] * 0.01, 4)


async def plan(body):
    """Async generator of UI events for one planner turn."""
    sid = body.session_id if body.session_id in SESSIONS else uuid.uuid4().hex[:12]
    sess = SESSIONS.setdefault(sid, {"messages": [], "created": time.time()})
    while len(SESSIONS) > 20:
        SESSIONS.pop(min(SESSIONS, key=lambda k: SESSIONS[k]["created"]))
    messages: list = sess["messages"]
    start_len = len(messages)
    messages.append({"role": "user", "content": f"<map_context>\n{_context_text(body)}\n</map_context>\n\n"
                                                + body.prompt.strip()})
    yield {"type": "session", "session_id": sid}

    ctx = {"units": body.units, "plan": None}
    tools = TOOLS + (WEB_TOOLS if body.web else [])
    usage = {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0, "web_searches": 0}
    client = anthropic.AsyncAnthropic()
    # If a safety classifier declines a request, the API re-runs it on a fallback model.
    fallback_args = ({"betas": ["server-side-fallback-2026-07-01"], "fallbacks": "default"}
                     if CLAUDE_MODEL in FALLBACK_MODELS else {})
    json_retries = 0
    failed = None
    try:
        for _turn in range(MAX_TURNS):
            try:
                async with client.beta.messages.stream(
                    model=CLAUDE_MODEL,
                    max_tokens=32000,
                    system=[{"type": "text", "text": SYSTEM, "cache_control": {"type": "ephemeral"}}],
                    tools=tools,
                    messages=messages,
                    thinking={"type": "adaptive", "display": "summarized"},
                    output_config={"effort": CLAUDE_EFFORT},
                    # Cache the growing conversation so each tool round re-reads it at a tenth of the price.
                    cache_control={"type": "ephemeral"},
                    **fallback_args,
                ) as stream:
                    async for event in stream:
                        if event.type == "content_block_start":
                            blk = event.content_block
                            if blk.type == "server_tool_use":
                                yield {"type": "status", "text": "Searching the web..." if blk.name == "web_search"
                                       else "Reading a web page..."}
                            elif blk.type == "thinking":
                                yield {"type": "status", "text": "Thinking..."}
                        elif event.type == "content_block_delta":
                            if event.delta.type == "text_delta":
                                yield {"type": "text", "delta": event.delta.text}
                            elif event.delta.type == "thinking_delta" and event.delta.thinking:
                                yield {"type": "thinking", "delta": event.delta.thinking}
                    msg = await stream.get_final_message()
                json_retries = 0
            except ValueError:
                # The SDK could not parse a streamed tool input at all; re-issue the turn (bounded).
                json_retries += 1
                if json_retries > 2:
                    raise
                continue

            u = msg.usage
            usage["input"] += u.input_tokens or 0
            usage["output"] += u.output_tokens or 0
            usage["cache_read"] += getattr(u, "cache_read_input_tokens", 0) or 0
            usage["cache_write"] += getattr(u, "cache_creation_input_tokens", 0) or 0
            stu = getattr(u, "server_tool_use", None)
            usage["web_searches"] += (getattr(stu, "web_search_requests", 0) or 0) if stu else 0

            tool_uses = [b for b in msg.content if b.type == "tool_use"]
            if msg.stop_reason == "refusal":
                failed = "Claude declined this request."
                break
            if msg.stop_reason == "max_tokens" and tool_uses:
                # A truncated tool call must not run, and must not stay in the history unanswered.
                failed = "The response was cut off mid-step. Try a narrower request."
                break
            messages.append({"role": "assistant", "content": msg.content})
            if msg.stop_reason == "pause_turn":  # long server-side tool turn; resend to continue
                continue
            if not tool_uses:
                if msg.stop_reason == "max_tokens":
                    yield {"type": "status", "text": "The answer hit the length limit and may be incomplete."}
                break
            for b in tool_uses:
                yield {"type": "tool", "text": _describe(b.name, b.input if isinstance(b.input, dict) else {})}
            results = await asyncio.gather(*(_run_tool(b, ctx) for b in tool_uses))
            # All results go back in one user message so parallel tool calls keep working.
            messages.append({"role": "user", "content": list(results)})
            if ctx["plan"]:
                yield {"type": "plan", "plan": ctx["plan"]}
                ctx["plan"] = None
        else:
            failed = "Stopped after too many steps. Ask a follow-up to continue."
    except anthropic.AuthenticationError:
        failed = "The Claude API key was rejected. Check ANTHROPIC_API_KEY in .env."
    except anthropic.PermissionDeniedError as e:
        failed = f"The API key is not allowed to do this: {e.message}"
    except anthropic.NotFoundError:
        failed = f"Model '{CLAUDE_MODEL}' was not found. Check CLAUDE_MODEL in .env."
    except anthropic.RateLimitError:
        failed = "Rate limited by the Claude API. Wait a minute and try again."
    except anthropic.BadRequestError as e:
        failed = f"The Claude API rejected the request: {e.message}"
    except anthropic.APIStatusError as e:
        failed = f"Claude API error {e.status_code}. Try again shortly."
    except anthropic.APIConnectionError:
        failed = "Could not reach the Claude API. Check the internet connection."
    except Exception as e:  # keep the UI informed whatever happens
        failed = f"{type(e).__name__}: {e}"
    finally:
        await client.close()

    if failed:
        # Roll back to the last consistent point so a retry starts clean.
        del messages[start_len:]
        yield {"type": "error", "message": failed}
    yield {"type": "done", "usage": usage, "model": CLAUDE_MODEL, "cost_usd": _cost(CLAUDE_MODEL, usage)}
