"""OpenStreetMap access: geocoding (Nominatim/Photon) and feature queries (Overpass)."""
from __future__ import annotations

import asyncio
import hashlib
import json
import math
import time


from . import geo
from .config import CACHE_DIR, NOMINATIM_URL, OVERPASS_ENDPOINTS, PHOTON_URL
from .tiles import http

OSM_CACHE = CACHE_DIR / "osm"
OSM_CACHE.mkdir(parents=True, exist_ok=True)
OVERPASS_TTL = 7 * 86400

_nominatim_lock = asyncio.Lock()
_nominatim_last = 0.0
_overpass_sem = asyncio.Semaphore(2)

# POI kinds understood by the renderer / legend, in label priority order.
POI_KINDS = {
    "peak": "Peak", "saddle": "Saddle / pass", "spring": "Spring", "water": "Drinking water",
    "camp": "Campsite", "hut": "Hut", "shelter": "Shelter", "trailhead": "Trailhead",
    "parking": "Parking", "viewpoint": "Viewpoint", "waterfall": "Waterfall", "ford": "Ford / crossing",
    "cave": "Cave", "toilets": "Toilets", "ranger": "Ranger station", "phone": "Emergency phone",
}
WATER_KINDS = {"spring", "water", "waterfall", "ford"}


# ---------------------------------------------------------------- geocoding
async def geocode(query: str, limit: int = 6) -> list[dict]:
    query = query.strip()
    if not query:
        return []
    ll = geo.parse_latlon(query)
    if ll:
        return [{"name": geo.fmt_latlon(*ll), "lat": ll[0], "lon": ll[1], "type": "coordinates", "bbox": None}]
    cache = OSM_CACHE / f"geo_{hashlib.sha1(('v2|' + query.lower()).encode()).hexdigest()[:20]}.json"
    if cache.exists() and time.time() - cache.stat().st_mtime < 30 * 86400:
        return json.loads(cache.read_text("utf-8"))
    async def nominatim(q: str = query) -> list[dict]:
        out = []
        try:
            data = await _nominatim("/search", {"q": q, "format": "jsonv2", "limit": 10, "addressdetails": 0})
        except Exception:
            return out
        for r in data:
            bb = r.get("boundingbox")
            out.append({
                "name": r.get("display_name", query), "lat": float(r["lat"]), "lon": float(r["lon"]),
                "type": (r.get("type") or r.get("category") or "").replace("_", " "),
                "bbox": [float(bb[0]), float(bb[2]), float(bb[1]), float(bb[3])] if bb else None,  # s,w,n,e
                "_bonus": _outdoor_bonus(r.get("category"), r.get("type")),
                "_score": 1.0 - 0.07 * len(out) + float(r.get("importance") or 0),
            })
        return out

    async def photon() -> list[dict]:
        out = []
        try:
            r = await http().get(PHOTON_URL, params={"q": query, "limit": 8, "lang": "en"}, timeout=12.0)
            feats = r.json().get("features", [])
        except Exception:
            return out
        for rank, f in enumerate(feats):
            p, (lon, lat) = f["properties"], f["geometry"]["coordinates"]
            if not p.get("name"):
                continue
            name = ", ".join(x for x in (p.get("name"), p.get("county"), p.get("state"), p.get("country")) if x)
            ext = p.get("extent")
            out.append({"name": name, "lat": lat, "lon": lon, "type": (p.get("osm_value") or "").replace("_", " "),
                        "bbox": [ext[3], ext[0], ext[1], ext[2]] if ext else None,
                        "_bonus": _outdoor_bonus(p.get("osm_key"), p.get("osm_value")),
                        "_score": 0.8 - 0.07 * rank})
        return out

    # Two free geocoders with different strengths; outdoor features are ranked first because
    # hikers usually mean the mountain, not the street named after it.
    found = await asyncio.gather(nominatim(), photon())
    pool = found[0] + found[1]
    if "," in query and not any(r["_bonus"] >= 1.0 for r in pool):
        # "Half Dome, Yosemite" finds a street in Utah. Search the feature on its own and keep
        # the matches that lie near the place named after the comma.
        head, tail = (part.strip() for part in query.split(",", 1))
        if head and tail:
            anchors = (await nominatim(tail)) + pool
            for r in await nominatim(head) if anchors else []:
                km = min(float(geo.haversine(r["lat"], r["lon"], a["lat"], a["lon"])) for a in anchors) / 1000.0
                if km < 150:
                    r["_score"] += 2.0 - km / 150.0
                    pool.append(r)
    # The thing that is called exactly what was typed beats things merely named after it
    # ("Lake Travis" is the lake, not the dam of a pond at Lake Travis High School).
    wanted = query.split(",")[0].strip().casefold()
    for r in pool:
        if r["name"].split(",")[0].strip().casefold() == wanted:
            r["_score"] += 0.8
    results: list[dict] = []
    for r in sorted(pool, key=lambda x: -(x["_score"] + x["_bonus"])):
        if any(float(geo.haversine(r["lat"], r["lon"], o["lat"], o["lon"])) < 400 for o in results):
            continue
        r.pop("_score")
        r.pop("_bonus")
        results.append(r)
        if len(results) >= limit:
            break
    if results:
        cache.write_text(json.dumps(results), "utf-8")
    return results


