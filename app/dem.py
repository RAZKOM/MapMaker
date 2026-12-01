"""Elevation: DEM mosaics from Terrarium tiles, contours, hillshade, point sampling."""
from __future__ import annotations

import asyncio
import hashlib
import io
import math
from collections import OrderedDict

import numpy as np
from contourpy import LineType, contour_generator
from PIL import Image, ImageDraw

from . import geo
from .config import CACHE_DIR
from .tiles import fetch_tile, http

DEM_MAXZOOM = 14
FT = 0.3048

_tile_lru: OrderedDict[tuple, np.ndarray] = OrderedDict()
_LRU_MAX = 160


def _decode_terrarium(data: bytes | None) -> np.ndarray | None:
    if not data:
        return None
    try:
        a = np.asarray(Image.open(io.BytesIO(data)).convert("RGB"), dtype=np.float32)
    except Exception:
        return None
    if a.shape[:2] != (256, 256):
        return None
    return a[:, :, 0] * 256.0 + a[:, :, 1] + a[:, :, 2] / 256.0 - 32768.0


async def dem_tile(z: int, x: int, y: int) -> np.ndarray | None:
    n = 1 << z
    if y < 0 or y >= n:
        return None
    key = (z, x % n, y)
    if key in _tile_lru:
        _tile_lru.move_to_end(key)
        return _tile_lru[key]
    arr = _decode_terrarium(await fetch_tile("dem", z, x, y))
    if arr is not None:
        _tile_lru[key] = arr
        while len(_tile_lru) > _LRU_MAX:
            _tile_lru.popitem(last=False)
    return arr


def dem_zoom_for(scale: float, lat: float, bbox, max_tiles: int = 360) -> int:
    """DEM zoom giving roughly 120 samples per printed inch, within a tile budget."""
    target = scale * 0.0254 / 120.0
    z = round(math.log2(geo.RES0 * math.cos(math.radians(lat)) / target))
    z = max(5, min(DEM_MAXZOOM, z))
    while z > 5:
        tile_m = 2 * geo.MERC_MAX / (1 << z)
        nx = (bbox[2] - bbox[0]) / tile_m + 2
        ny = (bbox[3] - bbox[1]) / tile_m + 2
        if nx * ny <= max_tiles:
            break
        z -= 1
    return z


# Land below sea level that is worth contouring (south, west, north, east): Death Valley and the
# Salton Sea, the Dead Sea rift, the Caspian shore, Danakil, Turpan, Qattara, the Dutch polders,
# Lake Eyre, New Orleans. Everywhere else anything under sea level is sea bed, where the tiles
# hold coarse bathymetry and, at dataset seams, spikes thousands of metres deep.
_BELOW_SEA = [(31.5, -118.5, 37.5, -114.5), (29.0, 34.5, 34.0, 36.5), (35.0, 43.0, 49.0, 57.0),
              (10.0, 39.0, 16.0, 43.5), (41.5, 87.5, 44.0, 91.5), (27.5, 25.5, 31.0, 30.0),
              (50.5, 2.5, 54.0, 7.5), (-30.5, 135.0, -26.5, 139.5), (29.0, -91.5, 30.6, -89.0)]


def sea_floor(lat: float, lon: float) -> float:
    """Lowest elevation kept at a place: 0 (flatten the sea bed) unless real land lies below sea level."""
    return -500.0 if any(s <= lat <= n and w <= lon <= e for s, w, n, e in _BELOW_SEA) else 0.0


