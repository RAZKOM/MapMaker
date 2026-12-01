"""Forecast (Open-Meteo, keyless) and sunrise/sunset (computed locally)."""
from __future__ import annotations

import datetime as dt
import math
from zoneinfo import ZoneInfo

from . import geo
from .config import OPEN_METEO_URL
from .tiles import http

MARINE_URL = "https://marine-api.open-meteo.com/v1/marine"
USGS_IV_URL = "https://waterservices.usgs.gov/nwis/iv/"
_POINTS = ("N", "NNE", "NE", "ENE", "E", "ESE", "SE", "SSE", "S", "SSW", "SW", "WSW", "W", "WNW", "NW", "NNW")


def compass(deg: float | None) -> str:
    """16-point compass name for a direction in degrees ('' when unknown)."""
    return "" if deg is None else _POINTS[int((deg % 360) / 22.5 + 0.5) % 16]

WMO = {
    0: "Clear", 1: "Mostly clear", 2: "Partly cloudy", 3: "Overcast", 45: "Fog", 48: "Rime fog",
    51: "Light drizzle", 53: "Drizzle", 55: "Heavy drizzle", 56: "Freezing drizzle", 57: "Freezing drizzle",
    61: "Light rain", 63: "Rain", 65: "Heavy rain", 66: "Freezing rain", 67: "Freezing rain",
    71: "Light snow", 73: "Snow", 75: "Heavy snow", 77: "Snow grains", 80: "Showers", 81: "Showers",
    82: "Violent showers", 85: "Snow showers", 86: "Heavy snow showers", 95: "Thunderstorm",
    96: "Thunderstorm, hail", 99: "Thunderstorm, hail",
}


async def forecast(lat: float, lon: float, units: str = "imperial", days: int = 10) -> dict:
    """Daily forecast for a point. Raises on network failure."""
    imp = units == "imperial"
    r = await http().get(OPEN_METEO_URL, params={
        "latitude": round(lat, 4), "longitude": round(lon, 4), "timezone": "auto",
        "forecast_days": max(1, min(16, days)),
        "daily": "weather_code,temperature_2m_max,temperature_2m_min,precipitation_sum,"
                 "precipitation_probability_max,snowfall_sum,wind_speed_10m_max,wind_gusts_10m_max,"
                 "wind_direction_10m_dominant,sunrise,sunset",
        "temperature_unit": "fahrenheit" if imp else "celsius",
        "wind_speed_unit": "mph" if imp else "kmh",
        "precipitation_unit": "inch" if imp else "mm",
    }, timeout=20.0)
    r.raise_for_status()
    d = r.json()
    daily = d.get("daily", {})
    rows = []
    for i, day in enumerate(daily.get("time", [])):
        def g(k):
            v = daily.get(k) or []
            return v[i] if i < len(v) else None
        rows.append({
            "date": day, "summary": WMO.get(g("weather_code"), "-"),
            "t_max": g("temperature_2m_max"), "t_min": g("temperature_2m_min"),
            "precip": g("precipitation_sum"), "precip_prob": g("precipitation_probability_max"),
            "snow": g("snowfall_sum"), "wind": g("wind_speed_10m_max"), "gust": g("wind_gusts_10m_max"),
            "wind_dir": g("wind_direction_10m_dominant"), "wind_from": compass(g("wind_direction_10m_dominant")),
            "sunrise": (g("sunrise") or "")[-5:], "sunset": (g("sunset") or "")[-5:],
        })
    return {
        "timezone": d.get("timezone"), "utc_offset_seconds": d.get("utc_offset_seconds"),
        "model_elevation_m": d.get("elevation"),
        "units": {"temp": "°F" if imp else "°C", "wind": "mph" if imp else "km/h", "precip": "in" if imp else "mm",
                  "snow": "in" if imp else "cm"},
        "days": rows,
    }


_NO_MARINE = "No marine forecast for this point (inland, or too close to shore for the wave model)."
_NO_GAUGES = "No USGS stream gauges found here (the service covers the United States only)."