def _outdoor_bonus(cat: str | None, typ: str | None) -> float:
    if cat in ("natural", "waterway", "route") or typ in ("national_park", "protected_area", "nature_reserve"):
        return 1.0
    if typ in ("alpine_hut", "wilderness_hut", "camp_site", "viewpoint", "trailhead", "park", "path", "footway",
               "track"):
        return 0.6
    if cat in ("highway", "building", "shop", "amenity", "office", "tourism"):
        return -0.6
    return 0.0


async def reverse(lat: float, lon: float) -> str:
    """Short human name for a point (used as the default map title)."""
    cache = OSM_CACHE / f"rev_{lat:.3f}_{lon:.3f}.json"
    if cache.exists():
        return json.loads(cache.read_text("utf-8")).get("name", "")
    name = ""
    try:
        d = await _nominatim("/reverse", {"lat": lat, "lon": lon, "format": "jsonv2", "zoom": 12})
        a = d.get("address", {})
        primary = (d.get("name") or a.get("hamlet") or a.get("village") or a.get("town") or a.get("city")
                   or a.get("municipality") or a.get("county") or "")
        region = a.get("state") or a.get("region") or a.get("country") or ""
        name = ", ".join(x for x in (primary, region) if x)
        cache.write_text(json.dumps({"name": name}), "utf-8")
    except Exception:
        pass
    return name


async def _nominatim(path: str, params: dict):
    """Nominatim's usage policy allows at most one request per second."""
    global _nominatim_last
    async with _nominatim_lock:
        wait = 1.1 - (time.time() - _nominatim_last)
        if wait > 0:
            await asyncio.sleep(wait)
        try:
            r = await http().get(NOMINATIM_URL + path, params=params)
            r.raise_for_status()
            return r.json()
        finally:
            _nominatim_last = time.time()


# ----------------------------------------------------------------- overpass
async def overpass(query: str, ttl: float = OVERPASS_TTL) -> dict:
    key = hashlib.sha1(query.encode()).hexdigest()[:24]
    cache = OSM_CACHE / f"op_{key}.json"
    if cache.exists() and time.time() - cache.stat().st_mtime < ttl:
        return json.loads(cache.read_text("utf-8"))
    last_err: Exception | None = None
    async with _overpass_sem:
        for attempt in range(2):
            for url in OVERPASS_ENDPOINTS[: 2 + attempt * 2]:
                try:
                    r = await http().post(url, data={"data": query}, timeout=100.0)
                    if r.status_code == 200 and r.headers.get("content-type", "").startswith("application/json"):
                        data = r.json()
                        if "elements" in data:
                            cache.write_text(json.dumps(data), "utf-8")
                            return data
                    last_err = RuntimeError(f"Overpass {url} -> HTTP {r.status_code}")
                except Exception as e:  # network trouble: try the next mirror
                    last_err = e
            await asyncio.sleep(2.0)
    if cache.exists():  # stale beats nothing
        return json.loads(cache.read_text("utf-8"))
    raise RuntimeError(f"Overpass unavailable: {last_err}")


def _snap_bbox(s, w, n, e, step=0.01):
    """Round outward so nearby requests share a cache entry."""
    return (math.floor(s / step) * step, math.floor(w / step) * step,
            math.ceil(n / step) * step, math.ceil(e / step) * step)


