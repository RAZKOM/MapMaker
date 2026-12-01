"""Command line / scripting entry point (no web server needed).

    python -m app.cli "Mount Whitney" --scale 24000 --base usgs_topo -o whitney.pdf
"""
from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

from . import gallery, osm, render, service, tiles
from .config import LAYERS, PAPERS
from .models import MapRequest


async def make_map(place: str, *, scale: int = 24000, base: str = "opentopo", paper: str = "letter",
                   orientation: str = "portrait", units: str = "imperial", cols: int = 1, rows: int = 1,
                   png: bool = False, **extra) -> tuple[bytes, list[str], str]:
    """Geocode `place` and render it. Returns (file bytes, warnings, resolved place name)."""
    hits = await osm.geocode(place)
    if not hits:
        raise LookupError(f"Could not find '{place}'. Try adding a region, or pass 'lat, lon'.")
    hit = hits[0]
    overlays = service.overlay_defaults(base)
    overlays.update(extra)
    title = "" if hit["type"] == "coordinates" else hit["name"].split(",")[0]
    req = MapRequest(lat=hit["lat"], lon=hit["lon"], scale=scale, base=base, paper=paper, orientation=orientation,
                     units=units, cols=cols, rows=rows, title=title, **overlays)
    pdf, warnings, _meta = await render.render_pdf(req)
    data = await asyncio.to_thread(render.pdf_to_png, pdf, 150) if png else pdf
    return data, warnings, hit["name"]


def main() -> int:
    ap = argparse.ArgumentParser(description="Render a printable hiking map.")
    ap.add_argument("place", help="Place name or 'lat, lon'")
    ap.add_argument("-o", "--output", default="map.pdf", help="Output file (.pdf or .png)")
    ap.add_argument("--scale", type=int, default=24000, help="Scale denominator, e.g. 24000")
    ap.add_argument("--base", default="opentopo", choices=list(LAYERS))
    ap.add_argument("--paper", default="letter", choices=list(PAPERS))
    ap.add_argument("--landscape", action="store_true")
    ap.add_argument("--metric", action="store_true")
    ap.add_argument("--pages", default="1x1", help="Pages across x down, e.g. 2x2")
    ap.add_argument("--mag-lines", action="store_true", help="Draw magnetic north lines")
    ap.add_argument("--lidar", action="store_true", help="Use USGS lidar elevation for contours (US only)")
    ap.add_argument("--slopes", action="store_true", help="Tint slopes of 27 degrees and steeper")
    ap.add_argument("--styles", action="store_true",
                    help="Instead of a map, write a JPEG showing the place in every style (use -o styles.jpg)")
    a = ap.parse_args()
    try:
        cols, rows = (int(v) for v in a.pages.lower().split("x"))
    except ValueError:
        ap.error("--pages must look like 2x1")

    async def run():
        try:
            if a.styles:
                hits = await osm.geocode(a.place)
                if not hits:
                    raise LookupError(f"Could not find '{a.place}'.")
                sheet = await gallery.style_sheet(hits[0]["lat"], hits[0]["lon"], hits[0]["name"].split(",")[0],
                                                  "metric" if a.metric else "imperial")
                return sheet, [], hits[0]["name"]
            return await make_map(a.place, scale=a.scale, base=a.base, paper=a.paper,
                                  orientation="landscape" if a.landscape else "portrait",
                                  units="metric" if a.metric else "imperial", cols=cols, rows=rows,
                                  png=a.output.lower().endswith(".png"), mag_lines=a.mag_lines,
                                  elevation="lidar" if a.lidar else "standard", slope_shading=a.slopes)
        finally:
            await tiles.close_http()

    try:
        data, warnings, name = asyncio.run(run())
    except (LookupError, ValueError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    Path(a.output).write_bytes(data)
    print(f"{name}\n-> {a.output} ({len(data) / 1e6:.1f} MB)")
    for w in warnings:
        print(f"warning: {w}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