async def dem_grid(bbox, z: int):
    """Elevation grid covering a mercator bbox.

    Returns (array[rows, cols] north-up in metres, (minx, miny, maxx, maxy) of the
    grid's outer edge, pixel size in mercator metres). None if no data.
    """
    px0, py0 = geo.merc_to_worldpx(bbox[0], bbox[3], z)
    px1, py1 = geo.merc_to_worldpx(bbox[2], bbox[1], z)
    tx0, ty0 = int(math.floor(float(px0) / 256)), int(math.floor(float(py0) / 256))
    tx1, ty1 = int(math.floor(float(px1) / 256)), int(math.floor(float(py1) / 256))
    coords = [(x, y) for y in range(ty0, ty1 + 1) for x in range(tx0, tx1 + 1)]
    tiles = await asyncio.gather(*(dem_tile(z, x, y) for x, y in coords))
    if all(t is None for t in tiles):
        return None
    w, h = (tx1 - tx0 + 1) * 256, (ty1 - ty0 + 1) * 256
    arr = np.full((h, w), np.nan, dtype=np.float32)
    for (x, y), t in zip(coords, tiles):
        if t is not None:
            arr[(y - ty0) * 256:(y - ty0 + 1) * 256, (x - tx0) * 256:(x - tx0 + 1) * 256] = t
    if np.isnan(arr).any():
        arr = np.where(np.isnan(arr), np.nanmedian(arr), arr).astype(np.float32)
    lon, lat = geo.merc_to_lonlat((bbox[0] + bbox[2]) / 2, (bbox[1] + bbox[3]) / 2)
    arr = np.maximum(arr, np.float32(sea_floor(float(lat), float(lon))))
    px = 2 * geo.MERC_MAX / (256 * (1 << z))
    minx = tx0 * 256 * px - geo.MERC_MAX
    maxy = geo.MERC_MAX - ty0 * 256 * px
    return arr, (minx, maxy - h * px, minx + w * px, maxy), px


USGS_3DEP = "https://elevation.nationalmap.gov/arcgis/rest/services/3DEPElevation/ImageServer/exportImage"
LIDAR_CACHE = CACHE_DIR / "lidar"
# Rough boxes (south, west, north, east) for where 3DEP has data: lower 48, Alaska, Hawaii, Puerto Rico / USVI.
_3DEP_AREAS = [(24.0, -125.5, 49.8, -66.0), (51.0, -180.0, 72.0, -129.0), (18.5, -161.0, 22.6, -154.5),
               (17.5, -68.0, 18.7, -64.3)]
LIDAR_MAX_SIDE = 2600  # pixels per side per request (the service allows 8000; this keeps downloads near 25 MB)


def lidar_covers(lat: float, lon: float) -> bool:
    """Roughly whether USGS 3DEP has data at a point."""
    return any(s <= lat <= n and w <= lon <= e for s, w, n, e in _3DEP_AREAS)


async def lidar_grid(bbox, scale: float, lat: float):
    """High-resolution elevation from USGS 3DEP: 1 m lidar where it has been flown, 10 m elsewhere.

    US only and public domain. One request covers the sheet at about 200 samples per printed
    inch. Returns the same (array, bbox, pixel size) shape as dem_grid, or None when the area
    is outside coverage. Raises RuntimeError when the service fails.
    """
    if not lidar_covers(lat, float(geo.merc_to_lonlat((bbox[0] + bbox[2]) / 2, 0)[0])):
        return None
    px = max(1.0, scale * 0.0254 / 200.0) / math.cos(math.radians(lat))  # mercator metres per pixel
    while (bbox[2] - bbox[0]) / px > LIDAR_MAX_SIDE or (bbox[3] - bbox[1]) / px > LIDAR_MAX_SIDE:
        px *= 1.2
    snap = px * 32  # snap outward so nearby sheets share a cached download
    x0, y0 = math.floor(bbox[0] / snap) * snap, math.floor(bbox[1] / snap) * snap
    x1, y1 = math.ceil(bbox[2] / snap) * snap, math.ceil(bbox[3] / snap) * snap
    w, h = round((x1 - x0) / px), round((y1 - y0) / px)
    key = hashlib.sha1(f"{x0:.1f},{y0:.1f},{x1:.1f},{y1:.1f},{w},{h}".encode()).hexdigest()[:24]
    cache = LIDAR_CACHE / f"{key}.tif"
    data = cache.read_bytes() if cache.exists() else None
    if data is None:
        params = {"bbox": f"{x0:.3f},{y0:.3f},{x1:.3f},{y1:.3f}", "bboxSR": 3857, "imageSR": 3857,
                  "size": f"{w},{h}", "format": "tiff", "pixelType": "F32",
                  "interpolation": "RSP_BilinearInterpolation", "f": "image"}
        problem = "no answer"
        for attempt in range(3):  # the service sometimes refuses the first request for an area
            try:
                r = await http().get(USGS_3DEP, params=params, timeout=150.0)
                if r.status_code == 200 and "tiff" in r.headers.get("content-type", ""):
                    data = r.content
                    break
                problem = f"HTTP {r.status_code} {r.headers.get('content-type', '')}".strip()
            except Exception as e:
                problem = f"{type(e).__name__}"
            await asyncio.sleep(2.5 * (attempt + 1))
        if data is None:
            raise RuntimeError(f"USGS elevation service did not deliver ({problem})")
    try:
        arr = np.array(Image.open(io.BytesIO(data)), dtype=np.float32)
    except Exception as e:
        raise RuntimeError("USGS elevation service sent an unreadable image") from e
    if arr.shape != (h, w):
        raise RuntimeError("USGS elevation service sent an image of the wrong size")
    bad = ~np.isfinite(arr) | (arr < -500) | (arr > 9000)
    if bad.mean() > 0.2:  # mostly no-data: outside the United States
        return None
    if bad.any():
        arr[bad] = float(np.median(arr[~bad]))
    if not cache.exists():
        LIDAR_CACHE.mkdir(parents=True, exist_ok=True)
        cache.write_bytes(data)
    return arr, (x0, y0, x1, y1), px


