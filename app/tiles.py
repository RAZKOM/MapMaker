"""Raster tile fetching with a polite on-disk cache, plus mosaicking."""
from __future__ import annotations

import asyncio
import io
import math
import os
import time
from urllib.parse import urlparse

from PIL import Image

from . import geo
from .config import AUX_LAYERS, CACHE_DIR, LAYERS
from .runtime import HTTPError, close_http, http  # noqa: F401  (re-exported)

TILE_CACHE = CACHE_DIR / "tiles"
TILE_TTL = 90 * 86400  # re-download tiles older than ~3 months

_sems: dict[str, asyncio.Semaphore] = {}
_missing: dict[tuple, float] = {}


def layer_def(layer_id: str) -> dict:
    if layer_id in LAYERS:
        return LAYERS[layer_id]
    return AUX_LAYERS[layer_id]


def _sem(host: str, n: int) -> asyncio.Semaphore:
    if host not in _sems:
        _sems[host] = asyncio.Semaphore(n)
    return _sems[host]


async def fetch_tile(layer_id: str, z: int, x: int, y: int) -> bytes | None:
    """Tile bytes from cache or network; None if unavailable."""
    layer = layer_def(layer_id)
    n = 1 << z
    if y < 0 or y >= n or not layer.get("url"):
        return None
    x %= n
    path = TILE_CACHE / layer_id / str(z) / str(x) / f"{y}.{layer['ext']}"
    try:
        st = path.stat()
        if st.st_size > 0 and time.time() - st.st_mtime < TILE_TTL:
            return path.read_bytes()
    except OSError:
        pass
    key = (layer_id, z, x, y)
    if key in _missing and time.time() - _missing[key] < 600:
        return None

    subs = layer.get("subdomains")
    url = layer["url"].format(z=z, x=x, y=y, s=subs[(x + y) % len(subs)] if subs else "")
    host = urlparse(url).netloc.split(".", 1)[-1] if subs else urlparse(url).netloc
    async with _sem(host, layer.get("concurrency", 4)):
        for attempt in range(3):
            try:
                r = await http().get(url)
                if r.status_code == 200 and r.content:
                    path.parent.mkdir(parents=True, exist_ok=True)
                    tmp = path.with_suffix(f".{os.getpid()}.tmp")
                    tmp.write_bytes(r.content)
                    os.replace(tmp, path)
                    return r.content
                if r.status_code in (204, 400, 403, 404):
                    break
            except (HTTPError, OSError):
                pass
            await asyncio.sleep(0.6 * (attempt + 1))
    _missing[key] = time.time()
    # A stale cached copy beats a hole in the map.
    try:
        return path.read_bytes() if path.stat().st_size > 0 else None
    except OSError:
        return None


def _decode(data: bytes | None, mode: str) -> Image.Image | None:
    if not data:
        return None
    try:
        im = Image.open(io.BytesIO(data))
        im = im.convert(mode)
        if im.size != (256, 256):
            im = im.resize((256, 256), Image.BILINEAR)
        return im
    except Exception:
        return None


LAST_DUPLICATE_FRACTION = 0.0


async def mosaic(layer_id: str, z: int, tx0: int, ty0: int, tx1: int, ty1: int,
                 mode: str = "RGB") -> tuple[Image.Image, int, int]:
    """Stitch tiles [tx0..tx1] x [ty0..ty1]. Returns (image, missing, total)."""
    global LAST_DUPLICATE_FRACTION
    coords = [(x, y) for y in range(ty0, ty1 + 1) for x in range(tx0, tx1 + 1)]
    datas = await asyncio.gather(*(fetch_tile(layer_id, z, x, y) for x, y in coords))
    # Some servers answer "no data at this zoom" with one identical placeholder tile.
    counts: dict[int, int] = {}
    for d in datas:
        if d:
            counts[hash(d)] = counts.get(hash(d), 0) + 1
    LAST_DUPLICATE_FRACTION = (max(counts.values()) / len(coords)) if counts and len(coords) >= 6 else 0.0
    w, h = (tx1 - tx0 + 1) * 256, (ty1 - ty0 + 1) * 256
    bg = (0, 0, 0, 0) if mode == "RGBA" else (236, 236, 232)
    canvas = Image.new(mode, (w, h), bg)
    missing = 0
    for (x, y), data in zip(coords, datas):
        im = _decode(data, mode)
        if im is None:
            missing += 1
            continue
        canvas.paste(im, ((x - tx0) * 256, (y - ty0) * 256))
    return canvas, missing, len(coords)


