"""Composes the printable PDF: base raster + vector overlays + map collar."""
from __future__ import annotations

import asyncio
import datetime as dt
import io
import math
from dataclasses import dataclass, field

import numpy as np
from PIL import Image
from reportlab.lib.utils import ImageReader, simpleSplit
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen import canvas as rl_canvas
from reportlab.pdfgen.canvas import FILL_EVEN_ODD

from . import dem, geo, magnetic, osm, routing, tiles, water, weather
from .config import AUX_LAYERS, FONT_DIR, LAYERS, MAX_RASTER_PIXELS, PAPERS
from .models import MapRequest
from .runtime import run_cpu

PT = 72.0
FT = 0.3048
MILE = 1609.344
ROUTE_COLORS = ["#e6194b", "#0057e7", "#f58231", "#911eb4", "#008080", "#7a5c00"]


# --------------------------------------------------------------------- fonts
def _register_fonts() -> tuple[str, str, str]:
    """Liberation Sans ships with the app, so every platform (and the browser) lays text out identically."""
    try:
        pdfmetrics.registerFont(TTFont("MM", str(FONT_DIR / "LiberationSans-Regular.ttf")))
        pdfmetrics.registerFont(TTFont("MM-B", str(FONT_DIR / "LiberationSans-Bold.ttf")))
        pdfmetrics.registerFont(TTFont("MM-I", str(FONT_DIR / "LiberationSans-Italic.ttf")))
        return "MM", "MM-B", "MM-I"
    except Exception:  # fonts missing: fall back to the PDF built-ins (Latin-1 only)
        return "Helvetica", "Helvetica-Bold", "Helvetica-Oblique"


F_REG, F_BOLD, F_ITAL = _register_fonts()


def hex_rgb(h: str) -> tuple[float, float, float]:
    h = (h or "#e6194b").lstrip("#")
    if len(h) == 3:
        h = "".join(ch * 2 for ch in h)
    try:
        return tuple(int(h[i:i + 2], 16) / 255.0 for i in (0, 2, 4))  # type: ignore[return-value]
    except ValueError:
        return (0.9, 0.1, 0.3)


# ------------------------------------------------------------------ geometry
@dataclass
class Geom:
    pw: float
    ph: float
    margin: float
    gutter: float
    collar_h: float
    fx: float
    fy: float
    fw: float
    fh: float

    @property
    def w_in(self) -> float:
        return self.fw / PT

    @property
    def h_in(self) -> float:
        return self.fh / PT


@dataclass
class Page:
    label: str
    index: int
    row: int
    col: int
    bbox: tuple[float, float, float, float]  # mercator minx, miny, maxx, maxy
    lat: float
    lon: float

    def bbox_ll(self) -> tuple[float, float, float, float]:
        """south, west, north, east"""
        w, s = geo.merc_to_lonlat(self.bbox[0], self.bbox[1])
        e, n = geo.merc_to_lonlat(self.bbox[2], self.bbox[3])
        return float(s), float(w), float(n), float(e)


@dataclass
class Shared:
    """State computed once per job and reused across pages."""
    decl: dict
    title: str
    date: dt.date
    route_stats: list[dict] = field(default_factory=list)
    wp_elev: list[float | None] = field(default_factory=list)
    center_ele: float | None = None
    warnings: list[str] = field(default_factory=list)
    forecast: dict | None = None

    def warn(self, msg: str) -> None:
        if msg not in self.warnings:
            self.warnings.append(msg)


def geometry(req: MapRequest) -> Geom:
    w_in, h_in, _ = PAPERS[req.paper]
    if req.orientation == "landscape":
        w_in, h_in = h_in, w_in
    pw, ph = w_in * PT, h_in * PT
    big = min(w_in, h_in) >= 15
    margin = (0.45 if big else 0.35) * PT
    gutter = 0.17 * PT
    collar_h = (1.5 if big else 1.34) * PT
    fx = margin + gutter
    fy = margin + collar_h + gutter
    return Geom(pw, ph, margin, gutter, collar_h, fx, fy, pw - 2 * fx, ph - fy - margin - gutter)


def layout_pages(req: MapRequest, g: Geom | None = None) -> list[Page]:
    g = g or geometry(req)
    k = 1.0 / math.cos(math.radians(req.lat))  # mercator metres per ground metre
    mw = g.w_in * 0.0254 * req.scale * k
    mh = g.h_in * 0.0254 * req.scale * k
    overlap = 0.5 * 0.0254 * req.scale * k if (req.cols > 1 or req.rows > 1) else 0.0
    cx, cy = geo.lonlat_to_merc(req.lon, req.lat)
    cx, cy = float(cx), float(cy)
    pages = []
    for r in range(req.rows):
        for c in range(req.cols):
            px = cx + (c - (req.cols - 1) / 2) * (mw - overlap)
            py = cy + ((req.rows - 1) / 2 - r) * (mh - overlap)
            lon, lat = geo.merc_to_lonlat(px, py)
            label = f"{chr(65 + r)}{c + 1}" if req.cols * req.rows > 1 else ""
            pages.append(Page(label, len(pages), r, c, (px - mw / 2, py - mh / 2, px + mw / 2, py + mh / 2),
                              float(lat), float(lon)))
    return pages


def layout_summary(req: MapRequest) -> dict:
    g = geometry(req)
    pages = layout_pages(req, g)
    ground_w = g.w_in * 0.0254 * req.scale
    ground_h = g.h_in * 0.0254 * req.scale
    return {
        "pages": [{"label": p.label, "bbox": list(p.bbox_ll()), "center": [p.lat, p.lon]} for p in pages],
        "frame_in": [round(g.w_in, 2), round(g.h_in, 2)],
        "ground_m": [round(ground_w), round(ground_h)],
        "page_count": len(pages),
    }


class Xf:
    """Mercator / lon-lat -> page points for one map frame."""

    def __init__(self, g: Geom, bbox):
        self.g, self.b = g, bbox
        self.sx = g.fw / (bbox[2] - bbox[0])
        self.sy = g.fh / (bbox[3] - bbox[1])

    def merc(self, mx, my):
        return self.g.fx + (np.asarray(mx) - self.b[0]) * self.sx, self.g.fy + (np.asarray(my) - self.b[1]) * self.sy

    def ll(self, lon, lat):
        mx, my = geo.lonlat_to_merc(lon, lat)
        return self.merc(mx, my)

    def ll_xy(self, coords) -> np.ndarray:
        arr = np.asarray([c[:2] for c in coords], dtype=float)
        x, y = self.ll(arr[:, 0], arr[:, 1])
        return np.column_stack([x, y])

    def inside(self, x: float, y: float, pad: float = 0.0) -> bool:
        g = self.g
        return g.fx + pad <= x <= g.fx + g.fw - pad and g.fy + pad <= y <= g.fy + g.fh - pad

    def hits(self, xy: np.ndarray) -> bool:
        g = self.g
        return not (xy[:, 0].max() < g.fx or xy[:, 0].min() > g.fx + g.fw
                    or xy[:, 1].max() < g.fy or xy[:, 1].min() > g.fy + g.fh)


class Placer:
    """Greedy label collision avoidance."""

    def __init__(self):
        self.boxes: list[tuple[float, float, float, float]] = []

    def free(self, box, pad: float = 1.0) -> bool:
        x0, y0, x1, y1 = box
        for a0, b0, a1, b1 in self.boxes:
            if x0 - pad < a1 and x1 + pad > a0 and y0 - pad < b1 and y1 + pad > b0:
                return False
        return True

    def add(self, box) -> None:
        self.boxes.append(box)

    def claim(self, box, pad: float = 1.0) -> bool:
        if self.free(box, pad):
            self.boxes.append(box)
            return True
        return False


# ------------------------------------------------------------ draw helpers
def thin(xy: np.ndarray, step: float = 0.4) -> np.ndarray:
    """Drop vertices closer together than `step` points along the line."""
    if len(xy) <= 2:
        return xy
    d = np.hypot(np.diff(xy[:, 0]), np.diff(xy[:, 1]))
    cum = np.concatenate([[0.0], np.cumsum(d)])
    if cum[-1] <= step:
        return xy[[0, -1]]
    idx = np.unique(np.searchsorted(cum, np.arange(0.0, cum[-1], step)))
    if idx[-1] != len(xy) - 1:
        idx = np.append(idx, len(xy) - 1)
    return xy[idx]


def path_add(p, xy) -> None:
    pts = xy.tolist() if isinstance(xy, np.ndarray) else xy
    p.moveTo(pts[0][0], pts[0][1])
    for x, y in pts[1:]:
        p.lineTo(x, y)


def halo_text(c, x, y, text, font=F_REG, size=6.0, fill=(0, 0, 0), halo=(1, 1, 1), halo_w=1.6,
              anchor="start", angle=0.0, halo_alpha=0.9) -> None:
    if not text:
        return
    w = pdfmetrics.stringWidth(text, font, size)
    dx = {"start": 0.0, "middle": -w / 2, "end": -w}[anchor]
    c.saveState()
    c.translate(x, y)
    if angle:
        c.rotate(angle)
    if halo is not None and halo_w > 0:
        # Text render mode lives in the graphics state, so isolate the stroked pass.
        c.saveState()
        c.setStrokeColorRGB(*halo)
        c.setStrokeAlpha(halo_alpha)
        c.setLineWidth(halo_w)
        c.setLineJoin(1)
        t = c.beginText(dx, 0)
        t.setFont(font, size)
        t.setTextRenderMode(1)
        t.textOut(text)
        c.drawText(t)
        c.restoreState()
    c.setFillColorRGB(*fill)
    c.setFillAlpha(1)
    t = c.beginText(dx, 0)
    t.setFont(font, size)
    t.setTextRenderMode(0)
    t.textOut(text)
    c.drawText(t)
    c.restoreState()


def fit_text(text: str, font: str, size: float, max_w: float, min_size: float = 5.0) -> tuple[str, float]:
    """Shrink, then truncate, so text fits max_w."""
    while size > min_size and pdfmetrics.stringWidth(text, font, size) > max_w:
        size -= 0.5
    if pdfmetrics.stringWidth(text, font, size) > max_w:
        while len(text) > 4 and pdfmetrics.stringWidth(text + "...", font, size) > max_w:
            text = text[:-1]
        text = text.rstrip() + "..."
    return text, size


def fmt_ele(m: float | None, units: str, with_unit: bool = True) -> str:
    if m is None:
        return "-"
    if units == "imperial":
        return f"{m / FT:,.0f}" + (" ft" if with_unit else "")
    return f"{m:,.0f}" + (" m" if with_unit else "")


def fmt_dist(m: float | None, units: str, mode: str = "foot") -> str:
    if m is None:
        return "-"
    if mode == "sail":  # passages are measured in nautical miles whatever the land units
        return f"{m / water.NM:.1f} nm"
    if units == "imperial":
        return f"{m / MILE:.1f} mi"
    return f"{m / 1000:.1f} km"


def tangent_angle(xy: np.ndarray, i: int, span: int = 3) -> float:
    a, b = xy[max(0, i - span)], xy[min(len(xy) - 1, i + span)]
    ang = math.degrees(math.atan2(b[1] - a[1], b[0] - a[0]))
    if ang > 90:
        ang -= 180
    elif ang < -90:
        ang += 180
    return ang


def rot_box(x, y, w, h, angle) -> tuple[float, float, float, float]:
    """Axis-aligned bounds of a w*h label centred at x,y rotated by angle."""
    a = math.radians(angle)
    bw = abs(w * math.cos(a)) + abs(h * math.sin(a))
    bh = abs(w * math.sin(a)) + abs(h * math.cos(a))
    return (x - bw / 2, y - bh / 2, x + bw / 2, y + bh / 2)


