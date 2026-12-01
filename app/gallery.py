"""Style samples: the same place drawn in every base map, on one labelled picture.

Each sample goes through the real renderer (contours, trails, grid and all), so what the
picture shows is what the PDF will look like. Used by the Telegram bot's /styles command and
by `python -m app.cli --styles`.
"""
from __future__ import annotations

import asyncio
import hashlib
import io
import time

from PIL import Image, ImageDraw, ImageFont

from . import dem, render, service
from .config import CACHE_DIR, FONT_DIR
from .models import MapRequest

GALLERY_CACHE = CACHE_DIR / "gallery"
SAMPLE_IN = (3.2, 2.4)   # size of each sample's map area, inches, at SCALE
SCALE = 24000
TILE = (488, 366)        # pixels each sample is shown at
VERSION = 2              # bump to throw away cached sheets after a layout change

# What to type, and a few words on what it is for. Order is the order on the sheet.
STYLES = [
    ("base=opentopo", "Worldwide topo (the default)", {"base": "opentopo"}),
    ("base=usgs_topo", "USGS topo, US only", {"base": "usgs_topo"}),
    ("base=usgs_imagery", "US aerial photo + contours", {"base": "usgs_imagery"}),
    ("base=esri_imagery", "World satellite + contours", {"base": "esri_imagery"}),
    ("base=blank", "Clean vector map, saves ink", {"base": "blank"}),
    ("base=cyclosm", "Detailed paths and tracks", {"base": "cyclosm"}),
    ("base=osm", "OpenStreetMap street style", {"base": "osm"}),
    ("base=s2cloudless", "Satellite, coarse (10 m)", {"base": "s2cloudless"}),
    ("slopes", "Steep ground tinted (27°+)", {"base": "opentopo", "slope_shading": True}),
    ("lidar", "Finest contours, US only", {"base": "usgs_imagery", "elevation": "lidar"}),
]


def _font(bold: bool, size: int):
    try:
        return ImageFont.truetype(str(FONT_DIR / ("LiberationSans-Bold.ttf" if bold else "LiberationSans-Regular.ttf")), size)
    except OSError:
        return ImageFont.load_default()


async def _sample(lat: float, lon: float, units: str, fields: dict) -> Image.Image | None:
    base = fields["base"]
    req = MapRequest(lat=lat, lon=lon, scale=SCALE, units=units, title="sample", north_arrow=False,
                     **{**service.overlay_defaults(base), **fields})
    try:
        png = await render.render_frame(req, *SAMPLE_IN, dpi=TILE[0] / SAMPLE_IN[0])
        return Image.open(io.BytesIO(png)).convert("RGB").resize(TILE, Image.LANCZOS)
    except Exception:
        return None


async def style_sheet(lat: float, lon: float, place: str, units: str = "imperial") -> bytes:
    """JPEG contact sheet of every style for one location. Cached for a month per location."""
    key = hashlib.sha1(f"{VERSION}|{lat:.3f}|{lon:.3f}|{units}|{place}".encode()).hexdigest()[:20]
    cache = GALLERY_CACHE / f"{key}.jpg"
    if cache.exists() and time.time() - cache.stat().st_mtime < 30 * 86400:
        return cache.read_bytes()

    wanted = [s for s in STYLES if s[0] != "lidar" or dem.lidar_covers(lat, lon)]
    limit = asyncio.Semaphore(3)  # a few at a time: polite to the tile servers

    async def one(fields):
        async with limit:
            return await _sample(lat, lon, units, fields)

    images = await asyncio.gather(*(one(f) for _, _, f in wanted))

    gap, label_h, head_h, cols = 12, 46, 74, 2
    rows = (len(wanted) + cols - 1) // cols
    width = cols * TILE[0] + (cols + 1) * gap
    height = head_h + rows * (TILE[1] + label_h + gap) + gap
    sheet = Image.new("RGB", (width, height), (245, 242, 234))
    draw = ImageDraw.Draw(sheet)
    draw.rectangle([0, 0, width, head_h], fill=(31, 61, 43))
    draw.text((gap + 4, 10), f"Map styles: {place}"[:46], font=_font(True, 30), fill=(243, 239, 226))
    draw.text((gap + 4, 46), "Add the word under a picture to /map, e.g.  /map Half Dome base=usgs_topo",
              font=_font(False, 19), fill=(207, 220, 210))
    for i, ((keyword, note, _), img) in enumerate(zip(wanted, images)):
        x = gap + (i % cols) * (TILE[0] + gap)
        y = head_h + gap + (i // cols) * (TILE[1] + label_h + gap)
        if img is None:
            draw.rectangle([x, y, x + TILE[0], y + TILE[1]], fill=(225, 220, 208))
            draw.text((x + 16, y + TILE[1] // 2 - 10), "not available here", font=_font(False, 22), fill=(110, 110, 100))
        else:
            sheet.paste(img, (x, y))
        draw.rectangle([x, y, x + TILE[0] - 1, y + TILE[1] - 1], outline=(60, 60, 55))
        draw.text((x + 2, y + TILE[1] + 4), keyword, font=_font(True, 24), fill=(154, 52, 18))
        kw_w = draw.textlength(keyword, font=_font(True, 24))
        draw.text((x + kw_w + 14, y + TILE[1] + 8), note, font=_font(False, 19), fill=(60, 66, 60))

    buf = io.BytesIO()
    sheet.save(buf, "JPEG", quality=88, optimize=True)
    data = buf.getvalue()
    if any(img is not None for img in images):  # do not cache a sheet made during an outage
        GALLERY_CACHE.mkdir(parents=True, exist_ok=True)
        cache.write_bytes(data)
    return data
