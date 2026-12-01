"""Request models shared by the API, the renderer and the planner."""
from __future__ import annotations

from pydantic import BaseModel, Field, field_validator

from .config import LAYERS, PAPERS


class RouteIn(BaseModel):
    name: str = "Route"
    color: str | None = None
    coords: list[list[float]] = Field(default_factory=list)  # [lon, lat(, ele)]
    mode: str = "foot"  # foot | paddle | sail: decides the time estimate and what the trip sheet shows


class WaypointIn(BaseModel):
    name: str = "Waypoint"
    lat: float
    lon: float
    kind: str = "waypoint"
    note: str = ""


class MapRequest(BaseModel):
    lat: float
    lon: float
    scale: int = 24000
    paper: str = "letter"
    orientation: str = "portrait"
    cols: int = 1
    rows: int = 1
    dpi: int = 300
    detail: int = 0  # base map sharpness: -1 larger labels, 0 balanced, +1 / +2 finer (4x / 16x the tiles)
    base: str = "opentopo"
    units: str = "imperial"  # imperial | metric
    contours: str = "auto"  # auto | on | off
    contour_interval: float | None = None  # in `units`; None = automatic
    hillshade: bool = False
    osm_trails: bool = False
    osm_water: bool = False
    osm_pois: bool = False
    waymarked: bool = False
    grid: str = "utm"  # utm | latlon | both | none
    mag_lines: bool = False
    north_arrow: bool = True  # true-north arrow drawn on the map face
    elevation: str = "standard"  # standard (worldwide tiles) | lidar (USGS 3DEP, US only, finest)
    slope_shading: bool = False  # tint slopes of 27 degrees and steeper
    title: str = ""
    subtitle: str = ""
    notes: str = ""
    date: str | None = None  # ISO date of the trip (declination, sun times)
    routes: list[RouteIn] = Field(default_factory=list)
    waypoints: list[WaypointIn] = Field(default_factory=list)
    overview: bool = True
    trip_sheet: bool = False
    forecast: bool = True
    plan_text: str = ""

    @field_validator("paper")
    @classmethod
    def _paper(cls, v):
        if v not in PAPERS:
            raise ValueError(f"unknown paper size '{v}'")
        return v

    @field_validator("base")
    @classmethod
    def _base(cls, v):
        if v not in LAYERS:
            raise ValueError(f"unknown base layer '{v}'")
        return v

    @field_validator("scale")
    @classmethod
    def _scale(cls, v):
        if not 1000 <= v <= 1_000_000:
            raise ValueError("scale must be between 1:1,000 and 1:1,000,000")
        return v

    @field_validator("cols", "rows")
    @classmethod
    def _grid(cls, v):
        if not 1 <= v <= 6:
            raise ValueError("cols/rows must be 1-6")
        return v

    @field_validator("elevation")
    @classmethod
    def _elevation(cls, v):
        if v not in ("standard", "lidar"):
            raise ValueError("elevation must be 'standard' or 'lidar'")
        return v

    @field_validator("detail")
    @classmethod
    def _detail(cls, v):
        return max(-1, min(2, v))

    @field_validator("lat")
    @classmethod
    def _lat(cls, v):
        if not -84 <= v <= 84:
            raise ValueError("latitude must be between -84 and 84")
        return v

    @field_validator("lon")
    @classmethod
    def _lon(cls, v):
        return ((v + 180) % 360) - 180


class PlanRequest(BaseModel):
    """One message to the trip planner, with what is currently on the map as context."""
    prompt: str
    session_id: str | None = None
    lat: float | None = None
    lon: float | None = None
    bbox: list[float] | None = None  # s, w, n, e of the current view
    units: str = "imperial"
    web: bool = True
    routes: list[RouteIn] = Field(default_factory=list)
    waypoints: list[WaypointIn] = Field(default_factory=list)