# ------------------------------------------------------------------ symbols
def draw_symbol(c, kind: str, x: float, y: float, r: float = 3.2) -> None:
    c.saveState()
    c.setLineJoin(1)
    c.setLineCap(1)
    c.setDash([])
    c.setStrokeAlpha(1)
    c.setFillAlpha(1)
    c.setStrokeColorRGB(1, 1, 1)
    c.setLineWidth(0.7)

    def poly(pts, fill, stroke=1):
        p = c.beginPath()
        p.moveTo(*pts[0])
        for q in pts[1:]:
            p.lineTo(*q)
        p.close()
        c.setFillColorRGB(*fill)
        c.drawPath(p, stroke=stroke, fill=1)

    def badge(letter, fill):
        c.setFillColorRGB(*fill)
        c.roundRect(x - r, y - r, 2 * r, 2 * r, r * 0.35, stroke=1, fill=1)
        c.setFillColorRGB(1, 1, 1)
        size = r * (1.55 if len(letter) == 1 else 1.05)
        c.setFont(F_BOLD, size)
        c.drawCentredString(x, y - size * 0.36, letter)

    if kind == "peak":
        poly([(x - r, y - r * 0.75), (x + r, y - r * 0.75), (x, y + r)], (0.25, 0.13, 0.03))
    elif kind == "saddle":
        for lw, col in ((2.0, (1, 1, 1)), (0.9, (0.25, 0.13, 0.03))):
            c.setStrokeColorRGB(*col)
            c.setLineWidth(lw)
            c.line(x - r * 0.8, y - r * 0.8, x + r * 0.8, y + r * 0.8)
            c.line(x - r * 0.8, y + r * 0.8, x + r * 0.8, y - r * 0.8)
    elif kind in ("spring", "water"):
        p = c.beginPath()
        p.moveTo(x, y + r * 1.25)
        p.curveTo(x + r * 0.35, y + r * 0.5, x + r * 0.95, y + r * 0.05, x + r * 0.95, y - r * 0.4)
        p.curveTo(x + r * 0.95, y - r * 1.15, x - r * 0.95, y - r * 1.15, x - r * 0.95, y - r * 0.4)
        p.curveTo(x - r * 0.95, y + r * 0.05, x - r * 0.35, y + r * 0.5, x, y + r * 1.25)
        p.close()
        c.setFillColorRGB(0.05, 0.4, 0.85)
        c.drawPath(p, stroke=1, fill=1)
        if kind == "water":
            c.setFillColorRGB(1, 1, 1)
            c.circle(x, y - r * 0.35, r * 0.36, stroke=0, fill=1)
    elif kind == "camp":
        poly([(x - r * 1.1, y - r * 0.8), (x + r * 1.1, y - r * 0.8), (x, y + r)], (0.05, 0.42, 0.18))
        poly([(x - r * 0.3, y - r * 0.8), (x + r * 0.3, y - r * 0.8), (x, y - r * 0.1)], (1, 1, 1), stroke=0)
    elif kind in ("hut", "shelter"):
        fill = (0.6, 0.08, 0.08) if kind == "hut" else (0.35, 0.35, 0.35)
        poly([(x - r * 0.85, y - r * 0.9), (x + r * 0.85, y - r * 0.9), (x + r * 0.85, y + r * 0.1),
              (x + r * 1.15, y + r * 0.1), (x, y + r * 1.1), (x - r * 1.15, y + r * 0.1),
              (x - r * 0.85, y + r * 0.1)], fill)
    elif kind == "viewpoint":
        c.setFillColorRGB(1, 1, 1)
        c.setStrokeColorRGB(0.5, 0.1, 0.6)
        c.setLineWidth(0.9)
        c.circle(x, y, r * 0.95, stroke=1, fill=1)
        c.setFillColorRGB(0.5, 0.1, 0.6)
        c.circle(x, y, r * 0.38, stroke=0, fill=1)
    elif kind == "waterfall":
        poly([(x - r, y + r * 0.8), (x + r, y + r * 0.8), (x, y - r)], (0.05, 0.4, 0.85))
    elif kind == "ford":
        c.setLineWidth(1.0)
        c.setStrokeColorRGB(0.05, 0.4, 0.85)
        poly([(x - r, y), (x, y + r), (x + r, y), (x, y - r)], (1, 1, 1))
    elif kind == "cave":
        p = c.beginPath()
        p.moveTo(x - r, y - r * 0.7)
        p.curveTo(x - r, y + r * 1.2, x + r, y + r * 1.2, x + r, y - r * 0.7)
        p.close()
        c.setFillColorRGB(0.1, 0.1, 0.1)
        c.drawPath(p, stroke=1, fill=1)
    elif kind == "parking":
        badge("P", (0.1, 0.3, 0.75))
    elif kind == "trailhead":
        badge("T", (0.05, 0.42, 0.18))
    elif kind == "toilets":
        badge("WC", (0.4, 0.4, 0.4))
    elif kind == "ranger":
        badge("R", (0.45, 0.28, 0.08))
    elif kind == "phone":
        badge("S", (0.8, 0.05, 0.05))
    else:
        c.setFillColorRGB(0.2, 0.2, 0.2)
        c.circle(x, y, r * 0.6, stroke=1, fill=1)
    c.restoreState()


def draw_north_arrow(c, x: float, y: float, h: float) -> None:
    """True-north arrow with its base at (x, y): split head, 'N' on top, on a faint white plate.

    Web Mercator keeps true north straight up everywhere on the sheet, so the arrow never tilts.
    """
    w = h * 0.36
    tip, base = y + h * 0.74, y + h * 0.08
    c.saveState()
    c.setDash([])
    c.setFillColorRGB(1, 1, 1)
    c.setFillAlpha(0.72)
    c.roundRect(x - w - 3, y - 2, 2 * w + 6, h + 8, 4, stroke=0, fill=1)
    c.setFillAlpha(1)
    c.setStrokeColorRGB(0, 0, 0)
    c.setLineWidth(0.7)
    c.setLineJoin(1)
    for side, fill in ((-1, (0, 0, 0)), (1, (1, 1, 1))):  # left half solid, right half open
        p = c.beginPath()
        p.moveTo(x, tip)
        p.lineTo(x + side * w, base)
        p.lineTo(x, base + h * 0.16)
        p.close()
        c.setFillColorRGB(*fill)
        c.drawPath(p, stroke=1, fill=1)
    c.setFillColorRGB(0, 0, 0)
    c.setFont(F_BOLD, h * 0.27)
    c.drawCentredString(x, tip + 2.2, "N")
    c.restoreState()


def draw_star(c, x, y, r) -> None:
    p = c.beginPath()
    for i in range(10):
        a = math.pi / 2 + i * math.pi / 5
        rr = r if i % 2 == 0 else r * 0.42
        px, py = x + rr * math.cos(a), y + rr * math.sin(a)
        (p.moveTo if i == 0 else p.lineTo)(px, py)
    p.close()
    c.drawPath(p, stroke=0, fill=1)


# ------------------------------------------------------------- map content
def _styles(dark: bool) -> dict:
    if dark:
        return {
            "contour": (1.0, 0.84, 0.4), "contour_a": 0.62, "contour_label": (1.0, 0.9, 0.55),
            "halo": (0, 0, 0), "trail": (1.0, 0.93, 0.2), "trail_case": (0, 0, 0), "track": (1.0, 0.72, 0.35),
            "water": (0.45, 0.82, 1.0), "water_fill": (0.3, 0.6, 0.95), "label": (1, 1, 1),
            "road": (1, 1, 1), "grid": (1, 1, 1), "grid_a": 0.55, "mag": (1.0, 0.45, 0.9),
        }
    return {
        "contour": (0.62, 0.36, 0.14), "contour_a": 0.8, "contour_label": (0.5, 0.26, 0.08),
        "halo": (1, 1, 1), "trail": (0.78, 0.04, 0.04), "trail_case": (1, 1, 1), "track": (0.45, 0.28, 0.08),
        "water": (0.1, 0.42, 0.82), "water_fill": (0.72, 0.86, 0.97), "label": (0.1, 0.1, 0.1),
        "road": (0.35, 0.35, 0.35), "grid": (0.05, 0.2, 0.55), "grid_a": 0.6, "mag": (0.75, 0.0, 0.5),
    }


def contours_enabled(req: MapRequest) -> bool:
    if req.contours == "on":
        return True
    if req.contours == "off":
        return False
    return not LAYERS[req.base]["contours"]


def utm_interval(scale: float) -> float:
    if scale < 8000:
        return 100.0
    if scale <= 150000:
        return 1000.0
    return 10000.0


def graticule_minutes(scale: float) -> float:
    for limit, m in ((15000, 0.5), (35000, 1), (80000, 2), (160000, 5), (400000, 10)):
        if scale <= limit:
            return m
    return 30