def pick_zoom(scale: float, lat: float, maxzoom: int, detail: int = 0, base_ppi: float = 150.0) -> int:
    """Tile zoom whose printed resolution is at least `base_ppi` (labels stay legible)."""
    target = scale * 0.0254 / base_ppi  # ground metres per pixel wanted
    z = math.ceil(math.log2(geo.RES0 * math.cos(math.radians(lat)) / target)) + detail
    return max(1, min(maxzoom, z))


async def render_raster(layer_id: str, bbox: tuple[float, float, float, float],
                        out_w: int, out_h: int, z: int, mode: str = "RGB"):
    """Render a mercator bbox (minx, miny, maxx, maxy) to an exact-size image."""
    px0, py0 = geo.merc_to_worldpx(bbox[0], bbox[3], z)
    px1, py1 = geo.merc_to_worldpx(bbox[2], bbox[1], z)
    px0, py0, px1, py1 = float(px0), float(py0), float(px1), float(py1)
    tx0, ty0 = int(math.floor(px0 / 256)), int(math.floor(py0 / 256))
    tx1, ty1 = int(math.floor((px1 - 1e-6) / 256)), int(math.floor((py1 - 1e-6) / 256))
    img, missing, total = await mosaic(layer_id, z, tx0, ty0, tx1, ty1, mode)
    box = (px0 - tx0 * 256, py0 - ty0 * 256, px1 - tx0 * 256, py1 - ty0 * 256)
    shrinking = (box[2] - box[0]) > out_w
    out = img.resize((out_w, out_h), Image.LANCZOS if shrinking else Image.BICUBIC, box=box)
    return out, missing, total


def tile_span(bbox, z: int) -> tuple[int, float]:
    """(number of tiles, pixel count) needed to cover a mercator bbox at zoom z."""
    px0, py0 = geo.merc_to_worldpx(bbox[0], bbox[3], z)
    px1, py1 = geo.merc_to_worldpx(bbox[2], bbox[1], z)
    nx = math.floor((float(px1) - 1e-6) / 256) - math.floor(float(px0) / 256) + 1
    ny = math.floor((float(py1) - 1e-6) / 256) - math.floor(float(py0) / 256) + 1
    return nx * ny, (float(px1) - float(px0)) * (float(py1) - float(py0))


async def native_raster(layer_id: str, bbox, z: int, mode: str = "RGB"):
    """Tiles covering a mercator bbox at their native resolution - no resampling, so nothing is blurred.

    Returns (image, mercator bbox of that image, missing, total, duplicate fraction). The image is
    cropped to whole pixels, so its bbox is very slightly larger than the one asked for.
    """
    px0, py0 = (float(v) for v in geo.merc_to_worldpx(bbox[0], bbox[3], z))
    px1, py1 = (float(v) for v in geo.merc_to_worldpx(bbox[2], bbox[1], z))
    tx0, ty0 = int(math.floor(px0 / 256)), int(math.floor(py0 / 256))
    tx1, ty1 = int(math.floor((px1 - 1e-6) / 256)), int(math.floor((py1 - 1e-6) / 256))
    img, missing, total = await mosaic(layer_id, z, tx0, ty0, tx1, ty1, mode)
    dup = LAST_DUPLICATE_FRACTION
    ix0, iy0, ix1, iy1 = math.floor(px0), math.floor(py0), math.ceil(px1), math.ceil(py1)
    img = img.crop((ix0 - tx0 * 256, iy0 - ty0 * 256, ix1 - tx0 * 256, iy1 - ty0 * 256))
    s = 256.0 * (1 << z) / (2 * geo.MERC_MAX)
    crop_bbox = (ix0 / s - geo.MERC_MAX, geo.MERC_MAX - iy1 / s, ix1 / s - geo.MERC_MAX, geo.MERC_MAX - iy0 / s)
    return img, crop_bbox, missing, total, dup
