"""Coordinate maths: Web Mercator, UTM (Krüger series), USNG/MGRS, distances."""
from __future__ import annotations

import math

import numpy as np

R_MERC = 6378137.0
MERC_MAX = math.pi * R_MERC  # 20037508.34
RES0 = 2 * MERC_MAX / 256.0  # metres per pixel at zoom 0 (equator)

# WGS84
_A = 6378137.0
_F = 1 / 298.257223563
_N = _F / (2 - _F)
_K0 = 0.9996
_AA = _A / (1 + _N) * (1 + _N**2 / 4 + _N**4 / 64)
_ALPHA = (_N / 2 - 2 * _N**2 / 3 + 5 * _N**3 / 16,
          13 * _N**2 / 48 - 3 * _N**3 / 5,
          61 * _N**3 / 240)
_BETA = (_N / 2 - 2 * _N**2 / 3 + 37 * _N**3 / 96,
         _N**2 / 48 + _N**3 / 15,
         17 * _N**3 / 480)
_DELTA = (2 * _N - 2 * _N**2 / 3 - 2 * _N**3,
          7 * _N**2 / 3 - 8 * _N**3 / 5,
          56 * _N**3 / 15)


# ------------------------------------------------------------------ mercator
def lonlat_to_merc(lon, lat):
    lon = np.asarray(lon, dtype=float)
    lat = np.clip(np.asarray(lat, dtype=float), -85.0511, 85.0511)
    x = np.radians(lon) * R_MERC
    y = np.log(np.tan(np.pi / 4 + np.radians(lat) / 2)) * R_MERC
    return x, y


def merc_to_lonlat(x, y):
    x = np.asarray(x, dtype=float)
    y = np.asarray(y, dtype=float)
    lon = np.degrees(x / R_MERC)
    lat = np.degrees(2 * np.arctan(np.exp(y / R_MERC)) - np.pi / 2)
    return lon, lat


def merc_to_worldpx(x, y, z: int):
    """Mercator metres -> global pixel coordinates at zoom z (256 px tiles)."""
    s = 256.0 * (1 << z) / (2 * MERC_MAX)
    return (np.asarray(x) + MERC_MAX) * s, (MERC_MAX - np.asarray(y)) * s


def ground_res(lat: float, z: int) -> float:
    """Ground metres per tile pixel at latitude/zoom."""
    return RES0 * math.cos(math.radians(lat)) / (1 << z)


# ----------------------------------------------------------------------- UTM
def utm_zone(lon: float) -> int:
    return int(math.floor((((lon + 180) % 360)) / 6)) + 1


def latlon_to_utm(lat, lon, zone: int | None = None):
    """Returns (zone, northern, easting, northing). Vectorised over lat/lon."""
    lat_a = np.asarray(lat, dtype=float)
    lon_a = np.asarray(lon, dtype=float)
    if zone is None:
        zone = utm_zone(float(np.mean(lon_a)))
    lon0 = math.radians((zone - 1) * 6 - 180 + 3)
    phi = np.radians(lat_a)
    lam = np.radians(lon_a) - lon0
    e2n = 2 * math.sqrt(_N) / (1 + _N)
    t = np.sinh(np.arctanh(np.sin(phi)) - e2n * np.arctanh(e2n * np.sin(phi)))
    xi = np.arctan2(t, np.cos(lam))
    eta = np.arctanh(np.sin(lam) / np.sqrt(1 + t * t))
    e = eta.copy() if isinstance(eta, np.ndarray) else eta
    n = xi.copy() if isinstance(xi, np.ndarray) else xi
    for j, a in enumerate(_ALPHA, start=1):
        e = e + a * np.cos(2 * j * xi) * np.sinh(2 * j * eta)
        n = n + a * np.sin(2 * j * xi) * np.cosh(2 * j * eta)
    easting = 500000.0 + _K0 * _AA * e
    northing = _K0 * _AA * n
    northern = bool(np.mean(lat_a) >= 0)
    if not northern:
        northing = northing + 10000000.0
    return zone, northern, easting, northing


def utm_to_latlon(zone: int, northern: bool, easting, northing):
    e = np.asarray(easting, dtype=float)
    n = np.asarray(northing, dtype=float)
    if not northern:
        n = n - 10000000.0
    xi = n / (_K0 * _AA)
    eta = (e - 500000.0) / (_K0 * _AA)
    xi_p, eta_p = xi, eta
    for j, b in enumerate(_BETA, start=1):
        xi_p = xi_p - b * np.sin(2 * j * xi) * np.cosh(2 * j * eta)
        eta_p = eta_p - b * np.cos(2 * j * xi) * np.sinh(2 * j * eta)
    chi = np.arcsin(np.sin(xi_p) / np.cosh(eta_p))
    phi = chi
    for j, d in enumerate(_DELTA, start=1):
        phi = phi + d * np.sin(2 * j * chi)
    lon0 = math.radians((zone - 1) * 6 - 180 + 3)
    lam = lon0 + np.arctan2(np.sinh(eta_p), np.cos(xi_p))
    return np.degrees(phi), np.degrees(lam)