async def fetch_features(s: float, w: float, n: float, e: float, roads: bool = False) -> dict:
    """Hiking-relevant OSM data for a lat/lon bbox as a GeoJSON FeatureCollection."""
    s, w, n, e = _snap_bbox(s, w, n, e)
    area_deg2 = (n - s) * (e - w)
    if area_deg2 > 1.5:
        raise RuntimeError("Area too large for OpenStreetMap overlay data; zoom in or use a larger map scale.")
    road_q = ('way["highway"~"^(motorway|trunk|primary|secondary|tertiary|unclassified|residential|service|'
              'motorway_link|trunk_link|primary_link|secondary_link|tertiary_link|road)$"];') if roads else ""
    q = f"""[out:json][timeout:90][maxsize:268435456][bbox:{s:.4f},{w:.4f},{n:.4f},{e:.4f}];
(
  way["highway"~"^(path|bridleway|track|via_ferrata)$"]["access"!~"^(private|no)$"];
  way["highway"~"^(footway|steps)$"]["footway"!~"^(sidewalk|crossing|access_aisle|traffic_island|link)$"]["access"!~"^(private|no)$"]["indoor"!="yes"];
  way["waterway"~"^(river|stream|canal)$"];
  way["natural"~"^(water|glacier)$"];
  relation["natural"~"^(water|glacier)$"]["type"="multipolygon"];
  {road_q}
)->.g;
.g out geom qt;
(
  node["natural"~"^(peak|volcano|saddle|spring|cave_entrance)$"];
  node["mountain_pass"="yes"];
  node["amenity"~"^(drinking_water|water_point|shelter|toilets|parking|ranger_station)$"];
  node["tourism"~"^(camp_site|alpine_hut|wilderness_hut|viewpoint)$"];
  node["waterway"="waterfall"];
  node["ford"~"^(yes|stepping_stones)$"];
  node["highway"="trailhead"];
  node["emergency"="phone"];
)->.n;
.n out qt;
(
  way["amenity"~"^(shelter|toilets|parking|ranger_station)$"];
  way["tourism"~"^(camp_site|alpine_hut|wilderness_hut)$"];
)->.c;
.c out center tags qt;
"""
    data = await overpass(q)
    return to_geojson(data)


def _poi_kind(t: dict) -> str | None:
    nat, am, tour = t.get("natural"), t.get("amenity"), t.get("tourism")
    if nat in ("peak", "volcano"):
        return "peak"
    if nat == "saddle" or t.get("mountain_pass") == "yes":
        return "saddle"
    if nat == "spring":
        return "spring"
    if nat == "cave_entrance":
        return "cave"
    if am in ("drinking_water", "water_point"):
        return "water"
    if tour == "camp_site":
        return "camp"
    if tour in ("alpine_hut", "wilderness_hut"):
        return "hut"
    if am == "shelter":
        return "shelter"
    if t.get("highway") == "trailhead":
        return "trailhead"
    if am == "parking":
        if t.get("access") in ("private", "customers", "no", "permit") or t.get("parking") in (
                "street_side", "lane", "underground", "multi-storey", "rooftop"):
            return None
        return "parking"
    if tour == "viewpoint":
        return "viewpoint"
    if t.get("waterway") == "waterfall":
        return "waterfall"
    if t.get("ford") in ("yes", "stepping_stones"):
        return "ford"
    if am == "toilets":
        return "toilets"
    if am == "ranger_station":
        return "ranger"
    if t.get("emergency") == "phone":
        return "phone"
    return None


_PAVED = {"concrete", "paving_stones", "asphalt", "paved", "sett", "concrete:plates", "concrete:lanes", "bricks",
          "cobblestone"}


def _line_kind(t: dict) -> str | None:
    hw, ww, nat = t.get("highway"), t.get("waterway"), t.get("natural")
    if hw in ("footway", "steps"):
        # In towns most footways are pavements and plaza paths, not hiking trails. Keep the ones
        # that are named, part of a route, or not paved.
        if not t.get("name") and t.get("surface") in _PAVED:
            return None
        return "trail"
    if hw in ("path", "bridleway", "via_ferrata"):
        return "trail"
    if hw == "track":
        return "track"
    if hw:
        if hw.startswith(("motorway", "trunk", "primary")):
            return "road_major"
        return "road_minor"
    if ww == "river":
        return "river"
    if ww in ("stream", "canal"):
        return "stream"
    if nat == "water":
        return "lake"
    if nat == "glacier":
        return "glacier"
    return None


