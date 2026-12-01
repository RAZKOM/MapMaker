"""Forecast (Open-Meteo, keyless) and sunrise/sunset (computed locally)."""
from __future__ import annotations

import datetime as dt
import math
from zoneinfo import ZoneInfo

from .config import OPEN_METEO_URL
from .tiles import http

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
                 "sunrise,sunset",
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
            "sunrise": (g("sunrise") or "")[-5:], "sunset": (g("sunset") or "")[-5:],
        })
    return {
        "timezone": d.get("timezone"), "utc_offset_seconds": d.get("utc_offset_seconds"),
        "model_elevation_m": d.get("elevation"),
        "units": {"temp": "°F" if imp else "°C", "wind": "mph" if imp else "km/h", "precip": "in" if imp else "mm",
                  "snow": "in" if imp else "cm"},
        "days": rows,
    }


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
