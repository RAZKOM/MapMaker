"""Regenerate the example images shown in the README.

    python scripts/make_examples.py

Only openly licensed base maps are used here so the images can be redistributed:
USGS (public domain), OpenTopoMap (CC-BY-SA) and the built-in vector style
(OpenStreetMap ODbL + open elevation data). Attribution is printed in each map's margin.
"""
from __future__ import annotations

import asyncio
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

import pypdfium2 as pdfium  # noqa: E402

from app import render, routing, tiles  # noqa: E402
from app.models import MapRequest, RouteIn, WaypointIn  # noqa: E402

OUT = pathlib.Path(__file__).resolve().parent.parent / "docs" / "examples"


def save_jpeg(page, path: pathlib.Path, dpi: int, quality: int = 86, crop=None) -> None:
    """Rasterise a PDF page (optionally a crop given in points from the top-left) to a JPEG."""
    image = page.render(scale=dpi / 72.0).to_pil().convert("RGB")
    if crop:
        image = image.crop(tuple(round(v * dpi / 72.0) for v in crop))
    image.save(path, "JPEG", quality=quality, optimize=True)
    print(f"  {path.name}  {path.stat().st_size / 1024:.0f} kB")


async def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)

    # 1. Yosemite: USGS topo with a routed hike, waypoints and a trip sheet.
    hike = await routing.snap_route([[-119.5584, 37.7325], [-119.5332, 37.7459]], "hiking")
    xs = [c[0] for c in hike["coords"]]
    ys = [c[1] for c in hike["coords"]]
    half_dome = MapRequest(
        lat=(min(ys) + max(ys)) / 2, lon=(min(xs) + max(xs)) / 2, scale=25000, base="usgs_topo",
        osm_trails=True, osm_pois=True, osm_water=True, mag_lines=True, trip_sheet=True, forecast=False,
        title="Half Dome", subtitle="Yosemite National Park - via the Mist Trail",
        routes=[RouteIn(name="Happy Isles to Half Dome", coords=hike["coords"])],
        waypoints=[WaypointIn(name="Happy Isles TH", lat=37.7325, lon=-119.5584, note="Shuttle stop 16, water, toilets"),
                   WaypointIn(name="Nevada Fall", lat=37.7249, lon=-119.5331, note="Last reliable toilets"),
                   WaypointIn(name="Sub Dome", lat=37.7478, lon=-119.5296, note="Permit check; cables start above")],
        plan_text="# Notes\n- Cables are usually up late May to mid October; a permit is required.\n"
                  "- Carry 3-4 litres of water: none above Little Yosemite Valley.\n"
                  "- Turn around if thunderstorms build; the dome is exposed.",
    )
    # 2. Grand Canyon: public-domain aerial imagery with generated contours.
    canyon = MapRequest(lat=36.0900, lon=-112.1060, scale=24000, base="usgs_imagery", osm_trails=True,
                        osm_pois=True, osm_water=True, title="Bright Angel & South Kaibab",
                        subtitle="Grand Canyon National Park")
    # 3. Matterhorn: fully vector map drawn from contours and OpenStreetMap, metric.
    matterhorn = MapRequest(lat=45.9763, lon=7.6586, scale=25000, base="blank", paper="a4", orientation="landscape",
                            units="metric", hillshade=True, osm_trails=True, osm_water=True, osm_pois=True,
                            grid="latlon", title="Matterhorn", subtitle="Zermatt / Breuil-Cervinia")
    # 4. Dolomites: OpenTopoMap with highlighted trails and a UTM grid.
    tre_cime = MapRequest(lat=46.6187, lon=12.3027, scale=25000, base="opentopo", paper="a4", units="metric",
                          osm_trails=True, title="Tre Cime di Lavaredo", subtitle="Dolomiti di Sesto")

    jobs = {"half-dome-usgs-topo": half_dome, "grand-canyon-imagery": canyon,
            "matterhorn-vector": matterhorn, "tre-cime-opentopomap": tre_cime}
    for name, req in jobs.items():
        print(name)
        pdf, warnings, _ = await render.render_pdf(req, progress=lambda m: None)
        for w in warnings:
            print("  warning:", w)
        doc = pdfium.PdfDocument(pdf)
        save_jpeg(doc[0], OUT / f"{name}.jpg", dpi=110)
        if name == "half-dome-usgs-topo":
            save_jpeg(doc[len(doc) - 1], OUT / "half-dome-trip-sheet.jpg", dpi=100)
        if name == "grand-canyon-imagery":
            # what the PDF looks like when you zoom in: a 2.6 x 1.7 inch piece at 400 dpi
            w, h = doc[0].get_size()
            x, y = w * 0.36, h * 0.30
            save_jpeg(doc[0], OUT / "grand-canyon-detail.jpg", dpi=400, quality=88, crop=(x, y, x + 187, y + 122))
        doc.close()
    await tiles.close_http()


if __name__ == "__main__":
    asyncio.run(main())