def _ele(t: dict) -> float | None:
    try:
        return float(str(t.get("ele", "")).replace(",", ".").split()[0])
    except (ValueError, IndexError):
        return None


def _assemble_rings(ways: list[list]) -> list[list]:
    """Join multipolygon member ways end-to-end into closed rings."""
    segs = [list(w) for w in ways if len(w) >= 2]
    rings = []
    while segs:
        ring = segs.pop()
        changed = True
        while ring[0] != ring[-1] and changed:
            changed = False
            for i, s in enumerate(segs):
                if s[0] == ring[-1]:
                    ring += s[1:]
                elif s[-1] == ring[-1]:
                    ring += s[-2::-1]
                elif s[-1] == ring[0]:
                    ring = s[:-1] + ring
                elif s[0] == ring[0]:
                    ring = s[:0:-1] + ring
                else:
                    continue
                segs.pop(i)
                changed = True
                break
        if len(ring) >= 4 and ring[0] == ring[-1]:
            rings.append(ring)
    return rings


def to_geojson(data: dict) -> dict:
    feats = []
    for el in data.get("elements", []):
        t = el.get("tags", {}) or {}
        typ = el["type"]
        if typ == "node":
            kind = _poi_kind(t)
            if kind:
                feats.append(_poi(el["id"], kind, t, el["lon"], el["lat"]))
        elif typ == "way" and "geometry" in el:
            kind = _line_kind(t)
            if not kind:
                continue
            coords = [[p["lon"], p["lat"]] for p in el["geometry"]]
            props = {"kind": kind, "name": t.get("name"), "id": f"w{el['id']}"}
            if kind in ("trail", "track"):
                props.update({k: t[k] for k in ("sac_scale", "trail_visibility", "surface", "ref", "tracktype",
                                                "access", "foot", "highway") if k in t})
            if kind in ("stream", "river") and t.get("intermittent") == "yes":
                props["intermittent"] = True
            if kind in ("lake", "glacier"):
                if len(coords) >= 4 and coords[0] == coords[-1]:
                    feats.append({"type": "Feature", "properties": props,
                                  "geometry": {"type": "Polygon", "coordinates": [coords]}})
                continue
            feats.append({"type": "Feature", "properties": props,
                          "geometry": {"type": "LineString", "coordinates": coords}})
        elif typ == "way" and "center" in el:
            kind = _poi_kind(t)
            if kind:
                feats.append(_poi(el["id"], kind, t, el["center"]["lon"], el["center"]["lat"]))
        elif typ == "relation":
            kind = _line_kind(t)
            if kind not in ("lake", "glacier"):
                continue
            outers = [[[p["lon"], p["lat"]] for p in m["geometry"]] for m in el.get("members", [])
                      if m.get("type") == "way" and m.get("role") in ("outer", "") and m.get("geometry")]
            inners = [[[p["lon"], p["lat"]] for p in m["geometry"]] for m in el.get("members", [])
                      if m.get("type") == "way" and m.get("role") == "inner" and m.get("geometry")]
            rings = _assemble_rings(outers) + _assemble_rings(inners)
            if rings:
                # Even-odd fill in the renderer makes inner rings into islands.
                feats.append({"type": "Feature",
                              "properties": {"kind": kind, "name": t.get("name"), "id": f"r{el['id']}"},
                              "geometry": {"type": "Polygon", "coordinates": rings}})
    return {"type": "FeatureCollection", "features": _drop_urban_clutter(feats)}


# Amenities that only matter to a hiker when they sit next to a trail (a city has thousands).
_TRAILSIDE_ONLY = {"parking", "toilets", "shelter", "water"}


