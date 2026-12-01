"""Magnetic declination from the World Magnetic Model (computed locally, no API)."""
from __future__ import annotations

import datetime as dt
from functools import lru_cache

from pygeomag import GeoMag

from . import geo


@lru_cache(maxsize=1)
def _model() -> GeoMag:
    return GeoMag()  # bundled WMM2025 coefficients (valid 2025.0 - 2030.0)


def decimal_year(d: dt.date) -> float:
    start = dt.date(d.year, 1, 1)
    days = (dt.date(d.year + 1, 1, 1) - start).days
    return d.year + (d - start).days / days


def declination(lat: float, lon: float, alt_m: float = 0.0, date: dt.date | None = None) -> dict:
    """Declination (east positive), yearly drift, grid convergence and G-M angle."""
    date = date or dt.date.today()
    year = decimal_year(date)
    gm = _model()
    out_of_range = not (2025.0 <= year < 2030.0)
    alt_km = max(0.0, (alt_m or 0.0) / 1000.0)
    now = gm.calculate(glat=lat, glon=lon, alt=alt_km, time=year, allow_date_outside_lifespan=True)
    nxt = gm.calculate(glat=lat, glon=lon, alt=alt_km, time=year + 1.0, allow_date_outside_lifespan=True)
    change = ((nxt.d - now.d + 180) % 360) - 180
    conv = geo.grid_convergence(lat, lon)
    return {
        "declination": round(float(now.d), 2),
        "inclination": round(float(now.i), 2),
        "annual_change": round(float(change), 3),
        "grid_convergence": round(conv, 2),
        "grid_magnetic_angle": round(float(now.d) - conv, 2),
        "model": "WMM2025",
        "date": date.isoformat(),
        "model_out_of_range": out_of_range,
    }


def fmt_angle(deg: float, places: int = 1) -> str:
    """12.3° E / 4.0° W style."""
    if abs(deg) < 0.05:
        return "0.0°"
    return f"{abs(deg):.{places}f}° {'E' if deg > 0 else 'W'}"