# Avalanche-terrain style classes: (from degrees, to degrees, RGB, label)
SLOPE_CLASSES = [(27, 30, (255, 225, 40), "27-29°"), (30, 35, (255, 150, 0), "30-34°"),
                 (35, 45, (225, 45, 40), "35-44°"), (45, 91, (130, 40, 170), "45°+")]


def slope_overlay(arr: np.ndarray, px_ground: float, grid_bbox, bbox, alpha: int = 105) -> Image.Image | None:
    """RGBA image tinting steep ground, cropped to bbox. None when nothing is steep enough."""
    d_row, d_col = np.gradient(arr, px_ground)
    slope = np.degrees(np.arctan(np.hypot(d_row, d_col)))
    h, w = arr.shape
    gx0, gy0, gx1, gy1 = grid_bbox
    sx, sy = w / (gx1 - gx0), h / (gy1 - gy0)
    c0, c1 = max(0, int((bbox[0] - gx0) * sx)), min(w, int(math.ceil((bbox[2] - gx0) * sx)))
    r0, r1 = max(0, int((gy1 - bbox[3]) * sy)), min(h, int(math.ceil((gy1 - bbox[1]) * sy)))
    slope = slope[r0:r1, c0:c1]
    if slope.size == 0 or float(slope.max()) < SLOPE_CLASSES[0][0]:
        return None
    rgba = np.zeros(slope.shape + (4,), dtype=np.uint8)
    for lo, hi, rgb, _ in SLOPE_CLASSES:
        m = (slope >= lo) & (slope < hi)
        rgba[m, :3] = rgb
        rgba[m, 3] = alpha
    img = Image.fromarray(rgba, mode="RGBA")
    # the crop's true extent, so the caller can place it exactly
    img.info["bbox"] = (gx0 + c0 / sx, gy1 - r1 / sy, gx0 + c1 / sx, gy1 - r0 / sy)
    return img


def smooth(arr: np.ndarray, passes: int = 1) -> np.ndarray:
    """Cheap separable binomial blur; tames stair-stepping in contours."""
    k = np.array([1, 4, 6, 4, 1], dtype=np.float32) / 16.0
    out = arr
    for _ in range(passes):
        p = np.pad(out, 2, mode="edge")
        out = sum(k[i] * p[2:-2, i:i + out.shape[1]] for i in range(5))
        p = np.pad(out, ((2, 2), (0, 0)), mode="edge")
        out = sum(k[i] * p[i:i + out.shape[0], :] for i in range(5))
    return out.astype(np.float32)


