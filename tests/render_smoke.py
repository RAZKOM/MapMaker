"""Render two real sheets and report size, timing and warnings.

    python tests/render_smoke.py [out_dir]

Uses the live free data sources (and the local cache), not the trip planner.
"""
import asyncio
import pathlib
import sys
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from app import render, tiles  # noqa: E402
from app.models import MapRequest  # noqa: E402

OUT = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else pathlib.Path(__file__).parent / "out")


async def main() -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    cases = {
        "whitney_usgs": MapRequest(lat=36.5786, lon=-118.2920, scale=24000, base="usgs_topo", osm_trails=True,
                                   osm_water=True, osm_pois=True, title="Mount Whitney"),
        "whitney_imagery": MapRequest(lat=36.5786, lon=-118.2920, scale=24000, base="usgs_imagery", osm_trails=True,
                                      osm_water=True, osm_pois=True, mag_lines=True),
    }
    failed = 0
    for name, req in cases.items():
        t = time.time()
        pdf, warnings, meta = await render.render_pdf(req)
        (OUT / f"{name}.pdf").write_bytes(pdf)
        (OUT / f"{name}.png").write_bytes(render.pdf_to_png(pdf, 100))
        ok = pdf[:5] == b"%PDF-" and abs(meta["declination"]["declination"] - 11.8) < 1.0
        failed += not ok
        print(f"{'ok  ' if ok else 'FAIL'} {name}: {len(pdf) / 1e6:.1f} MB in {time.time() - t:.0f}s, "
              f"declination {meta['declination']['declination']}, warnings {warnings}")
    await tiles.close_http()
    return failed


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