async def marine(lat: float, lon: float, units: str = "imperial", days: int = 7) -> dict | str:
    """Daily wave and swell forecast for a point at sea (Open-Meteo Marine, keyless)."""
    r = await http().get(MARINE_URL, params={
        "latitude": round(lat, 4), "longitude": round(lon, 4), "timezone": "auto",
        "forecast_days": max(1, min(8, days)),
        "daily": "wave_height_max,wave_direction_dominant,wave_period_max,wind_wave_height_max,"
                 "swell_wave_height_max,swell_wave_direction_dominant,swell_wave_period_max",
    }, timeout=20.0)
    if r.status_code != 200:
        return _NO_MARINE
    daily = r.json().get("daily", {})
    k = 3.28084 if units == "imperial" else 1.0
    rows = []
    for i, day in enumerate(daily.get("time", [])):
        def g(key, scale=1.0):
            v = daily.get(key) or []
            return round(v[i] * scale, 1) if i < len(v) and v[i] is not None else None
        if g("wave_height_max") is None:
            continue
        rows.append({"date": day, "wave_height_max": g("wave_height_max", k),
                     "waves_from": compass(g("wave_direction_dominant")), "wave_period_s": g("wave_period_max"),
                     "wind_wave_height_max": g("wind_wave_height_max", k),
                     "swell_height_max": g("swell_wave_height_max", k),
                     "swell_from": compass(g("swell_wave_direction_dominant")),
                     "swell_period_s": g("swell_wave_period_max")})
    if not rows:
        return _NO_MARINE
    return {"height_unit": "ft" if units == "imperial" else "m", "days": rows,
            "note": "Open-water wave model with cells several km wide: sheltered bays, channels and tide races "
                    "differ. Tides and currents are not included."}


async def river_gauges(lat: float, lon: float, radius_km: float = 25.0) -> list[dict] | str:
    """Live flow and stage from USGS stream gauges near a point (United States only, keyless)."""
    radius_km = min(max(radius_km, 2.0), 80.0)
    d_lat = radius_km / 111.0
    d_lon = d_lat / max(0.2, math.cos(math.radians(lat)))
    r = await http().get(USGS_IV_URL, params={
        "format": "json", "bBox": f"{lon - d_lon:.4f},{lat - d_lat:.4f},{lon + d_lon:.4f},{lat + d_lat:.4f}",
        "parameterCd": "00060,00065", "siteType": "ST", "siteStatus": "active"}, timeout=30.0)
    if r.status_code != 200:
        return _NO_GAUGES
    sites: dict[str, dict] = {}
    for ts in r.json().get("value", {}).get("timeSeries", []):
        try:
            info = ts["sourceInfo"]
            no = info["siteCode"][0]["value"]
            loc = info["geoLocation"]["geogLocation"]
            reading = ts["values"][0]["value"][-1]
            value = float(reading["value"])
            code = ts["variable"]["variableCode"][0]["value"]
        except (KeyError, IndexError, ValueError, TypeError):
            continue
        if value <= -999:  # the service's "no data" marker
            continue
        km = float(geo.haversine(lat, lon, loc["latitude"], loc["longitude"])) / 1000.0
        if km > radius_km:
            continue
        site = sites.setdefault(no, {"name": info.get("siteName"), "site": no, "lat": round(loc["latitude"], 5),
                                     "lon": round(loc["longitude"], 5), "km_away": round(km, 1),
                                     "url": f"https://waterdata.usgs.gov/monitoring-location/{no}/"})
        site["flow_cfs" if code == "00060" else "gauge_height_ft"] = value
        site["measured"] = reading.get("dateTime")
    return sorted(sites.values(), key=lambda s_: s_["km_away"])[:25] or _NO_GAUGES


def sun_times(lat: float, lon: float, date: dt.date, tz_name: str | None = None) -> dict | None:
    """Sunrise/sunset by the NOAA approximation. Times are local if tz_name is known, else UTC."""
    n = date.timetuple().tm_yday
    gamma = 2 * math.pi / 365.0 * (n - 1)
    eqtime = 229.18 * (0.000075 + 0.001868 * math.cos(gamma) - 0.032077 * math.sin(gamma)
                       - 0.014615 * math.cos(2 * gamma) - 0.040849 * math.sin(2 * gamma))
    decl = (0.006918 - 0.399912 * math.cos(gamma) + 0.070257 * math.sin(gamma)
            - 0.006758 * math.cos(2 * gamma) + 0.000907 * math.sin(2 * gamma)
            - 0.002697 * math.cos(3 * gamma) + 0.00148 * math.sin(3 * gamma))
    phi = math.radians(lat)
    cos_ha = math.cos(math.radians(90.833)) / (math.cos(phi) * math.cos(decl)) - math.tan(phi) * math.tan(decl)
    if abs(cos_ha) > 1:
        return None  # polar day / night
    ha = math.degrees(math.acos(cos_ha))
    rise_min = 720 - 4 * (lon + ha) - eqtime
    set_min = 720 - 4 * (lon - ha) - eqtime
    base = dt.datetime.combine(date, dt.time(0, 0), tzinfo=dt.timezone.utc)
    rise, sset = base + dt.timedelta(minutes=rise_min), base + dt.timedelta(minutes=set_min)
    label = "UTC"
    if tz_name:
        try:
            tz = ZoneInfo(tz_name)
            rise, sset, label = rise.astimezone(tz), sset.astimezone(tz), tz_name
        except Exception:
            pass
    daylight = (set_min - rise_min) / 60.0
    return {"sunrise": rise.strftime("%H:%M"), "sunset": sset.strftime("%H:%M"), "tz": label,
            "daylight_hours": round(daylight, 2)}