def auto_interval(scale: float, units: str, relief_m: float | None = None) -> float:
    """Contour interval in the user's units (ft or m) appropriate for the scale."""
    if units == "imperial":
        table = [(13000, 20), (32000, 40), (65000, 80), (130000, 100), (260000, 200)]
        default = 500
    else:
        table = [(13000, 5), (32000, 10), (65000, 20), (130000, 40), (260000, 50)]
        default = 100
    interval = default
    for limit, iv in table:
        if scale <= limit:
            interval = iv
            break
    if relief_m is not None:
        unit = FT if units == "imperial" else 1.0
        while relief_m / (interval * unit) > 320:  # keep the line count sane
            interval *= 2
    return float(interval)


def contours(arr: np.ndarray, grid_bbox, px: float, interval_m: float, index_every: int = 5,
             clip_bbox=None):
    """Contour lines in mercator coordinates.

    Returns list of (level_m, is_index, [Nx2 arrays]).
    """
    h, w = arr.shape
    xs = grid_bbox[0] + (np.arange(w) + 0.5) * px
    ys = grid_bbox[1] + (np.arange(h) + 0.5) * px  # ascending (south -> north)
    z = arr[::-1]
    if clip_bbox is not None:
        pad = 3 * px
        ix = np.where((xs >= clip_bbox[0] - pad) & (xs <= clip_bbox[2] + pad))[0]
        iy = np.where((ys >= clip_bbox[1] - pad) & (ys <= clip_bbox[3] + pad))[0]
        if len(ix) > 2 and len(iy) > 2:
            xs, ys = xs[ix[0]:ix[-1] + 1], ys[iy[0]:iy[-1] + 1]
            z = z[iy[0]:iy[-1] + 1, ix[0]:ix[-1] + 1]
    lo, hi = float(np.nanmin(z)), float(np.nanmax(z))
    k0, k1 = math.ceil(lo / interval_m), math.floor(hi / interval_m)
    gen = contour_generator(x=xs, y=ys, z=z, line_type=LineType.Separate)
    out = []
    for k in range(k0, k1 + 1):
        level = k * interval_m
        if k == 0 and lo >= 0:
            continue  # nothing lies below: the zero line would only trace the shore of a flattened sea
        lines = [ln for ln in gen.lines(level) if len(ln) >= 2]
        if lines:
            out.append((level, k % index_every == 0, lines))
    return out


def hillshade(arr: np.ndarray, px_ground: float, azimuth: float = 315.0, altitude: float = 45.0,
              z_factor: float = 1.0) -> np.ndarray:
    """Classic Lambertian hillshade, 0..1 (flat terrain = sin(altitude))."""
    d_row, d_col = np.gradient(arr * z_factor, px_ground)
    dz_east, dz_north = d_col, -d_row  # rows grow southward
    az, alt = math.radians(azimuth), math.radians(altitude)
    light = (math.sin(az) * math.cos(alt), math.cos(az) * math.cos(alt), math.sin(alt))
    norm = np.sqrt(dz_east**2 + dz_north**2 + 1.0)
    hs = (-dz_east * light[0] - dz_north * light[1] + light[2]) / norm
    return np.clip(hs, 0, 1).astype(np.float32)


def apply_hillshade(base: Image.Image, hs: np.ndarray, grid_bbox, bbox, strength: float = 0.55) -> Image.Image:
    """Multiply-blend a hillshade grid (covering grid_bbox) onto a raster covering bbox."""
    h, w = hs.shape
    gx0, gy0, gx1, gy1 = grid_bbox
    sx, sy = w / (gx1 - gx0), h / (gy1 - gy0)
    box = ((bbox[0] - gx0) * sx, (gy1 - bbox[3]) * sy, (bbox[2] - gx0) * sx, (gy1 - bbox[1]) * sy)
    flat = math.sin(math.radians(45.0))
    hs_img = Image.fromarray(hs, mode="F").resize(base.size, Image.BICUBIC, box=box)
    factor = np.clip(np.asarray(hs_img, dtype=np.float32) / flat, 0.25, 1.35)
    factor = 1.0 + strength * (factor - 1.0)
    rgb = np.asarray(base.convert("RGB"), dtype=np.float32) * factor[:, :, None]
    return Image.fromarray(np.clip(rgb, 0, 255).astype(np.uint8), mode="RGB")


