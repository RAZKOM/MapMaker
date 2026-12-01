"""Static configuration: paths, data sources, paper sizes.

Every data source here is free and keyless. The only paid service the app can
talk to is the Claude API (optional, for the trip planner).
"""
from __future__ import annotations

import os
from pathlib import Path

from .runtime import IS_BROWSER, USER_AGENT  # noqa: F401  (re-exported)

BASE_DIR = Path(__file__).resolve().parent.parent
if not IS_BROWSER:
    from dotenv import load_dotenv

    load_dotenv(BASE_DIR / ".env")

# In the browser the "disk" is an in-memory file system that lasts for the page visit.
CACHE_DIR = Path("/tmp/mapmaker-cache") if IS_BROWSER else Path(os.getenv("MAPMAKER_CACHE_DIR", BASE_DIR / "cache"))
OUTPUT_DIR = Path("/tmp/mapmaker-output") if IS_BROWSER else Path(os.getenv("MAPMAKER_OUTPUT_DIR", BASE_DIR / "output"))
STATIC_DIR = BASE_DIR / "static"
FONT_DIR = Path(__file__).resolve().parent / "fonts"
for _d in (CACHE_DIR, OUTPUT_DIR):
    _d.mkdir(parents=True, exist_ok=True)

HOST = os.getenv("MAPMAKER_HOST", "127.0.0.1")
PORT = int(os.getenv("MAPMAKER_PORT", "8642"))

CLAUDE_MODEL = os.getenv("CLAUDE_MODEL", "claude-opus-5-5")
CLAUDE_EFFORT = os.getenv("CLAUDE_EFFORT", "medium")

# --------------------------------------------------------------------------
# Raster tile sources. `tile_budget` caps how many tiles one printed page may
# request from that server (lower for volunteer-run services); the renderer
# drops a zoom level rather than exceed it. `contours` / `trails` say what the cartography already
# contains so the renderer can pick sensible overlay defaults; `dark` flips
# overlay colours for imagery.
# --------------------------------------------------------------------------
LAYERS: dict[str, dict] = {
    "opentopo": {
        "name": "OpenTopoMap (worldwide topo)",
        "url": "https://{s}.tile.opentopomap.org/{z}/{x}/{y}.png",
        "subdomains": "abc", "ext": "png", "maxzoom": 17, "tile_budget": 520, "concurrency": 4,
        "contours": True, "trails": True, "dark": False, "coverage": "World",
        "attribution": "Map: © OpenTopoMap (CC-BY-SA), data © OpenStreetMap contributors, SRTM",
    },
    "usgs_topo": {
        "name": "USGS Topo (US only)",
        "url": "https://basemap.nationalmap.gov/arcgis/rest/services/USGSTopo/MapServer/tile/{z}/{y}/{x}",
        "ext": "jpg", "maxzoom": 16, "tile_budget": 1400, "concurrency": 8,
        "contours": True, "trails": False, "dark": False, "coverage": "US",
        "attribution": "Map: USGS The National Map (public domain)",
    },
    "usgs_imagery": {
        "name": "USGS Aerial Imagery (US only)",
        "url": "https://basemap.nationalmap.gov/arcgis/rest/services/USGSImageryOnly/MapServer/tile/{z}/{y}/{x}",
        "ext": "jpg", "maxzoom": 16, "tile_budget": 1400, "concurrency": 8,
        "contours": False, "trails": False, "dark": True, "coverage": "US",
        "attribution": "Imagery: USGS The National Map / NAIP (public domain)",
    },
    "esri_imagery": {
        "name": "Esri World Imagery (worldwide satellite)",
        "url": "https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}",
        "ext": "jpg", "maxzoom": 19, "tile_budget": 1400, "concurrency": 8,
        "contours": False, "trails": False, "dark": True, "coverage": "World",
        "attribution": "Imagery: Esri, Maxar, Earthstar Geographics, and the GIS User Community",
    },
    "s2cloudless": {
        "name": "Sentinel-2 Cloudless (worldwide, 10 m)",
        "url": "https://tiles.maps.eox.at/wmts/1.0.0/s2cloudless-2020_3857/default/g/{z}/{y}/{x}.jpg",
        "ext": "jpg", "maxzoom": 14, "tile_budget": 600, "concurrency": 6,
        "contours": False, "trails": False, "dark": True, "coverage": "World",
        "attribution": "Imagery: Sentinel-2 cloudless 2020 by EOX IT Services GmbH (CC BY-NC-SA 4.0), "
                       "contains modified Copernicus Sentinel data",
    },
    "cyclosm": {
        "name": "CyclOSM (worldwide, trails + contours)",
        "url": "https://{s}.tile-cyclosm.openstreetmap.fr/cyclosm/{z}/{x}/{y}.png",
        "subdomains": "abc", "ext": "png", "maxzoom": 18, "tile_budget": 520, "concurrency": 4,
        "contours": True, "trails": True, "dark": False, "coverage": "World",
        "attribution": "Map: CyclOSM, hosted by OpenStreetMap France; data © OpenStreetMap contributors",
    },
    "osm": {
        "name": "OpenStreetMap Standard",
        "url": "https://tile.openstreetmap.org/{z}/{x}/{y}.png",
        "ext": "png", "maxzoom": 19, "tile_budget": 250, "concurrency": 2,
        "contours": False, "trails": True, "dark": False, "coverage": "World",
        "attribution": "Map: © OpenStreetMap contributors (ODbL)",
    },
    "blank": {
        "name": "Custom vector (contours + OSM data, ink-saver)",
        "url": None, "ext": "png", "maxzoom": 16,
        "contours": False, "trails": False, "dark": False, "coverage": "World",
        "attribution": "",
    },
}

