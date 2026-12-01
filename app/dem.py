"""Elevation: DEM mosaics from Terrarium tiles, contours, hillshade, point sampling."""
from __future__ import annotations

import asyncio
import io
import math
from collections import OrderedDict

import numpy as np
from contourpy import LineType, contour_generator
from PIL import Image, ImageDraw

from . import geo
from .tiles import fetch_tile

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
    px = 2 * geo.MERC_MAX / (256 * (1 << z))
    minx = tx0 * 256 * px - geo.MERC_MAX
    maxy = geo.MERC_MAX - ty0 * 256 * px
    return arr, (minx, maxy - h * px, minx + w * px, maxy), px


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