def _drop_urban_clutter(feats: list[dict]) -> list[dict]:
    """Keep parking, toilets, shelters and taps only within ~200 m of a trail or track."""
    cell = 0.002  # degrees, roughly 200 m
    cells: set[tuple[int, int]] = set()
    for f in feats:
        pr = f["properties"]
        if f["geometry"]["type"] != "LineString" or pr["kind"] not in ("trail", "track"):
            continue
        if pr.get("highway") in ("footway", "steps") and not pr.get("name"):
            continue  # anonymous walkways (shopping centres, campuses) do not make a car park a trailhead
        pts = f["geometry"]["coordinates"]
        for (x0, y0), (x1, y1) in zip(pts, pts[1:]):
            n = max(1, int(max(abs(x1 - x0), abs(y1 - y0)) / cell) + 1)
            for i in range(n + 1):
                cells.add((math.floor((x0 + (x1 - x0) * i / n) / cell), math.floor((y0 + (y1 - y0) * i / n) / cell)))
    if not cells:
        return feats
    out = []
    for f in feats:
        if f["geometry"]["type"] == "Point" and f["properties"]["kind"] in _TRAILSIDE_ONLY:
            x, y = f["geometry"]["coordinates"]
            cx, cy = math.floor(x / cell), math.floor(y / cell)
            if not any((cx + dx, cy + dy) in cells for dx in (-1, 0, 1) for dy in (-1, 0, 1)):
                continue
        out.append(f)
    return out


def _poi(osm_id, kind: str, t: dict, lon: float, lat: float) -> dict:
    props = {"kind": kind, "name": t.get("name"), "id": f"n{osm_id}"}
    ele = _ele(t)
    if ele is not None:
        props["ele"] = ele
    for k in ("seasonal", "intermittent", "drinking_water", "fee", "access", "capacity", "description",
              "opening_hours", "reservation"):
        if k in t:
            props[k] = t[k]
    return {"type": "Feature", "properties": props, "geometry": {"type": "Point", "coordinates": [lon, lat]}}


# ------------------------------------------------ planner-oriented queries
async def find_trails(lat: float, lon: float, radius_km: float = 8.0) -> list[dict]:
    """Named trails and hiking route relations around a point."""
    r = int(min(max(radius_km, 0.5), 40.0) * 1000)
    q = f"""[out:json][timeout:60];
(
  relation["route"~"^(hiking|foot)$"](around:{r},{lat:.5f},{lon:.5f});
)->.r;
.r out tags;
way["highway"~"^(path|footway|bridleway|track|steps)$"]["name"](around:{r},{lat:.5f},{lon:.5f});
out tags geom qt;
"""
    data = await overpass(q)
    routes, ways = [], {}
    for el in data.get("elements", []):
        t = el.get("tags", {}) or {}
        if el["type"] == "relation":
            routes.append({
                "name": t.get("name") or t.get("ref") or "(unnamed route)", "type": "hiking route (relation)",
                "ref": t.get("ref"), "network": t.get("network"), "official_length": t.get("distance"),
                "from": t.get("from"), "to": t.get("to"), "description": t.get("description"),
                "website": t.get("website"), "osm_relation_id": el["id"],
            })
        elif el["type"] == "way" and el.get("geometry"):
            name = t["name"]
            coords = [[p["lon"], p["lat"]] for p in el["geometry"]]
            w = ways.setdefault(name, {"name": name, "type": "trail", "length_km": 0.0, "points": [],
                                       "sac_scale": set(), "surface": set(), "highway": set()})
            w["length_km"] += float(geo.cumulative_distance(coords)[-1]) / 1000.0
            w["points"].append(coords[0])
            w["points"].append(coords[-1])
            for k in ("sac_scale", "surface", "highway"):
                if t.get(k):
                    w[k].add(t[k])
    out = []
    for w in ways.values():
        pts = w.pop("points")
        d = [float(geo.haversine(lat, lon, p[1], p[0])) for p in pts]
        near = pts[d.index(min(d))]
        far = pts[d.index(max(d))]
        w["length_km_within_radius"] = round(w.pop("length_km"), 2)
        w["nearest_point"] = {"lat": round(near[1], 5), "lon": round(near[0], 5), "km_away": round(min(d) / 1000, 2)}
        w["farthest_point"] = {"lat": round(far[1], 5), "lon": round(far[0], 5)}
        for k in ("sac_scale", "surface", "highway"):
            w[k] = sorted(w[k]) or None
        out.append({k: v for k, v in w.items() if v is not None})
    out.sort(key=lambda x: -x["length_km_within_radius"])
    routes = [{k: v for k, v in r_.items() if v is not None} for r_ in routes]
    return routes[:25] + out[:45]