def grid_convergence(lat: float, lon: float, zone: int | None = None) -> float:
    """Angle from true north to UTM grid north, degrees, east positive."""
    if zone is None:
        zone = utm_zone(lon)
    lon0 = (zone - 1) * 6 - 180 + 3
    return math.degrees(math.atan(math.tan(math.radians(lon - lon0)) * math.sin(math.radians(lat))))


_BANDS = "CDEFGHJKLMNPQRSTUVWX"
_COL_SETS = ("ABCDEFGH", "JKLMNPQR", "STUVWXYZ")
_ROW_LETTERS = "ABCDEFGHJKLMNPQRSTUV"


def lat_band(lat: float) -> str:
    if lat < -80 or lat > 84:
        return "?"
    return _BANDS[min(int((lat + 80) // 8), 19)]


def utm_string(lat: float, lon: float) -> str:
    zone, _, e, n = latlon_to_utm(lat, lon)
    return f"{zone}{lat_band(lat)} {float(e):.0f}E {float(n):.0f}N"


def usng_string(lat: float, lon: float, digits: int = 4) -> str:
    """USNG / MGRS grid reference (digits per axis: 4 = 10 m, 5 = 1 m)."""
    if lat < -80 or lat > 84:
        return ""
    zone, _, e, n = latlon_to_utm(lat, lon)
    e, n = float(e), float(n)
    col = _COL_SETS[(zone - 1) % 3][int(e // 100000) - 1]
    row_idx = int(n // 100000) % 20
    if zone % 2 == 0:
        row_idx = (row_idx + 5) % 20
    row = _ROW_LETTERS[row_idx]
    div = 10 ** (5 - digits)
    ee = int(e % 100000) // div
    nn = int(n % 100000) // div
    return f"{zone}{lat_band(lat)} {col}{row} {ee:0{digits}d} {nn:0{digits}d}"


# ------------------------------------------------------------------ distance
def haversine(lat1, lon1, lat2, lon2):
    """Great-circle distance in metres (vectorised)."""
    p1, p2 = np.radians(lat1), np.radians(lat2)
    dphi = p2 - p1
    dlam = np.radians(np.asarray(lon2) - np.asarray(lon1))
    a = np.sin(dphi / 2) ** 2 + np.cos(p1) * np.cos(p2) * np.sin(dlam / 2) ** 2
    return 2 * 6371008.8 * np.arcsin(np.sqrt(a))


def cumulative_distance(coords) -> np.ndarray:
    """coords: sequence of [lon, lat, ...]. Returns cumulative metres per vertex."""
    arr = np.asarray([c[:2] for c in coords], dtype=float)
    if len(arr) < 2:
        return np.zeros(len(arr))
    d = haversine(arr[:-1, 1], arr[:-1, 0], arr[1:, 1], arr[1:, 0])
    return np.concatenate([[0.0], np.cumsum(d)])


# ---------------------------------------------------------------- formatting
def fmt_latlon(lat: float, lon: float, places: int = 5) -> str:
    return (f"{abs(lat):.{places}f}°{'N' if lat >= 0 else 'S'} "
            f"{abs(lon):.{places}f}°{'E' if lon >= 0 else 'W'}")


def fmt_dm(value: float, is_lat: bool, seconds: bool = False) -> str:
    """Degrees + minutes (or D M S) label for graticule ticks."""
    hemi = ("N" if value >= 0 else "S") if is_lat else ("E" if value >= 0 else "W")
    v = abs(value) + 1e-9
    d = int(v)
    m_float = (v - d) * 60
    if seconds:
        m = int(m_float)
        s = round((m_float - m) * 60)
        if s == 60:
            m, s = m + 1, 0
        if m == 60:
            d, m = d + 1, 0
        return f"{d}°{m:02d}'{s:02d}\"{hemi}"
    m = round(m_float, 1)
    if m >= 60:
        d, m = d + 1, 0.0
    txt = f"{m:04.1f}" if abs(m - round(m)) > 0.04 else f"{int(round(m)):02d}"
    return f"{d}°{txt}'{hemi}"


def parse_latlon(text: str):
    """Accepts '36.5786, -118.2920' or '36.5786N 118.292W'. Returns (lat, lon) or None."""
    import re

    t = text.strip().upper().replace("°", " ")
    m = re.fullmatch(r"\s*(-?\d+(?:\.\d+)?)\s*([NS])?[\s,;]+(-?\d+(?:\.\d+)?)\s*([EW])?\s*", t)
    if not m:
        return None
    lat, lon = float(m.group(1)), float(m.group(3))
    if m.group(2) == "S":
        lat = -abs(lat)
    if m.group(4) == "W":
        lon = -abs(lon)
    if abs(lat) > 90 or abs(lon) > 180:
        return None
    return lat, lon