# Tile sources that are not selectable base maps.
AUX_LAYERS: dict[str, dict] = {
    "dem": {
        "url": "https://s3.amazonaws.com/elevation-tiles-prod/terrarium/{z}/{x}/{y}.png",
        "ext": "png", "maxzoom": 14, "concurrency": 12,
        "attribution": "Elevation: Mapzen Terrain Tiles on AWS (USGS 3DEP, SRTM, GMTED, ETOPO1 and others)",
    },
    "waymarked": {
        "url": "https://tile.waymarkedtrails.org/hiking/{z}/{x}/{y}.png",
        "ext": "png", "maxzoom": 17, "concurrency": 2,
        "attribution": "Hiking routes: Waymarked Trails (CC-BY-SA), data © OpenStreetMap contributors",
    },
}

OVERPASS_ENDPOINTS = [
    "https://overpass-api.de/api/interpreter",
    "https://maps.mail.ru/osm/tools/overpass/api/interpreter",
    "https://overpass.private.coffee/api/interpreter",
    "https://overpass.kumi.systems/api/interpreter",
]
NOMINATIM_URL = "https://nominatim.openstreetmap.org"
PHOTON_URL = "https://photon.komoot.io/api/"
BROUTER_URL = "https://brouter.de/brouter"
OPEN_METEO_URL = "https://api.open-meteo.com/v1/forecast"

# Paper sizes in inches (portrait).
PAPERS: dict[str, tuple[float, float, str]] = {
    "letter": (8.5, 11.0, "US Letter (8.5 × 11 in)"),
    "legal": (8.5, 14.0, "US Legal (8.5 × 14 in)"),
    "tabloid": (11.0, 17.0, "Tabloid (11 × 17 in)"),
    "a4": (8.268, 11.693, "A4"),
    "a3": (11.693, 16.535, "A3"),
    "a2": (16.535, 23.386, "A2"),
    "arch_c": (18.0, 24.0, "Arch C (18 × 24 in)"),
    "arch_d": (24.0, 36.0, "Arch D (24 × 36 in)"),
}

SCALES = [5000, 10000, 12000, 15000, 20000, 24000, 25000, 30000, 40000, 50000,
          62500, 63360, 75000, 100000, 125000, 150000, 200000, 250000]

# Hard cap on the base raster so very large sheets do not exhaust memory.
MAX_RASTER_PIXELS = 70_000_000