def _water_kind(t: dict) -> str | None:
    ww, sea = t.get("waterway"), t.get("seamark:type")
    access = t.get("canoe", "") + " " + t.get("whitewater", "")
    if t.get("leisure") == "slipway":
        return "boat_ramp"
    if "put_in" in access or "egress" in access or ww == "access_point":
        return "canoe_access"
    if ww in ("weir", "dam", "waterfall", "rapids"):
        return ww
    if ww == "lock_gate" or t.get("lock") == "yes":
        return "lock"
    if t.get("leisure") == "marina":
        return "marina"
    if t.get("harbour") == "yes" or sea == "harbour":
        return "harbour"
    if sea in ("anchorage", "anchor_berth"):
        return "anchorage"
    if sea == "mooring":
        return "mooring"
    if t.get("amenity") == "boat_rental":
        return "boat_rental"
    if ww == "fuel" or sea == "small_craft_facility":
        return "boat_services"
    if t.get("man_made") == "lighthouse":
        return "lighthouse"
    if t.get("amenity") == "ferry_terminal":
        return "ferry_terminal"
    return None


WATER_FEATURES = ("boat_ramp", "canoe_access", "weir", "dam", "waterfall", "rapids", "lock", "marina", "harbour",
                  "anchorage", "mooring", "boat_rental", "boat_services", "lighthouse", "ferry_terminal")


async def find_water_features(lat: float, lon: float, radius_km: float = 10.0,
                              kinds: list[str] | None = None) -> list[dict]:
    """Launch sites, harbours and river hazards around a point, nearest first."""
    r = int(min(max(radius_km, 0.5), 50.0) * 1000)
    a = f"(around:{r},{lat:.5f},{lon:.5f})"
    q = f"""[out:json][timeout:60];
(
  nwr["leisure"~"^(slipway|marina)$"]{a};
  nwr["canoe"~"put_in|egress"]{a};
  nwr["whitewater"~"put_in|egress"]{a};
  nwr["waterway"~"^(access_point|weir|dam|waterfall|rapids|lock_gate|fuel)$"]{a};
  nwr["amenity"~"^(boat_rental|ferry_terminal)$"]{a};
  nwr["harbour"="yes"]{a};
  nwr["seamark:type"~"^(anchorage|anchor_berth|mooring|harbour|small_craft_facility)$"]{a};
  node["man_made"="lighthouse"]{a};
);
out center tags qt;
"""
    data = await overpass(q)
    out = []
    for el in data.get("elements", []):
        t = el.get("tags", {}) or {}
        kind = _water_kind(t)
        if not kind or (kinds and kind not in kinds) or t.get("access") in ("private", "no"):
            continue
        pos = el if el["type"] == "node" else el.get("center")
        if not pos:
            continue
        km = float(geo.haversine(lat, lon, pos["lat"], pos["lon"])) / 1000.0
        item = {"kind": kind, "name": t.get("name") or t.get("seamark:name"), "lat": round(pos["lat"], 5),
                "lon": round(pos["lon"], 5), "km_away": round(km, 2)}
        for k in ("access", "fee", "canoe", "boat", "motorboat", "description", "opening_hours", "operator",
                  "surface", "whitewater:rapid_grade", "whitewater:section_grade", "portage", "height", "website"):
            if k in t:
                item[k] = t[k]
        out.append({k: v for k, v in item.items() if v is not None})
    out.sort(key=lambda p: p["km_away"])
    return out[:90]


async def find_pois(lat: float, lon: float, radius_km: float = 8.0, kinds: list[str] | None = None) -> list[dict]:
    """Points of interest around a point, nearest first."""
    d_lat = min(max(radius_km, 0.5), 40.0) / 111.0
    d_lon = d_lat / max(0.2, math.cos(math.radians(lat)))
    fc = await fetch_features(lat - d_lat, lon - d_lon, lat + d_lat, lon + d_lon)
    out = []
    for f in fc["features"]:
        if f["geometry"]["type"] != "Point":
            continue
        p = dict(f["properties"])
        if kinds and p["kind"] not in kinds:
            continue
        x, y = f["geometry"]["coordinates"]
        km = float(geo.haversine(lat, lon, y, x)) / 1000.0
        if km > radius_km:
            continue
        p.pop("id", None)
        p.update({"lat": round(y, 5), "lon": round(x, 5), "km_away": round(km, 2)})
        out.append({k: v for k, v in p.items() if v is not None})
    out.sort(key=lambda p: p["km_away"])
    return out[:90]