async def draw_map_page(c, req: MapRequest, g: Geom, page: Page, pages: list[Page], sh: Shared,
                        progress, *, preview: bool = False, overview_frames: list[Page] | None = None,
                        scale: float | None = None) -> dict:
    """Draws one page. Returns facts the collar/legend needs."""
    scale = scale or req.scale
    is_overview = overview_frames is not None
    layer = LAYERS[req.base]
    dark = bool(layer["dark"])
    st = _styles(dark)
    xf = Xf(g, page.bbox)
    s, w, n, e = page.bbox_ll()
    legend: dict[str, tuple] = {}
    facts: dict = {"legend": legend, "contour_interval": None, "utm_zone": None}

    # ---- base raster ------------------------------------------------------
    # Imagery has no baked-in labels, so it can always use a finer zoom than a labelled map.
    base_ppi = 250.0 if dark else 150.0
    short = layer["name"].split(" (")[0]
    z = tiles.pick_zoom(scale, page.lat, layer["maxzoom"], req.detail if not is_overview else 0, base_ppi)
    z_wanted = z
    budget = layer.get("tile_budget", 400)
    while z > 3:
        n_tiles, n_px = tiles.tile_span(page.bbox, z)
        if n_tiles <= budget and n_px <= MAX_RASTER_PIXELS:
            break
        z -= 1
    if not is_overview and layer.get("url"):
        if z < z_wanted:
            sh.warn(f"Base map detail was reduced {z_wanted - z} step(s) to stay within {budget} tiles per page "
                    f"for {short}. A larger scale or smaller paper allows more detail.")
        elif req.detail > 0 and tiles.pick_zoom(scale, page.lat, 30, req.detail, base_ppi) > layer["maxzoom"]:
            sh.warn(f"{short} has no tiles finer than zoom {layer['maxzoom']}; the base map is already at its "
                    "sharpest for this scale.")
    tile_ppi = scale * 0.0254 / geo.ground_res(page.lat, z)
    # Native tile pixels are embedded untouched. Resampling is only used for previews, for the
    # blank base (hillshade only) and to smooth very coarse sources.
    native = bool(layer.get("url")) and not preview and tile_ppi >= 110.0
    out_dpi = min(float(req.dpi), 300.0) if not layer.get("url") else max(200.0, tile_ppi)
    if preview:
        out_dpi = min(out_dpi, 110.0)
    if g.w_in * g.h_in * out_dpi * out_dpi > MAX_RASTER_PIXELS:
        out_dpi = math.sqrt(MAX_RASTER_PIXELS / (g.w_in * g.h_in))
    out_w, out_h = max(8, round(g.w_in * out_dpi)), max(8, round(g.h_in * out_dpi))
    facts["base_ppi"] = round(tile_ppi)

    want_contours = contours_enabled(req) and not is_overview
    want_hs = req.hillshade
    want_slope = req.slope_shading and not is_overview
    want_osm = (req.osm_trails or req.osm_water or req.osm_pois) and not is_overview
    want_roads = want_osm and (req.base == "blank" or dark)

    async def base_task():
        """Returns (image, mercator bbox the image covers, missing tiles, total tiles)."""
        if not layer.get("url"):
            return Image.new("RGB", (out_w, out_h), (253, 253, 250)), page.bbox, 0, 1
        if not native:
            img, miss, tot = await tiles.render_raster(req.base, page.bbox, out_w, out_h, z)
            return img, page.bbox, miss, tot
        zz = z
        for _ in range(3):
            img, bb, miss, tot, dup = await tiles.native_raster(req.base, page.bbox, zz)
            # A sheet full of identical tiles means the server has no data this deep; back off.
            if dup < 0.3 or zz <= 10:
                break
            zz -= 1
        if zz < z:
            sh.warn(f"{short} has no data at full detail here; a coarser zoom was used.")
        return img, bb, miss, tot

    async def dem_task():
        if not (want_contours or want_hs or want_slope):
            return None
        pad = (page.bbox[2] - page.bbox[0]) * 0.02
        bb = (page.bbox[0] - pad, page.bbox[1] - pad, page.bbox[2] + pad, page.bbox[3] + pad)
        if req.elevation == "lidar" and not is_overview:
            progress("Fetching lidar elevation from USGS...")
            try:
                fine = await dem.lidar_grid(bb, scale, page.lat)
                if fine is not None:
                    facts["lidar"] = True
                    return fine
                sh.warn("USGS lidar elevation covers the United States only; the standard elevation data was "
                        "used for this sheet.")
            except Exception as ex:
                sh.warn(f"{ex}; the standard elevation data was used instead. Making the map again usually works.")
        return await dem.dem_grid(bb, dem.dem_zoom_for(scale, page.lat, bb))

    async def osm_task():
        if not want_osm:
            return None
        try:
            return await osm.fetch_features(s, w, n, e, roads=want_roads)
        except Exception as ex:
            sh.warn(f"OpenStreetMap overlay skipped: {ex}")
            return None

    async def way_task():
        if not req.waymarked or is_overview:
            return None
        zz = min(z, AUX_LAYERS["waymarked"]["maxzoom"])
        wdpi = min(out_dpi, 250.0)  # the route overlay is soft line work; it does not need more
        return await tiles.render_raster("waymarked", page.bbox, round(g.w_in * wdpi), round(g.h_in * wdpi), zz,
                                         mode="RGBA")

    progress(f"Fetching map data{' for page ' + page.label if page.label else ''}...")
    (base, base_bbox, missing, total), grid, features, way = await asyncio.gather(
        base_task(), dem_task(), osm_task(), way_task())

    def _paint(base, grid, features, way):
        """Everything below is CPU work; it runs in a thread so the server stays responsive."""
        if total and missing / total > 0.5:
            sh.warn(f"{layer['name']} has no coverage for most of this area (coverage: {layer['coverage']}). "
                    "Pick a worldwide base layer.")
        elif missing:
            sh.warn(f"{missing} of {total} base map tiles could not be downloaded; blank patches may appear. "
                    "Re-running usually fills them in.")

        if (want_contours or want_hs or want_slope) and grid is None:
            sh.warn("Elevation data unavailable; contours and hillshade were skipped.")
        arr = None
        if grid is not None:
            arr, grid_bbox, grid_px = grid
            # lidar is fine enough to trace every boulder; a little more smoothing keeps contours readable
            arr = dem.smooth(arr, passes=3 if facts.get("lidar") else (1 if scale <= 30000 else 2))
            if want_hs:
                hs = dem.hillshade(arr, grid_px * math.cos(math.radians(page.lat)),
                                   z_factor=1.0 if scale <= 60000 else 2.0)
                base = dem.apply_hillshade(base, hs, grid_bbox, base_bbox, strength=0.6 if req.base == "blank" else 0.45)

        # ---- everything is clipped to the frame --------------------------------
        c.saveState()
        clip = c.beginPath()
        clip.rect(g.fx, g.fy, g.fw, g.fh)
        c.clipPath(clip, stroke=0, fill=0)

        # Line-art maps are stored losslessly (JPEG smears text and thin lines); photos as high-quality JPEG.
        bx0, by0 = (float(v) for v in xf.merc(base_bbox[0], base_bbox[1]))
        bx1, by1 = (float(v) for v in xf.merc(base_bbox[2], base_bbox[3]))
        base = base.convert("RGB")
        if preview or dark:
            buf = io.BytesIO()
            base.save(buf, "JPEG", quality=82 if preview else 93, subsampling=2)
            buf.seek(0)
            c.drawImage(ImageReader(buf), bx0, by0, bx1 - bx0, by1 - by0)
        else:
            c.drawImage(ImageReader(base), bx0, by0, bx1 - bx0, by1 - by0)
        if way is not None:
            c.drawImage(ImageReader(way[0]), g.fx, g.fy, g.fw, g.fh, mask="auto")
        if want_slope and arr is not None:
            tint = dem.slope_overlay(arr, grid_px * math.cos(math.radians(page.lat)), grid_bbox, page.bbox)
            if tint is not None:
                tb = tint.info["bbox"]
                tx0, ty0 = (float(v) for v in xf.merc(tb[0], tb[1]))
                tx1, ty1 = (float(v) for v in xf.merc(tb[2], tb[3]))
                c.drawImage(ImageReader(tint), tx0, ty0, tx1 - tx0, ty1 - ty0, mask="auto")
                for lo, _hi, rgb, label in dem.SLOPE_CLASSES:
                    legend[f"slope{lo}"] = ("fill", tuple(v / 255 for v in rgb), f"Slope {label}")
        c.setLineJoin(1)
        c.setLineCap(1)
        placer = Placer()
        # The true-north arrow sits in the top-right corner; keep labels out from under it.
        arrow_box = (g.fx + g.fw - 34, g.fy + g.fh - 58, g.fx + g.fw - 6, g.fy + g.fh - 6)
        if req.north_arrow:
            placer.add(arrow_box)

        # Reserve room for waypoint labels first: they matter most.
        feats = features["features"] if features else []
        show_polys = req.osm_water and (req.base == "blank" or dark)

        # water polygons
        if show_polys:
            for f in feats:
                if f["geometry"]["type"] != "Polygon":
                    continue
                kind = f["properties"]["kind"]
                p = c.beginPath()
                any_ring = False
                for ring in f["geometry"]["coordinates"]:
                    xy = xf.ll_xy(ring)
                    if not xf.hits(xy):
                        continue
                    path_add(p, thin(xy, 0.3))
                    p.close()
                    any_ring = True
                if not any_ring:
                    continue
                if kind == "glacier":
                    c.setFillColorRGB(0.9, 0.96, 1.0)
                    c.setFillAlpha(0.5)
                else:
                    c.setFillColorRGB(*st["water_fill"])
                    c.setFillAlpha(0.55 if dark else 0.9)
                c.setStrokeColorRGB(*st["water"])
                c.setStrokeAlpha(0.9)
                c.setLineWidth(0.5)
                c.drawPath(p, stroke=1, fill=1, fillMode=FILL_EVEN_ODD)
                legend.setdefault("lake", ("fill", st["water_fill"], "Lake / pond"))
            c.setFillAlpha(1)
            c.setStrokeAlpha(1)

        # contours
        if want_contours and arr is not None:
            progress("Tracing contour lines...")
            unit = FT if req.units == "imperial" else 1.0
            relief = float(arr.max() - arr.min())
            interval = req.contour_interval or dem.auto_interval(scale, req.units, relief)
            interval_m = interval * unit
            while relief / interval_m > 400:
                interval, interval_m = interval * 2, interval_m * 2
            levels = dem.contours(arr, grid_bbox, grid_px, interval_m, clip_bbox=page.bbox)
            facts["contour_interval"] = interval
            reg, idx = c.beginPath(), c.beginPath()
            label_jobs = []
            n_reg = n_idx = 0
            for level, is_index, lines in levels:
                for ln in lines:
                    x, y = xf.merc(ln[:, 0], ln[:, 1])
                    xy = thin(np.column_stack([x, y]), 0.45)
                    if len(xy) < 2 or not xf.hits(xy):
                        continue
                    path_add(idx if is_index else reg, xy)
                    if is_index:
                        n_idx += 1
                        label_jobs.append((level, xy))
                    else:
                        n_reg += 1
            c.setDash([])
            c.setStrokeColorRGB(*st["contour"])
            c.setStrokeAlpha(st["contour_a"] * 0.8)
            c.setLineWidth(0.3)
            if n_reg:
                c.drawPath(reg, stroke=1, fill=0)
            c.setStrokeAlpha(st["contour_a"])
            c.setLineWidth(0.75)
            if n_idx:
                c.drawPath(idx, stroke=1, fill=0)
            c.setStrokeAlpha(1)
            unit_lbl = "ft" if req.units == "imperial" else "m"
            legend["contour"] = ("line", {"color": st["contour"], "width": 0.75},
                                 f"Contour {interval:g} {unit_lbl} (bold {interval * 5:g})")
            facts["_contour_labels"] = (label_jobs, unit)

        # OSM lines
        name_jobs: list[tuple] = []
        if feats:
            groups: dict[str, list] = {}
            for f in feats:
                if f["geometry"]["type"] != "LineString":
                    continue
                kind = f["properties"]["kind"]
                if kind in ("river", "stream") and not req.osm_water:
                    continue
                if kind in ("trail", "track") and not req.osm_trails:
                    continue
                if kind.startswith("road") and not (req.osm_trails and want_roads):
                    continue
                xy = xf.ll_xy(f["geometry"]["coordinates"])
                if not xf.hits(xy):
                    continue
                xy = thin(xy, 0.35)
                sub = kind
                if kind == "stream" and f["properties"].get("intermittent"):
                    sub = "stream_int"
                if kind == "trail" and f["properties"].get("sac_scale") in (
                        "demanding_mountain_hiking", "alpine_hiking", "demanding_alpine_hiking",
                        "difficult_alpine_hiking") or f["properties"].get("highway") == "via_ferrata":
                    sub = "trail_hard"
                groups.setdefault(sub, []).append(xy)
                if f["properties"].get("name") and kind in ("trail", "track", "river", "stream"):
                    name_jobs.append((kind, f["properties"]["name"], xy))

            def stroke_group(key, color, width, dash=None, alpha=1.0, case=None, label=None, leg_key=None):
                lines = groups.get(key)
                if not lines:
                    return
                p = c.beginPath()
                for xy in lines:
                    path_add(p, xy)
                if case:
                    c.setDash([])
                    c.setStrokeColorRGB(*case[0])
                    c.setStrokeAlpha(case[2])
                    c.setLineWidth(case[1])
                    c.drawPath(p, stroke=1, fill=0)
                c.setDash(dash or [])
                c.setStrokeColorRGB(*color)
                c.setStrokeAlpha(alpha)
                c.setLineWidth(width)
                c.drawPath(p, stroke=1, fill=0)
                c.setDash([])
                c.setStrokeAlpha(1)
                if label:
                    legend.setdefault(leg_key or key, ("line", {"color": color, "width": width, "dash": dash,
                                                                 "case": case}, label))

            stroke_group("river", st["water"], 1.5, label="River")
            stroke_group("stream", st["water"], 0.7, label="Stream")
            stroke_group("stream_int", st["water"], 0.7, dash=[3, 2], label="Seasonal stream")
            stroke_group("road_minor", st["road"], 0.9, alpha=0.75, label="Road", leg_key="road")
            stroke_group("road_major", (0.85, 0.5, 0.1) if not dark else (1, 0.85, 0.5), 1.7,
                         case=((0.2, 0.2, 0.2), 2.4, 0.9), label="Highway")
            case = (st["trail_case"], 2.3, 0.55)
            stroke_group("track", st["track"], 1.0, dash=[5, 2], case=case, label="Track / 4WD")
            stroke_group("trail", st["trail"], 1.0, dash=[3.4, 1.7], case=case, label="Trail")
            stroke_group("trail_hard", st["trail"], 1.1, dash=[0.6, 2.2], case=case, label="Alpine route")

        # grid + magnetic lines
        if req.grid in ("utm", "both") and not is_overview:
            facts.update(_draw_utm_grid(c, g, xf, page, st, scale))
            legend["utm"] = ("line", {"color": st["grid"], "width": 0.35},
                             f"UTM grid {facts['utm_interval']:,.0f} m")
        if req.grid == "latlon" and not is_overview:
            _draw_graticule_lines(c, g, xf, page, st, scale)
            legend["latlon"] = ("line", {"color": st["grid"], "width": 0.35},
                                f"Lat/lon grid {graticule_minutes(scale):g}'")
        if req.mag_lines and not is_overview:
            sp = _draw_mag_lines(c, g, sh.decl["declination"], st, scale)
            legend["mag"] = ("line", {"color": st["mag"], "width": 0.4}, f"Mag. north, {sp:,.0f} m apart")

        # routes
        route_marks = []
        for i, r in enumerate(req.routes):
            if len(r.coords) < 2:
                continue
            col = hex_rgb(r.color or ROUTE_COLORS[i % len(ROUTE_COLORS)])
            xy_full = xf.ll_xy(r.coords)
            if not xf.hits(xy_full):
                continue
            xy = thin(xy_full, 0.5)
            p = c.beginPath()
            path_add(p, xy)
            c.setDash([])
            c.setStrokeColorRGB(1, 1, 1)
            c.setStrokeAlpha(0.6)
            c.setLineWidth(4.0)
            c.drawPath(p, stroke=1, fill=0)
            c.setStrokeColorRGB(*col)
            c.setStrokeAlpha(0.82)
            c.setLineWidth(2.0)
            c.drawPath(p, stroke=1, fill=0)
            c.setStrokeAlpha(1)
            legend[f"route{i}"] = ("line", {"color": col, "width": 2.0, "case": ((1, 1, 1), 4.0, 0.6)},
                                   (r.name or f"Route {i + 1}")[:34])
            route_marks.append((i, r, col))

        # ---- labels and point symbols (priority order) ------------------------
        # 1. waypoints
        for i, wp in enumerate(req.waypoints):
            x, y = (float(v) for v in xf.ll(wp.lon, wp.lat))
            if not xf.inside(x, y):
                continue
            rad = 4.6
            c.setFillColorRGB(1.0, 0.6, 0.0)
            c.setStrokeColorRGB(0, 0, 0)
            c.setLineWidth(0.7)
            c.circle(x, y, rad, stroke=1, fill=1)
            c.setFillColorRGB(0, 0, 0)
            num = str(i + 1)
            c.setFont(F_BOLD, 5.6 if len(num) < 2 else 4.6)
            c.drawCentredString(x, y - 1.9, num)
            placer.add((x - rad, y - rad, x + rad, y + rad))
            name = (wp.name or "").strip()[:40]
            if name:
                tw = pdfmetrics.stringWidth(name, F_BOLD, 6.4)
                for bx, anchor in ((x + rad + 2, "start"), (x - rad - 2, "end")):
                    box = (bx, y - 3, bx + tw, y + 4.5) if anchor == "start" else (bx - tw, y - 3, bx, y + 4.5)
                    if placer.claim(box):
                        halo_text(c, bx, y - 2.2, name, F_BOLD, 6.4, fill=(0, 0, 0), halo=(1, 1, 1), halo_w=2.0,
                                  anchor=anchor)
                        break
            legend.setdefault("waypoint", ("waypoint", None, "Waypoint"))

        # 2. route start/finish and distance marks
        for i, r, col in route_marks:
            _draw_route_marks(c, xf, r, col, req.units, placer)

        # 3. POIs
        if feats and (req.osm_pois or req.osm_water):
            pois = []
            for f in feats:
                if f["geometry"]["type"] != "Point":
                    continue
                kind = f["properties"]["kind"]
                is_water = kind in osm.WATER_KINDS
                if (is_water and not req.osm_water) or (not is_water and not req.osm_pois):
                    continue
                x, y = (float(v) for v in xf.ll(*f["geometry"]["coordinates"]))
                if xf.inside(x, y, 2):
                    pois.append((kind, f["properties"], x, y))
            order = list(osm.POI_KINDS)
            pois.sort(key=lambda t: (order.index(t[0]) if t[0] in order else 99, -(t[1].get("ele") or 0)))
            if len(pois) > 500:
                pois = pois[:500]
            for kind, props, x, y in pois:
                rad = 3.0
                if not placer.claim((x - rad, y - rad, x + rad, y + rad), pad=0.2):
                    continue
                draw_symbol(c, kind, x, y, rad)
                legend.setdefault(f"poi_{kind}", ("symbol", kind, osm.POI_KINDS.get(kind, kind)))
                name = (props.get("name") or "").strip()
                if kind == "peak" and props.get("ele") is not None:
                    name = (name + " " if name else "") + fmt_ele(props["ele"], req.units, with_unit=False)
                if not name:
                    continue
                name = name[:36]
                blue = kind in osm.WATER_KINDS
                font, size = (F_ITAL if blue else F_REG), 5.6
                tw = pdfmetrics.stringWidth(name, font, size)
                fill = st["water"] if blue else st["label"]
                for bx, by, anchor in ((x + rad + 1.5, y - 2, "start"), (x - rad - 1.5, y - 2, "end"),
                                       (x, y + rad + 1.5, "middle"), (x, y - rad - 6, "middle")):
                    x0 = bx if anchor == "start" else (bx - tw if anchor == "end" else bx - tw / 2)
                    if x0 < g.fx + 1 or x0 + tw > g.fx + g.fw - 1:
                        continue
                    if placer.claim((x0, by - 1, x0 + tw, by + size)):
                        halo_text(c, bx, by, name, font, size, fill=fill, halo=st["halo"], halo_w=1.7, anchor=anchor)
                        break

        # 4. line names (longest visible piece of each name wins)
        best: dict[tuple, tuple] = {}
        for kind, name, xy in name_jobs:
            vis = xy[(xy[:, 0] > g.fx) & (xy[:, 0] < g.fx + g.fw) & (xy[:, 1] > g.fy) & (xy[:, 1] < g.fy + g.fh)]
            if len(vis) < 2:
                continue
            length = float(np.hypot(np.diff(vis[:, 0]), np.diff(vis[:, 1])).sum())
            key = (kind in ("river", "stream"), name)
            if key not in best or length > best[key][0]:
                best[key] = (length, vis)
        for (is_water, name), (length, vis) in sorted(best.items(), key=lambda kv: -kv[1][0])[:140]:
            size = 5.4
            text = name[:40]
            tw = pdfmetrics.stringWidth(text, F_ITAL, size)
            if length < tw * 0.8:
                continue
            mid = len(vis) // 2
            x, y = float(vis[mid][0]), float(vis[mid][1])
            ang = tangent_angle(vis, mid, span=max(2, len(vis) // 12))
            # sit just above the line
            ox, oy = -math.sin(math.radians(ang)) * 2.2, math.cos(math.radians(ang)) * 2.2
            box = rot_box(x + ox, y + oy + size * 0.3, tw, size, ang)
            if box[0] < g.fx or box[2] > g.fx + g.fw or box[1] < g.fy or box[3] > g.fy + g.fh:
                continue
            if placer.claim(box, pad=2.0):
                fill = st["water"] if is_water else st["trail"]
                halo_text(c, x + ox, y + oy, text, F_ITAL, size, fill=fill, halo=st["halo"], halo_w=1.7,
                          anchor="middle", angle=ang)

        # 5. contour elevation labels
        if "_contour_labels" in facts:
            jobs, unit = facts.pop("_contour_labels")
            size = 4.8
            for level, xy in jobs:
                seg = np.hypot(np.diff(xy[:, 0]), np.diff(xy[:, 1]))
                cum = np.concatenate([[0.0], np.cumsum(seg)])
                line_len = float(cum[-1])
                if line_len < 70:
                    continue
                text = f"{level / unit:,.0f}".replace(",", "")
                tw = pdfmetrics.stringWidth(text, F_REG, size)
                spots = [line_len / 2] if line_len < 420 else list(np.arange(170.0, line_len - 60, 330.0))
                for d in spots:
                    i = int(np.searchsorted(cum, d))
                    i = min(max(i, 1), len(xy) - 2)
                    x, y = float(xy[i][0]), float(xy[i][1])
                    if not xf.inside(x, y, 10):
                        continue
                    ang = tangent_angle(xy, i, span=3)
                    if placer.claim(rot_box(x, y, tw + 2, size + 1, ang), pad=6.0):
                        halo_text(c, x - math.sin(math.radians(ang)) * -size * 0.33,
                                  y - math.cos(math.radians(ang)) * size * 0.33, text, F_REG, size,
                                  fill=st["contour_label"], halo=st["halo"], halo_w=1.5 if dark else 2.2, anchor="middle", angle=ang,
                                  halo_alpha=0.7 if dark else 0.95)

        if req.north_arrow:
            draw_north_arrow(c, (arrow_box[0] + arrow_box[2]) / 2, arrow_box[1] + 4, 34)

        # overview: page footprints
        if overview_frames:
            for fr in overview_frames:
                x0, y0 = (float(v) for v in xf.merc(fr.bbox[0], fr.bbox[1]))
                x1, y1 = (float(v) for v in xf.merc(fr.bbox[2], fr.bbox[3]))
                c.setFillColorRGB(1, 0.85, 0.2)
                c.setFillAlpha(0.10)
                c.setStrokeColorRGB(0.8, 0.0, 0.0)
                c.setStrokeAlpha(0.9)
                c.setLineWidth(1.2)
                c.rect(x0, y0, x1 - x0, y1 - y0, stroke=1, fill=1)
                c.setFillAlpha(1)
                halo_text(c, (x0 + x1) / 2, (y0 + y1) / 2 - 6, fr.label, F_BOLD, 18, fill=(0.75, 0, 0),
                          halo=(1, 1, 1), halo_w=3, anchor="middle")
        c.restoreState()

        # ---- neatline and margin annotation -----------------------------------
        c.setStrokeColorRGB(0, 0, 0)
        c.setLineWidth(0.9)
        c.setDash([])
        c.rect(g.fx, g.fy, g.fw, g.fh, stroke=1, fill=0)
        if not is_overview:
            if req.grid in ("utm", "both"):
                _draw_utm_labels(c, g, facts)
            if req.grid in ("latlon", "both", "utm"):
                _draw_graticule_ticks(c, g, xf, page, scale, all_sides=(req.grid == "latlon"))
            _draw_neighbours(c, g, page, pages, req)
        return facts

    return await run_cpu(_paint, base, grid, features, way)


def _draw_route_marks(c, xf: Xf, r, col, units: str, placer: Placer) -> None:
    cum = geo.cumulative_distance(r.coords)
    total = float(cum[-1])
    unit_m = water.NM if r.mode == "sail" else (MILE if units == "imperial" else 1000.0)
    n_units = total / unit_m
    step = 1 if n_units <= 24 else (5 if n_units <= 120 else 10)
    arr = np.asarray([c_[:2] for c_ in r.coords], dtype=float)
    k = step
    while k * unit_m < total - unit_m * 0.15:
        d = k * unit_m
        lon, lat = float(np.interp(d, cum, arr[:, 0])), float(np.interp(d, cum, arr[:, 1]))
        x, y = (float(v) for v in xf.ll(lon, lat))
        if xf.inside(x, y, 3) and placer.claim((x - 3.6, y - 3.6, x + 3.6, y + 3.6), pad=0.5):
            c.setFillColorRGB(1, 1, 1)
            c.setStrokeColorRGB(*col)
            c.setLineWidth(0.9)
            c.circle(x, y, 3.6, stroke=1, fill=1)
            c.setFillColorRGB(0, 0, 0)
            txt = str(k)
            c.setFont(F_BOLD, 4.8 if len(txt) < 3 else 3.8)
            c.drawCentredString(x, y - 1.7, txt)
        k += step
    start, end = arr[0], arr[-1]
    loop = float(geo.haversine(start[1], start[0], end[1], end[0])) < 80
    marks = [(start, "S", (0.05, 0.5, 0.15))] + ([] if loop else [(end, "F", (0.75, 0.05, 0.05))])
    for pt, letter, fill in marks:
        x, y = (float(v) for v in xf.ll(pt[0], pt[1]))
        if not xf.inside(x, y, 3):
            continue
        c.setFillColorRGB(*fill)
        c.setStrokeColorRGB(1, 1, 1)
        c.setLineWidth(0.9)
        c.circle(x, y, 4.4, stroke=1, fill=1)
        c.setFillColorRGB(1, 1, 1)
        c.setFont(F_BOLD, 5.6)
        c.drawCentredString(x, y - 2.0, letter)
        placer.add((x - 4.4, y - 4.4, x + 4.4, y + 4.4))


def _edge_crossings(xy: np.ndarray, axis: int, value: float) -> list[float]:
    """Where a polyline crosses a horizontal (axis=1) or vertical (axis=0) line; returns the other coord."""
    v = xy[:, axis] - value
    out = []
    for i in np.where(v[:-1] * v[1:] <= 0)[0]:
        d = v[i] - v[i + 1]
        t = 0.5 if d == 0 else v[i] / d
        out.append(float(xy[i, 1 - axis] + t * (xy[i + 1, 1 - axis] - xy[i, 1 - axis])))
    return out


def _draw_utm_grid(c, g: Geom, xf: Xf, page: Page, st: dict, scale: float) -> dict:
    iv = utm_interval(scale)
    zone = geo.utm_zone(page.lon)
    b = page.bbox
    sx = np.linspace(b[0], b[2], 7)
    sy = np.linspace(b[1], b[3], 7)
    gx, gy = np.meshgrid(sx, sy)
    lon, lat = geo.merc_to_lonlat(gx.ravel(), gy.ravel())
    _, north, e, n = geo.latlon_to_utm(lat, lon, zone)
    e0, e1 = math.floor(e.min() / iv) * iv, math.ceil(e.max() / iv) * iv
    n0, n1 = math.floor(n.min() / iv) * iv, math.ceil(n.max() / iv) * iv
    c.setDash([])
    c.setStrokeColorRGB(*st["grid"])
    c.setStrokeAlpha(st["grid_a"])
    c.setLineWidth(0.35)
    p = c.beginPath()
    east_marks, north_marks = [], []
    ns = np.linspace(n0 - iv, n1 + iv, 40)
    es = np.linspace(e0 - iv, e1 + iv, 40)
    for ev in np.arange(e0, e1 + iv / 2, iv):
        la, lo = geo.utm_to_latlon(zone, north, np.full_like(ns, ev), ns)
        x, y = xf.ll(lo, la)
        xy = np.column_stack([x, y])
        if not xf.hits(xy):
            continue
        path_add(p, xy)
        for edge, yv in (("bottom", g.fy), ("top", g.fy + g.fh)):
            for xc in _edge_crossings(xy, 1, yv):
                if g.fx + 2 <= xc <= g.fx + g.fw - 2:
                    east_marks.append((edge, xc, ev))
    for nv in np.arange(n0, n1 + iv / 2, iv):
        la, lo = geo.utm_to_latlon(zone, north, es, np.full_like(es, nv))
        x, y = xf.ll(lo, la)
        xy = np.column_stack([x, y])
        if not xf.hits(xy):
            continue
        path_add(p, xy)
        for edge, xv in (("left", g.fx), ("right", g.fx + g.fw)):
            for yc in _edge_crossings(xy, 0, xv):
                if g.fy + 2 <= yc <= g.fy + g.fh - 2:
                    north_marks.append((edge, yc, nv))
    c.drawPath(p, stroke=1, fill=0)
    c.setStrokeAlpha(1)
    return {"utm_zone": f"{zone}{geo.lat_band(page.lat)}", "utm_interval": iv,
            "_east_marks": east_marks, "_north_marks": north_marks}


def _utm_label(c, x, y, value, iv, suffix, angle=0.0, anchor="middle") -> None:
    """USGS-style label: small leading digits, large principal digits."""
    c.saveState()
    c.translate(x, y)
    if angle:
        c.rotate(angle)
    if iv >= 1000:
        km = f"{int(round(value / 1000)):d}"
        small, big = km[:-2], km[-2:]
        tail = ("000m" + suffix) if suffix else ""
    else:
        small, big, tail = "", f"{value / 1000:.1f}", (" km" + suffix if suffix else "")
    parts = [(small, F_REG, 4.2), (big, F_BOLD, 6.0), (tail, F_REG, 4.2)]
    width = sum(pdfmetrics.stringWidth(t, f, s) for t, f, s in parts)
    cx = {"middle": -width / 2, "start": 0.0, "end": -width}[anchor]
    c.setFillColorRGB(0.05, 0.2, 0.55)
    for t, f, s in parts:
        if not t:
            continue
        c.setFont(f, s)
        c.drawString(cx, 0, t)
        cx += pdfmetrics.stringWidth(t, f, s)
    c.restoreState()


def _draw_utm_labels(c, g: Geom, facts: dict) -> None:
    iv = facts["utm_interval"]
    east = sorted(m for m in facts.pop("_east_marks", []) if m[0] == "bottom")
    north = sorted(m for m in facts.pop("_north_marks", []) if m[0] == "left")
    facts.pop("_north_marks", None)
    last = -1e9
    first = True
    for _, x, v in sorted(east, key=lambda m: m[1]):
        if x - last < 26:
            continue
        _utm_label(c, x, g.fy - 7.2, v, iv, "E" if first else "")
        first, last = False, x
    last = -1e9
    first = True
    for _, y, v in sorted(north, key=lambda m: m[1]):
        if y - last < 26:
            continue
        _utm_label(c, g.fx - 2.6, y, v, iv, "N" if first else "", angle=90)
        first, last = False, y


def _graticule_values(lo: float, hi: float, minutes: float) -> list[float]:
    step = minutes / 60.0
    k0, k1 = math.ceil(lo / step - 1e-9), math.floor(hi / step + 1e-9)
    return [k * step for k in range(k0, k1 + 1)]


def _draw_graticule_lines(c, g: Geom, xf: Xf, page: Page, st: dict, scale: float) -> None:
    s, w, n, e = page.bbox_ll()
    m = graticule_minutes(scale)
    c.setDash([])
    c.setStrokeColorRGB(*st["grid"])
    c.setStrokeAlpha(st["grid_a"])
    c.setLineWidth(0.35)
    for lon in _graticule_values(w, e, m):
        x = float(xf.ll(lon, page.lat)[0])
        c.line(x, g.fy, x, g.fy + g.fh)
    for lat in _graticule_values(s, n, m):
        y = float(xf.ll(page.lon, lat)[1])
        c.line(g.fx, y, g.fx + g.fw, y)
    c.setStrokeAlpha(1)


def _draw_graticule_ticks(c, g: Geom, xf: Xf, page: Page, scale: float, all_sides: bool) -> None:
    s, w, n, e = page.bbox_ll()
    m = graticule_minutes(scale)
    secs = m < 1
    c.setStrokeColorRGB(0, 0, 0)
    c.setLineWidth(0.6)
    c.setFillColorRGB(0, 0, 0)
    size = 5.0
    last = -1e9
    for lon in _graticule_values(w, e, m):
        x = float(xf.ll(lon, page.lat)[0])
        if not (g.fx + 1 <= x <= g.fx + g.fw - 1):
            continue
        c.line(x, g.fy + g.fh, x, g.fy + g.fh - 5)
        c.line(x, g.fy, x, g.fy + 5)
        if x - last < 40:
            continue
        last = x
        txt = geo.fmt_dm(lon, False, secs)
        c.setFont(F_REG, size)
        c.drawCentredString(min(max(x, g.fx + 16), g.fx + g.fw - 16), g.fy + g.fh + 3.2, txt)
        if all_sides:
            c.drawCentredString(min(max(x, g.fx + 16), g.fx + g.fw - 16), g.fy - 7.0, txt)
    last = -1e9
    for lat in _graticule_values(s, n, m):
        y = float(xf.ll(page.lon, lat)[1])
        if not (g.fy + 1 <= y <= g.fy + g.fh - 1):
            continue
        c.line(g.fx, y, g.fx + 5, y)
        c.line(g.fx + g.fw, y, g.fx + g.fw - 5, y)
        if y - last < 40:
            continue
        last = y
        txt = geo.fmt_dm(lat, True, secs)
        yy = min(max(y, g.fy + 16), g.fy + g.fh - 16)
        c.saveState()
        c.translate(g.fx + g.fw + 3.2, yy)
        c.rotate(-90)
        c.setFont(F_REG, size)
        c.drawCentredString(0, 0, txt)
        c.restoreState()
        if all_sides:
            c.saveState()
            c.translate(g.fx - 3.2, yy)
            c.rotate(90)
            c.setFont(F_REG, size)
            c.drawCentredString(0, 0, txt)
            c.restoreState()


def _nice_spacing(scale: float, target_cm: float = 4.0) -> float:
    target = target_cm / 100.0 * scale
    return min((100, 200, 250, 500, 1000, 2000, 5000, 10000, 20000, 50000), key=lambda v: abs(math.log(v / target)))


def _draw_mag_lines(c, g: Geom, decl: float, st: dict, scale: float) -> float:
    spacing = _nice_spacing(scale)
    sp = spacing / scale / 0.0254 * PT
    a = math.radians(decl)
    dx, dy = math.sin(a), math.cos(a)  # along magnetic north
    nx, ny = math.cos(a), -math.sin(a)  # perpendicular
    cx, cy = g.fx + g.fw / 2, g.fy + g.fh / 2
    diag = math.hypot(g.fw, g.fh)
    c.setDash([])
    c.setStrokeColorRGB(*st["mag"])
    c.setFillColorRGB(*st["mag"])
    c.setStrokeAlpha(0.6)
    c.setFillAlpha(0.75)
    c.setLineWidth(0.4)
    n = int(diag / sp / 2) + 2
    for i in range(-n, n + 1):
        ox, oy = cx + i * sp * nx, cy + i * sp * ny
        c.line(ox - dx * diag, oy - dy * diag, ox + dx * diag, oy + dy * diag)
        # arrowheads pointing to magnetic north, staggered
        for t in (-0.3, 0.3):
            tx, ty = ox + dx * (g.fh * t + (i % 2) * 20), oy + dy * (g.fh * t + (i % 2) * 20)
            p = c.beginPath()
            p.moveTo(tx + dx * 5, ty + dy * 5)
            p.lineTo(tx - dx * 1.5 + nx * 1.9, ty - dy * 1.5 + ny * 1.9)
            p.lineTo(tx - dx * 1.5 - nx * 1.9, ty - dy * 1.5 - ny * 1.9)
            p.close()
            c.drawPath(p, stroke=0, fill=1)
    c.setStrokeAlpha(1)
    c.setFillAlpha(1)
    return spacing


def _draw_neighbours(c, g: Geom, page: Page, pages: list[Page], req: MapRequest) -> None:
    if len(pages) < 2:
        return
    by_rc = {(p.row, p.col): p for p in pages}
    spots = {
        (-1, 0): (g.fx + g.fw / 2, g.fy + g.fh + 3.2, 0),
        (1, 0): (g.fx + g.fw / 2, g.fy - 7.4, 0),
        (0, -1): (g.fx - 3.0, g.fy + g.fh / 2, 90),
        (0, 1): (g.fx + g.fw + 3.2, g.fy + g.fh / 2, -90),
    }
    for (dr, dc), (x, y, ang) in spots.items():
        nb = by_rc.get((page.row + dr, page.col + dc))
        if not nb:
            continue
        txt = f"> PAGE {nb.label} >"
        tw = pdfmetrics.stringWidth(txt, F_BOLD, 6.2)
        c.saveState()
        c.translate(x, y)
        c.rotate(ang)
        c.setFillColorRGB(1, 1, 1)
        c.rect(-tw / 2 - 3, -1.6, tw + 6, 8, stroke=0, fill=1)
        c.setFillColorRGB(0.75, 0, 0)
        c.setFont(F_BOLD, 6.2)
        c.drawCentredString(0, 0, txt)
        c.restoreState()


# -------------------------------------------------------------------- collar
def _scale_bar_spec(scale: float, max_pt: float, metric: bool):
    """Pick a round bar length that fits. Returns (unit_m, unit_label, total_units, n_div, label_every)."""
    if metric:
        cands = [(1.0, "m", v) for v in (50, 100, 200, 300, 400, 500)] + \
                [(1000.0, "km", v) for v in (1, 2, 3, 4, 5, 10, 20, 30, 40, 50, 100)]
    else:
        cands = [(FT, "ft", v) for v in (200, 500, 1000, 2000)] + \
                [(MILE, "mi", v) for v in (0.5, 1, 2, 3, 4, 5, 10, 20, 30, 40, 50, 100)]
    best = cands[0]
    for unit_m, lbl, v in cands:
        if v * unit_m / scale / 0.0254 * PT <= max_pt:
            best = (unit_m, lbl, v)
    unit_m, lbl, v = best
    mant = v / (10 ** math.floor(math.log10(v)))
    mant = round(mant, 3)
    if mant in (3.0, 4.0, 5.0):
        n_div, every = int(mant), 1
    else:
        n_div, every = 4, 2
    return unit_m, lbl, v, n_div, every


def _draw_scale_bar(c, x: float, y: float, scale: float, max_pt: float, metric: bool, labels_above: bool) -> float:
    unit_m, lbl, total, n_div, every = _scale_bar_spec(scale, max_pt, metric)
    length = total * unit_m / scale / 0.0254 * PT
    seg = length / n_div
    h = 3.4
    c.setLineWidth(0.5)
    c.setStrokeColorRGB(0, 0, 0)
    for i in range(n_div):
        c.setFillColorRGB(*((0, 0, 0) if i % 2 == 0 else (1, 1, 1)))
        c.rect(x + i * seg, y, seg, h, stroke=1, fill=1)
    c.setFillColorRGB(0, 0, 0)
    c.setFont(F_REG, 5.4)
    ty = y + h + 1.8 if labels_above else y - 5.6
    for i in range(0, n_div + 1, every):
        v = total * i / n_div
        txt = f"{v:g}"
        if i == n_div:
            txt += f" {lbl}"
            c.drawString(x + i * seg - pdfmetrics.stringWidth(f"{v:g}", F_REG, 5.4) / 2, ty, txt)
        else:
            c.drawCentredString(x + i * seg, ty, txt)
    return length


def _legend_sample(c, item, x, y, w=15.0, dark=False) -> None:
    typ, spec, _ = item
    c.saveState()
    c.setLineCap(0)
    if dark and typ in ("line", "fill"):
        # light-on-dark symbology needs a dark swatch to be visible on white paper
        c.setFillColorRGB(0.22, 0.27, 0.2)
        c.rect(x - 1, y - 1.2, w + 2, 6.4, stroke=0, fill=1)
    if typ == "line":
        if spec.get("case") and not dark:
            col, cw, ca = spec["case"]
            if col != (1, 1, 1):
                c.setStrokeColorRGB(*col)
                c.setLineWidth(cw)
                c.line(x, y + 2, x + w, y + 2)
        c.setStrokeColorRGB(*spec["color"])
        c.setLineWidth(max(spec["width"], 0.5))
        if spec.get("dash"):
            c.setDash(spec["dash"])
        c.line(x, y + 2, x + w, y + 2)
    elif typ == "fill":
        c.setFillColorRGB(*spec)
        c.setStrokeColorRGB(0.1, 0.42, 0.82)
        c.setLineWidth(0.5)
        c.rect(x + 2, y - 0.5, w - 4, 5, stroke=1, fill=1)
    elif typ == "symbol":
        draw_symbol(c, spec, x + w / 2, y + 2, 2.7)
    elif typ == "waypoint":
        c.setFillColorRGB(1.0, 0.6, 0.0)
        c.setStrokeColorRGB(0, 0, 0)
        c.setLineWidth(0.6)
        c.circle(x + w / 2, y + 2, 3.2, stroke=1, fill=1)
        c.setFillColorRGB(0, 0, 0)
        c.setFont(F_BOLD, 4.4)
        c.drawCentredString(x + w / 2, y + 0.5, "1")
    c.restoreState()


def draw_collar(c, g: Geom, req: MapRequest, page: Page, pages: list[Page], sh: Shared, facts: dict,
                scale: float | None = None, heading: str | None = None) -> None:
    scale = scale or req.scale
    x0, w = g.fx, g.fw
    top = g.fy - g.gutter - 1
    bottom = g.margin
    attr_h = 12.0
    c.setFillColorRGB(0, 0, 0)
    c.setStrokeColorRGB(0, 0, 0)
    c.setDash([])

    wide = w > 700
    widths = (0.24, 0.24, 0.19, 0.33) if wide else (0.24, 0.25, 0.22, 0.29)
    xs = [x0]
    for f in widths[:-1]:
        xs.append(xs[-1] + f * w)
    bw = [f * w for f in widths]
    pad = 5.0

    # ---- block A: title ---------------------------------------------------
    ax, aw = xs[0], bw[0] - pad
    y = top - 11
    title = heading or req.title or sh.title or "Hiking map"
    t, size = fit_text(title, F_BOLD, 11.5, aw, 7.0)
    c.setFont(F_BOLD, size)
    c.drawString(ax, y, t)
    y -= 9
    sub = req.subtitle
    if page.label and not heading:
        sub = (sub + "  ·  " if sub else "") + f"Page {page.label} ({page.index + 1} of {len(pages)})"
    if sub:
        t, size = fit_text(sub, F_REG, 7.4, aw, 5.5)
        c.setFont(F_REG, size)
        c.drawString(ax, y, t)
        y -= 8.4
    lines = [
        f"Center {geo.fmt_latlon(page.lat, page.lon)}",
        f"UTM {geo.utm_string(page.lat, page.lon)}",
        f"USNG {geo.usng_string(page.lat, page.lon)}",
        f"Datum WGS84 · Web Mercator · scale true at {abs(page.lat):.2f}°{'N' if page.lat >= 0 else 'S'}",
        f"Declination date {sh.date.isoformat()} · printed {dt.date.today().isoformat()}",
    ]
    for ln in lines:
        if y < bottom + attr_h + 2:
            break
        t, size = fit_text(ln, F_REG, 6.0, aw, 4.6)
        c.setFont(F_REG, size)
        c.drawString(ax, y, t)
        y -= 7.3
    if req.notes and y > bottom + attr_h + 4:
        for ln in simpleSplit(req.notes, F_ITAL, 6.0, aw):
            if y < bottom + attr_h + 2:
                break
            c.setFont(F_ITAL, 6.0)
            c.drawString(ax, y, ln)
            y -= 7.2

    # ---- block B: scale ---------------------------------------------------
    bx, bwid = xs[1], bw[1] - pad
    cxm = bx + bwid / 2
    y = top - 10
    c.setFont(F_BOLD, 9.5)
    c.drawCentredString(cxm, y, f"SCALE 1:{scale:,.0f}")
    bar_max = bwid - 26
    y -= 16
    _, _, tot, _, _ = _scale_bar_spec(scale, bar_max, True)
    um, _, tot, _, _ = _scale_bar_spec(scale, bar_max, True)
    len_m = tot * um / scale / 0.0254 * PT
    _draw_scale_bar(c, cxm - len_m / 2 - 6, y, scale, bar_max, True, labels_above=True)
    y -= 13
    um, _, tot, _, _ = _scale_bar_spec(scale, bar_max, False)
    len_i = tot * um / scale / 0.0254 * PT
    _draw_scale_bar(c, cxm - len_i / 2 - 6, y + 4, scale, bar_max, False, labels_above=False)
    y -= 12
    c.setFont(F_REG, 6.0)
    ft_per_in = scale / 12.0
    in_txt = f"1 in = {ft_per_in:,.0f} ft" if ft_per_in < 5280 else f"1 in = {scale / 63360:.2f} mi"
    cm_m = scale / 100.0
    cm_txt = f"1 cm = {cm_m:,.0f} m" if cm_m < 1000 else f"1 cm = {cm_m / 1000:g} km"
    c.drawCentredString(cxm, y, f"{in_txt}   ·   {cm_txt}")
    y -= 7.4
    extra = []
    if facts.get("contour_interval"):
        u = "ft" if req.units == "imperial" else "m"
        extra.append(f"Contour interval {facts['contour_interval']:g} {u}")
    elif LAYERS[req.base]["contours"]:
        extra.append("Contours as drawn on base map")
    if facts.get("utm_zone"):
        extra.append(f"Grid: UTM zone {facts['utm_zone']}, {facts['utm_interval']:,.0f} m")
    for ln in extra:
        if y < bottom + attr_h + 2:
            break
        c.drawCentredString(cxm, y, ln)
        y -= 7.2
    c.setFont(F_ITAL, 5.2)
    if y >= bottom + attr_h + 2:
        c.drawCentredString(cxm, y, "Print at 100% / actual size to keep the scale true")

    # ---- block C: declination --------------------------------------------
    dx0, dw = xs[2], bw[2] - pad
    d = sh.decl
    decl, conv = d["declination"], d["grid_convergence"]
    show_gn = req.grid in ("utm", "both")
    L = top - (bottom + attr_h) - 20
    base_y = bottom + attr_h + 4

    def shown(a, minimum):
        if abs(a) < 0.05:
            return 0.0
        return math.copysign(min(max(abs(a), minimum), 30.0), a)

    a_m, a_g = shown(decl, 9.0), shown(conv, 5.0) if show_gn else 0.0
    if show_gn and a_m * a_g > 0 and abs(abs(a_m) - abs(a_g)) < 8:
        if abs(decl) >= abs(conv):
            a_m = math.copysign(abs(a_g) + 8, a_m)
        else:
            a_g = math.copysign(abs(a_m) + 8, a_g)
    lean = [a for a in (a_m, a_g) if a]
    if lean and all(a < 0 for a in lean):
        base_x = dx0 + 36
    elif lean and all(a > 0 for a in lean):
        base_x = dx0 + 10
    else:
        base_x = dx0 + 23
    c.setLineWidth(0.7)
    c.setStrokeColorRGB(0, 0, 0)
    c.setFillColorRGB(0, 0, 0)
    c.line(base_x, base_y, base_x, base_y + L)
    draw_star(c, base_x, base_y + L + 4, 3.6)
    c.setFont(F_BOLD, 5.4)
    # "TN" goes on the side away from the magnetic arrow
    (c.drawRightString(base_x - 5, base_y + L + 2, "TN") if a_m >= 0 else c.drawString(base_x + 5, base_y + L + 2, "TN"))
    # magnetic north: half arrow
    am = math.radians(a_m)
    mx, my = base_x + math.sin(am) * L * 0.88, base_y + math.cos(am) * L * 0.88
    c.line(base_x, base_y, mx, my)
    side = 1 if a_m >= 0 else -1
    p = c.beginPath()
    p.moveTo(mx, my)
    p.lineTo(mx - math.sin(am) * 7 + math.cos(am) * 2.6 * side, my - math.cos(am) * 7 - math.sin(am) * 2.6 * side)
    p.lineTo(mx - math.sin(am) * 5, my - math.cos(am) * 5)
    p.close()
    c.drawPath(p, stroke=0, fill=1)
    c.setFont(F_BOLD, 5.4)
    c.drawCentredString(mx + side * 4, my + 2.5, "MN")
    if show_gn and abs(conv) >= 0.05:
        ag = math.radians(a_g)
        gx_, gy_ = base_x + math.sin(ag) * L * 0.72, base_y + math.cos(ag) * L * 0.72
        c.setLineWidth(0.5)
        c.line(base_x, base_y, gx_, gy_)
        c.drawCentredString(gx_ + (4 if a_g >= 0 else -4), gy_ + 2, "GN")
    tx = dx0 + 48
    tw_max = dw - 48
    y = top - 9
    c.setFont(F_BOLD, 5.8)
    c.drawString(tx, y, "DECLINATION")
    y -= 10.5
    c.setFont(F_BOLD, 9.5)
    c.drawString(tx, y, magnetic.fmt_angle(decl))
    y -= 8
    sign = "+" if decl >= 0 else "-"
    inv = "-" if decl >= 0 else "+"
    info = [
        f"MN is {magnetic.fmt_angle(decl)} of true N",
        f"Drift {magnetic.fmt_angle(d['annual_change'], 2)}/yr",
        f"True = Mag {sign} {abs(decl):.1f}°",
        f"Mag = True {inv} {abs(decl):.1f}°",
    ]
    if show_gn:
        info.append(f"GN {magnetic.fmt_angle(conv)} of true N")
    info.append(f"{d['model']}{' (out of range!)' if d['model_out_of_range'] else ''}; diagram schematic")
    for ln in info:
        if y < bottom + attr_h + 1:
            break
        t, size = fit_text(ln, F_REG, 5.6, tw_max, 4.2)
        c.setFont(F_REG, size)
        c.drawString(tx, y, t)
        y -= 6.9

    # ---- block D: legend ---------------------------------------------------
    lx, lw = xs[3], bw[3]
    y_top = top - 8
    c.setFont(F_BOLD, 5.8)
    c.drawString(lx, y_top, "LEGEND")
    items = list(facts.get("legend", {}).values())
    row_h = 7.7
    rows = max(1, int((y_top - 4 - (bottom + attr_h)) // row_h))
    n_cols = 3 if lw > 230 else (2 if lw > 130 else 1)
    col_w = lw / n_cols
    for i, item in enumerate(items[: rows * n_cols]):
        col, row = divmod(i, rows)
        ix = lx + col * col_w
        iy = y_top - 9 - row * row_h
        _legend_sample(c, item, ix, iy, dark=bool(LAYERS[req.base]["dark"]))
        t, size = fit_text(item[2], F_REG, 5.6, col_w - 20, 4.4)
        c.setFillColorRGB(0, 0, 0)
        c.setFont(F_REG, size)
        c.drawString(ix + 18, iy, t)
    if not items:
        c.setFont(F_ITAL, 5.6)
        c.drawString(lx, y_top - 9, "Symbols as drawn on the base map")

    # ---- attribution -------------------------------------------------------
    parts = [LAYERS[req.base]["attribution"]]
    if req.osm_trails or req.osm_water or req.osm_pois or req.routes:
        parts.append("Trails/POIs © OpenStreetMap contributors (ODbL)")
    if facts.get("contour_interval") or req.hillshade or req.slope_shading:
        parts.append("Elevation: USGS 3DEP lidar (public domain)" if facts.get("lidar")
                     else AUX_LAYERS["dem"]["attribution"])
    if req.waymarked:
        parts.append(AUX_LAYERS["waymarked"]["attribution"])
    parts.append("Declination: NOAA/NCEI World Magnetic Model")
    parts.append("Trail and water data can be wrong or out of date - carry a compass and verify on the ground.")
    text = " · ".join(p for p in parts if p)
    c.setFillColorRGB(0.3, 0.3, 0.3)
    c.setFont(F_REG, 4.6)
    yy = bottom + 6.2
    for ln in simpleSplit(text, F_REG, 4.6, w)[:2]:
        c.drawString(x0, yy, ln)
        yy -= 5.4
    # hairline between map and collar blocks
    c.setStrokeColorRGB(0.6, 0.6, 0.6)
    c.setLineWidth(0.3)
    for xv in xs[1:]:
        c.line(xv - pad / 2 - 1, bottom + attr_h + 1, xv - pad / 2 - 1, top - 2)


# ---------------------------------------------------------------- trip sheet
def _md_lines(text: str, width: float):
    """Tiny markdown subset -> (font, size, indent, text) lines."""
    out = []
    for raw in text.replace("\r", "").split("\n"):
        line = raw.rstrip()
        if not line.strip():
            out.append((F_REG, 4.0, 0, ""))
            continue
        stripped = line.lstrip()
        font, size, indent = F_REG, 8.2, 0.0
        if stripped.startswith("#"):
            level = len(stripped) - len(stripped.lstrip("#"))
            stripped = stripped.lstrip("#").strip()
            font, size = F_BOLD, {1: 11.0, 2: 9.8}.get(level, 8.8)
        elif stripped[:2] in ("- ", "* "):
            stripped = "•  " + stripped[2:]
            indent = 8.0
        stripped = stripped.replace("**", "").replace("__", "").replace("`", "")
        wrapped = simpleSplit(stripped, font, size, width - indent) or [""]
        for j, wline in enumerate(wrapped):
            out.append((font, size, indent + (8.0 if j and indent else 0.0), wline))
    return out


def draw_trip_sheet(c, g: Geom, req: MapRequest, sh: Shared) -> None:
    m = 0.6 * PT
    x0, x1 = m, g.pw - m
    w = x1 - x0
    y = g.ph - m

    def need(h):
        nonlocal y
        if y - h < m:
            c.showPage()
            y = g.ph - m

    def heading(txt):
        nonlocal y
        need(30)
        y -= 6
        c.setFillColorRGB(0.1, 0.25, 0.15)
        c.setFont(F_BOLD, 10.5)
        c.drawString(x0, y - 9, txt.upper())
        c.setStrokeColorRGB(0.1, 0.25, 0.15)
        c.setLineWidth(0.8)
        c.line(x0, y - 12.5, x1, y - 12.5)
        c.setFillColorRGB(0, 0, 0)
        y -= 20

    def table(cols, rows, size=7.4):
        """cols: [(header, width_fraction, align)]."""
        nonlocal y
        widths = [f * w for _, f, _ in cols]
        need(14)
        c.setFont(F_BOLD, size)
        cx = x0
        for (h, _, align), cw in zip(cols, widths):
            (c.drawRightString(cx + cw - 3, y - 8, h) if align == "r" else c.drawString(cx + 2, y - 8, h))
            cx += cw
        c.setStrokeColorRGB(0.5, 0.5, 0.5)
        c.setLineWidth(0.4)
        c.line(x0, y - 10.5, x1, y - 10.5)
        y -= 12
        for i, row in enumerate(rows):
            cells = [simpleSplit(str(v), F_REG, size, cw - 5) or [""] for v, cw in zip(row, widths)]
            h = max(len(cl) for cl in cells) * (size + 1.6) + 2.5
            need(h)
            if i % 2 == 0:
                c.setFillColorRGB(0.95, 0.96, 0.94)
                c.rect(x0, y - h + 1.5, w, h, stroke=0, fill=1)
            c.setFillColorRGB(0, 0, 0)
            c.setFont(F_REG, size)
            cx = x0
            for (_, _, align), cw, cl in zip(cols, widths, cells):
                for j, ln in enumerate(cl):
                    ty = y - size - j * (size + 1.6)
                    (c.drawRightString(cx + cw - 3, ty, ln) if align == "r" else c.drawString(cx + 2, ty, ln))
                cx += cw
            y -= h
        y -= 4

    title = req.title or sh.title or "Hiking map"
    c.setFont(F_BOLD, 16)
    t, size = fit_text(f"{title} - trip sheet", F_BOLD, 16, w, 10)
    c.setFont(F_BOLD, size)
    c.drawString(x0, y - 14, t)
    y -= 20
    c.setFont(F_REG, 8)
    c.setFillColorRGB(0.3, 0.3, 0.3)
    bits = [req.subtitle, f"Trip date {sh.date.isoformat()}", f"Map scale 1:{req.scale:,}"]
    c.drawString(x0, y - 8, "   ·   ".join(b for b in bits if b))
    c.setFillColorRGB(0, 0, 0)
    y -= 14

    # navigation facts
    heading("Navigation data")
    d = sh.decl
    tz = sh.forecast.get("timezone") if sh.forecast else None
    sun = weather.sun_times(req.lat, req.lon, sh.date, tz)
    facts = [
        ("Map center", f"{geo.fmt_latlon(req.lat, req.lon)}    UTM {geo.utm_string(req.lat, req.lon)}    "
                       f"USNG {geo.usng_string(req.lat, req.lon)}"),
        ("Center elevation", fmt_ele(sh.center_ele, req.units)),
        ("Magnetic declination", f"{magnetic.fmt_angle(d['declination'])} on {d['date']}, drifting "
                                 f"{magnetic.fmt_angle(d['annual_change'], 2)} per year ({d['model']}).  "
                                 f"True bearing = magnetic bearing {'+' if d['declination'] >= 0 else '-'} "
                                 f"{abs(d['declination']):.1f}°."),
        ("Grid convergence", f"{magnetic.fmt_angle(d['grid_convergence'])} (grid north relative to true north); "
                             f"grid-magnetic angle {abs(d['grid_magnetic_angle']):.1f}°."),
    ]
    if sun:
        facts.append(("Sun", f"Sunrise {sun['sunrise']}, sunset {sun['sunset']} ({sun['tz']}), "
                             f"{sun['daylight_hours']:.1f} h of daylight on {sh.date.isoformat()}."))
    else:
        facts.append(("Sun", "No sunrise/sunset on this date at this latitude (polar day or night)."))
    for k, v in facts:
        lines = simpleSplit(v, F_REG, 8, w - 110)
        need(len(lines) * 10 + 2)
        c.setFont(F_BOLD, 8)
        c.drawString(x0, y - 8, k)
        c.setFont(F_REG, 8)
        for j, ln in enumerate(lines):
            c.drawString(x0 + 110, y - 8 - j * 10, ln)
        y -= len(lines) * 10 + 2

    # routes
    stats = [s for s in sh.route_stats if s]
    if stats:
        heading("Routes")
        rows = []
        for r, s in zip(req.routes, sh.route_stats):
            if not s:
                continue
            mode = s.get("mode", "foot")
            if mode == "foot":
                rows.append([r.name, fmt_dist(s["distance_m"], req.units), "+" + fmt_ele(s.get("ascent_m"), req.units),
                             "-" + fmt_ele(s.get("descent_m"), req.units),
                             f"{fmt_ele(s.get('min_ele_m'), req.units, False)} - {fmt_ele(s.get('max_ele_m'), req.units)}",
                             routing.fmt_hours(s.get("naismith_hours"))])
            else:
                a, b = s.get("start_ele_m"), s.get("end_ele_m")
                levels = (f"{fmt_ele(a, req.units, False)} to {fmt_ele(b, req.units)}"
                          if a is not None and b is not None and abs(a - b) >= 3 else "-")
                rows.append([f"{r.name} ({mode})", fmt_dist(s["distance_m"], req.units, mode), "-", "-", levels,
                             routing.fmt_hours(s.get("naismith_hours"))])
        table([("Route", 0.30, "l"), ("Distance", 0.12, "r"), ("Ascent", 0.13, "r"), ("Descent", 0.13, "r"),
               ("Elevation range", 0.18, "r"), ("Moving time*", 0.14, "r")], rows)
        modes = {s.get("mode", "foot") for s in stats}
        notes_ = []
        if "foot" in modes:
            notes_.append("* On foot, Naismith's rule: 5 km/h plus 1 h per 600 m of ascent. No breaks, pack weight, "
                          "snow or off-trail travel included - pad generously.")
        if "paddle" in modes:
            notes_.append("* Paddling at 4.5 km/h (2.8 mph) on still water. Wind, current, portages and breaks are "
                          "not included. Elevations are put-in to take-out, from the terrain model.")
        if "sail" in modes:
            notes_.append("* Under way at 5 knots through the water. Tide, current, tacking and sea state are not "
                          "included.")
        if modes & {"paddle", "sail"}:
            notes_.append("  " + water.CAVEAT)
        c.setFont(F_ITAL, 6.4)
        c.setFillColorRGB(0.35, 0.35, 0.35)
        for ln in notes_:
            need(9)
            c.drawString(x0, y - 4, ln)
            y -= 8
        c.setFillColorRGB(0, 0, 0)
        y -= 4
        # courses to steer for crossings and passages (not for winding rivers)
        for r, s in zip(req.routes, sh.route_stats):
            if not s or s.get("mode", "foot") == "foot":
                continue
            legs = water.legs(r.coords)
            if not legs:
                continue
            decl = sh.decl["declination"]
            speed = s.get("speed_kmh") or water.MODES[s["mode"]]
            rows = [[i + 1, f"{lg['bearing']:03.0f}° T", f"{(lg['bearing'] - decl) % 360:03.0f}° M",
                     fmt_dist(lg["distance_m"], req.units, s["mode"]),
                     routing.fmt_hours(lg["distance_m"] / 1000.0 / speed),
                     f"{lg['to'][1]:.5f}, {lg['to'][0]:.5f}"] for i, lg in enumerate(legs)]
            need(40)
            c.setFont(F_BOLD, 7.6)
            c.drawString(x0, y - 8, f"Courses - {r.name}")
            y -= 12
            table([("Leg", 0.07, "l"), ("Course, true", 0.16, "l"), ("Course, magnetic", 0.19, "l"),
                   ("Distance", 0.14, "r"), ("Time", 0.14, "r"), ("To (lat, lon)", 0.30, "r")], rows, size=7.0)
            y -= 4
        for i, (r, s) in enumerate(zip(req.routes, sh.route_stats)):
            if s and len(s.get("profile") or []) > 2:
                need(128)
                _draw_profile(c, x0, y - 120, w, 112, r.name, s, req.units,
                              hex_rgb(r.color or ROUTE_COLORS[i % len(ROUTE_COLORS)]))
                y -= 130

    if req.waypoints:
        heading("Waypoints")
        rows = []
        for i, wp in enumerate(req.waypoints):
            ele = sh.wp_elev[i] if i < len(sh.wp_elev) else None
            rows.append([i + 1, wp.name, f"{wp.lat:.5f}, {wp.lon:.5f}", geo.usng_string(wp.lat, wp.lon),
                         fmt_ele(ele, req.units), wp.note])
        table([("#", 0.04, "l"), ("Name", 0.20, "l"), ("Lat, lon (WGS84)", 0.19, "l"), ("USNG / MGRS", 0.17, "l"),
               ("Elev.", 0.09, "r"), ("Notes", 0.31, "l")], rows, size=7.0)

    if req.forecast and sh.forecast and sh.forecast.get("days"):
        fc = sh.forecast
        u = fc["units"]
        heading(f"Forecast at map center (fetched {dt.date.today().isoformat()})")
        rows = []
        for dday in fc["days"][:10]:
            def fmt(v, suffix="", nd=0):
                return "-" if v is None else f"{v:.{nd}f}{suffix}"
            rows.append([dday["date"], dday["summary"], f"{fmt(dday['t_max'])} / {fmt(dday['t_min'])} {u['temp']}",
                         f"{fmt(dday['precip_prob'], '%')}  {fmt(dday['precip'], ' ' + u['precip'], 2)}",
                         f"{weather.compass(dday.get('wind_dir'))} {fmt(dday['wind'])} "
                         f"(gust {fmt(dday['gust'])}) {u['wind']}".strip(),
                         f"{dday['sunrise']} / {dday['sunset']}"])
        table([("Date", 0.13, "l"), ("Weather", 0.21, "l"), ("High / low", 0.16, "l"), ("Precip", 0.16, "l"),
               ("Wind", 0.20, "l"), ("Sun up / down", 0.14, "l")], rows, size=7.0)
        c.setFont(F_ITAL, 6.4)
        c.setFillColorRGB(0.35, 0.35, 0.35)
        need(10)
        ele = fc.get("model_elevation_m")
        c.drawString(x0, y - 4, f"Open-Meteo, model elevation {fmt_ele(ele, req.units)}. Mountain weather differs "
                                "sharply with altitude and aspect; re-check before leaving.")
        c.setFillColorRGB(0, 0, 0)
        y -= 12

    if req.plan_text.strip():
        heading("Trip plan")
        for font, size, indent, text in _md_lines(req.plan_text, w):
            need(size + 3)
            if text:
                c.setFont(font, size)
                c.drawString(x0 + indent, y - size, text)
            y -= size + 2.6

    heading("Leave-behind details")
    for label in ("Party members / phones", "Vehicle / plate / trailhead", "Planned return (date, time)",
                  "Emergency contact", "Call for help if not back by"):
        need(20)
        c.setFont(F_REG, 8)
        c.drawString(x0, y - 12, label)
        c.setStrokeColorRGB(0.4, 0.4, 0.4)
        c.setLineWidth(0.4)
        c.line(x0 + 150, y - 13, x1, y - 13)
        y -= 19
    need(14)
    c.setFont(F_ITAL, 7)
    c.drawString(x0, y - 10, "In an emergency give rescuers a grid reference from the map (USNG/UTM or lat/lon) and "
                             "the datum: WGS84.")


def _draw_profile(c, x, y, w, h, name, stats, units, color) -> None:
    prof = np.asarray(stats["profile"], dtype=float)
    dist, ele = prof[:, 0], prof[:, 1]
    du = MILE if units == "imperial" else 1000.0
    eu = FT if units == "imperial" else 1.0
    px0, py0 = x + 34, y + 16
    pw_, ph_ = w - 44, h - 30
    lo, hi = float(ele.min()), float(ele.max())
    span = max(hi - lo, 30.0)
    lo_p, hi_p = lo - span * 0.08, hi + span * 0.12
    c.setFont(F_BOLD, 7.6)
    c.setFillColorRGB(0, 0, 0)
    c.drawString(x, y + h - 8, f"Elevation profile - {name} ({'ft' if units == 'imperial' else 'm'})")
    c.setStrokeColorRGB(0.75, 0.75, 0.75)
    c.setLineWidth(0.3)
    c.setFont(F_REG, 5.8)
    # y grid
    raw = (hi_p - lo_p) / eu / 4
    step = min((10, 20, 25, 50, 100, 200, 250, 500, 1000, 2000, 2500, 5000), key=lambda v: abs(v - raw))
    v = math.ceil(lo_p / eu / step) * step
    while v * eu <= hi_p:
        yy = py0 + (v * eu - lo_p) / (hi_p - lo_p) * ph_
        c.line(px0, yy, px0 + pw_, yy)
        c.drawRightString(px0 - 3, yy - 2, f"{v:,.0f}")
        v += step
    total = float(dist[-1])
    raw = total / du / 6
    step = min((0.1, 0.2, 0.25, 0.5, 1, 2, 2.5, 5, 10, 20, 25, 50), key=lambda v_: abs(v_ - raw))
    v = 0.0
    while v * du <= total + 1:
        xx = px0 + v * du / total * pw_
        c.line(xx, py0, xx, py0 + ph_)
        c.drawCentredString(xx, py0 - 7, f"{v:g}")
        v += step
    c.drawRightString(px0 + pw_, py0 - 14, "miles" if units == "imperial" else "km")
    xs_ = px0 + dist / total * pw_
    ys_ = py0 + (ele - lo_p) / (hi_p - lo_p) * ph_
    p = c.beginPath()
    p.moveTo(px0, py0)
    for a, b in zip(xs_.tolist(), ys_.tolist()):
        p.lineTo(a, b)
    p.lineTo(px0 + pw_, py0)
    p.close()
    c.setFillColorRGB(*color)
    c.setFillAlpha(0.18)
    c.drawPath(p, stroke=0, fill=1)
    c.setFillAlpha(1)
    p = c.beginPath()
    path_add(p, np.column_stack([xs_, ys_]))
    c.setStrokeColorRGB(*color)
    c.setLineWidth(1.1)
    c.drawPath(p, stroke=1, fill=0)
    c.setStrokeColorRGB(0, 0, 0)
    c.setLineWidth(0.5)
    c.rect(px0, py0, pw_, ph_, stroke=1, fill=0)


# ---------------------------------------------------------------------- main
def _fit_scale(pages: list[Page], g: Geom, lat: float) -> float:
    minx = min(p.bbox[0] for p in pages)
    maxx = max(p.bbox[2] for p in pages)
    miny = min(p.bbox[1] for p in pages)
    maxy = max(p.bbox[3] for p in pages)
    k = math.cos(math.radians(lat))
    need = max((maxx - minx) * k / (g.w_in * 0.0254), (maxy - miny) * k / (g.h_in * 0.0254)) * 1.06
    for sc in (25000, 50000, 62500, 75000, 100000, 125000, 150000, 200000, 250000, 300000, 400000, 500000,
               750000, 1000000):
        if sc >= need:
            return float(sc)
    return float(math.ceil(need / 100000) * 100000)


async def gather_shared(req: MapRequest, preview: bool, progress) -> Shared:
    try:
        date = dt.date.fromisoformat(req.date) if req.date else dt.date.today()
    except ValueError:
        date = dt.date.today()
    progress("Looking up elevation and declination...")
    pts = [[req.lon, req.lat]] + [[w.lon, w.lat] for w in req.waypoints]

    async def title_task():
        if req.title:
            return req.title
        try:
            return await asyncio.wait_for(osm.reverse(req.lat, req.lon), 8)
        except Exception:
            return ""

    async def elev_task():
        try:
            return await dem.sample_elevations(pts)
        except Exception:
            return [None] * len(pts)

    async def stats_task():
        if preview or not req.trip_sheet:
            return [None] * len(req.routes)
        out = []
        for r in req.routes:
            try:
                out.append(await routing.route_stats(r.coords, mode=routing.mode_of(r.mode))
                           if len(r.coords) >= 2 else None)
            except Exception:
                out.append(None)
        return out

    async def forecast_task():
        if preview or not req.trip_sheet:
            return None
        try:
            return await weather.forecast(req.lat, req.lon, req.units)
        except Exception:
            return None

    title, elev, stats, fc = await asyncio.gather(title_task(), elev_task(), stats_task(), forecast_task())
    decl = magnetic.declination(req.lat, req.lon, elev[0] or 0.0, date)
    sh = Shared(decl=decl, title=title, date=date, route_stats=stats, wp_elev=elev[1:], center_ele=elev[0],
                forecast=fc)
    if decl["model_out_of_range"]:
        sh.warn(f"The trip date {date} is outside the WMM2025 validity window (2025-2030); "
                "declination is extrapolated.")
    return sh


async def render_pdf(req: MapRequest, progress=None, preview: bool = False) -> tuple[bytes, list[str], dict]:
    """Returns (pdf bytes, warnings, metadata)."""
    progress = progress or (lambda msg: None)
    g = geometry(req)
    pages = layout_pages(req, g)
    if preview:
        pages = pages[:1]
    sh = await gather_shared(req, preview, progress)
    buf = io.BytesIO()
    c = rl_canvas.Canvas(buf, pagesize=(g.pw, g.ph), pageCompression=1)
    c.setTitle(req.title or sh.title or "Hiking map")
    c.setAuthor("HikeMapPrinter")
    c.setSubject(f"1:{req.scale} hiking map centred {geo.fmt_latlon(req.lat, req.lon)}")

    all_pages = layout_pages(req, g)
    if len(all_pages) > 1 and req.overview and not preview:
        progress("Drawing overview page...")
        ov_scale = _fit_scale(all_pages, g, req.lat)
        ov_req = req.model_copy(update={"scale": int(ov_scale), "cols": 1, "rows": 1, "osm_trails": False,
                                        "osm_water": False, "osm_pois": False, "mag_lines": False})
        ov_page = layout_pages(ov_req, g)[0]
        facts = await draw_map_page(c, ov_req, g, ov_page, [ov_page], sh, progress, overview_frames=all_pages,
                                    scale=ov_scale)
        facts["legend"]["frames"] = ("line", {"color": (0.8, 0, 0), "width": 1.2}, "Page footprints")
        draw_collar(c, g, ov_req, ov_page, [ov_page], sh, facts, scale=ov_scale,
                    heading=f"{req.title or sh.title or 'Hiking map'} - page index")
        c.showPage()

    for p in pages:
        facts = await draw_map_page(c, req, g, p, all_pages, sh, progress, preview=preview)
        draw_collar(c, g, req, p, all_pages, sh, facts)
        c.showPage()

    if req.trip_sheet and not preview:
        progress("Writing trip sheet...")
        draw_trip_sheet(c, g, req, sh)
        c.showPage()
    progress("Finishing PDF...")
    c.save()
    meta = {"pages": len(pages), "title": req.title or sh.title, "declination": sh.decl,
            "center_elevation_m": sh.center_ele}
    return buf.getvalue(), sh.warnings, meta


async def render_frame(req: MapRequest, w_in: float = 3.2, h_in: float = 2.4, dpi: float = 160) -> bytes:
    """Only the map area (no margin, no collar) as a PNG, drawn by the same code as a full sheet.

    Used for style samples. The scale is honoured, so a 3.2 inch wide frame at 1:24,000 shows
    about 2 km of ground.
    """
    g = Geom(w_in * PT, h_in * PT, 0, 0, 0, 0, 0, w_in * PT, h_in * PT)
    one = req.model_copy(update={"cols": 1, "rows": 1, "trip_sheet": False})
    page = layout_pages(one, g)[0]
    quiet = lambda msg: None  # noqa: E731
    sh = await gather_shared(one, True, quiet)
    buf = io.BytesIO()
    c = rl_canvas.Canvas(buf, pagesize=(g.pw, g.ph), pageCompression=1)
    await draw_map_page(c, one, g, page, [page], sh, quiet)
    c.showPage()
    c.save()
    return await run_cpu(pdf_to_png, buf.getvalue(), dpi)


def pdf_to_png(pdf: bytes, dpi: int = 110, page: int = 0) -> bytes:
    import pypdfium2 as pdfium

    doc = pdfium.PdfDocument(pdf)
    try:
        image = doc[min(page, len(doc) - 1)].render(scale=dpi / 72.0).to_pil().convert("RGB")
    finally:
        doc.close()
    buf = io.BytesIO()
    image.save(buf, "PNG")
    return buf.getvalue()