# ----------------------------------------------------------- point sampling
async def sample_elevations(lonlats, z: int = 13) -> list[float | None]:
    """Bilinear elevation (metres) for [lon, lat] points."""
    if not len(lonlats):
        return []
    pts = np.asarray([p[:2] for p in lonlats], dtype=float)
    mx, my = geo.lonlat_to_merc(pts[:, 0], pts[:, 1])
    wx, wy = geo.merc_to_worldpx(mx, my, z)
    # Sample at pixel centres.
    fx, fy = wx - 0.5, wy - 0.5
    x0, y0 = np.floor(fx).astype(int), np.floor(fy).astype(int)
    needed = set()
    for dx in (0, 1):
        for dy in (0, 1):
            needed.update(zip(((x0 + dx) // 256).tolist(), ((y0 + dy) // 256).tolist()))
    needed = list(needed)
    if len(needed) > 600:  # absurdly long line at this zoom; drop detail
        return await sample_elevations(lonlats, z - 2)
    got = await asyncio.gather(*(dem_tile(z, tx, ty) for tx, ty in needed))
    tiles = dict(zip(needed, got))

    def px(ix, iy):
        t = tiles.get((ix // 256, iy // 256))
        return None if t is None else float(t[iy % 256, ix % 256])

    out: list[float | None] = []
    for i in range(len(pts)):
        ax, ay = fx[i] - x0[i], fy[i] - y0[i]
        v = [px(int(x0[i]), int(y0[i])), px(int(x0[i]) + 1, int(y0[i])),
             px(int(x0[i]), int(y0[i]) + 1), px(int(x0[i]) + 1, int(y0[i]) + 1)]
        if any(c is None for c in v):
            good = [c for c in v if c is not None]
            out.append(sum(good) / len(good) if good else None)
            continue
        top = v[0] * (1 - ax) + v[1] * ax
        bot = v[2] * (1 - ax) + v[3] * ax
        out.append(round(top * (1 - ay) + bot * ay, 1))
    return out


# ------------------------------------------------------ live preview tiles
async def contour_tile_png(z: int, x: int, y: int, interval_m: float, dark: bool = False) -> bytes:
    """Transparent 512 px PNG of contours for one slippy tile (browser preview only)."""
    size = 512
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    if z < 10:
        return _png(img)
    dz = min(z, DEM_MAXZOOM)
    # Thin out the interval when zoomed out so the preview stays readable.
    iv = interval_m * (2 ** max(0, 13 - z))
    tile_m = 2 * geo.MERC_MAX / (1 << z)
    minx = x * tile_m - geo.MERC_MAX
    maxy = geo.MERC_MAX - y * tile_m
    bbox = (minx, maxy - tile_m, minx + tile_m, maxy)
    pad_m = 2 * geo.MERC_MAX / (256 * (1 << dz)) * 3
    grid = await dem_grid((bbox[0] - pad_m, bbox[1] - pad_m, bbox[2] + pad_m, bbox[3] + pad_m), dz)
    if grid is None:
        return _png(img)
    arr, gb, px = grid

    def draw_tile(iv=iv):
        relief = float(arr.max() - arr.min())
        while relief / iv > 60:
            iv *= 2
        lines = contours(smooth(arr), gb, px, iv, clip_bbox=bbox)
        draw = ImageDraw.Draw(img)
        s = size / tile_m
        col = (255, 214, 102) if dark else (140, 78, 30)
        for _level, is_index, segs in lines:
            for ln in segs:
                pts = [((px_ - bbox[0]) * s, (bbox[3] - py_) * s) for px_, py_ in ln]
                draw.line(pts, fill=col + ((235,) if is_index else (150,)), width=3 if is_index else 1)
        return _png(img)

    return await asyncio.to_thread(draw_tile)


def _png(img: Image.Image) -> bytes:
    buf = io.BytesIO()
    img.save(buf, "PNG", optimize=False)
    return buf.getvalue()
