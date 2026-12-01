"""Check that paddling and sailing routes stay on the water.

    python tests/water_routing.py [out_dir]

Uses live map data (OpenStreetMap via Overpass, BRouter), no API credits. The first run in a new
area waits on the public Overpass servers and can take a few minutes; later runs use the cache.
Writes one PDF per case to tests/out/ so the lines can be checked by eye.
"""
import asyncio
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import ai, geo, render, routing, service, tiles, water  # noqa: E402
from app.models import MapRequest, RouteIn  # noqa: E402

OUT = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else pathlib.Path(__file__).parent / "out")
OUT.mkdir(parents=True, exist_ok=True)

TAHOE = [[-120.1040, 38.9540], [-119.9310, 39.1980]]       # Emerald Bay to Sand Harbor, across the lake
SAN_JUAN = [[-123.0100, 48.5370], [-122.9050, 48.6950]]    # Friday Harbor to Eastsound, islands in the way
SAN_MARCOS = [[-97.9345, 29.8890], [-97.8752, 29.8578]]    # a narrow, winding river with a dam on it
MID_TAHOE = [[-120.040, 39.095], [-120.025, 39.105]]        # 5 km from the nearest shore
OPEN_SEA = [[-125.50, 40.00], [-125.90, 40.40]]            # Pacific, 100 km off California
DESERT = [[-116.500, 39.500], [-116.450, 39.520]]          # central Nevada: no water at all


def km(coords) -> float:
    return float(geo.cumulative_distance(coords)[-1]) / 1000.0


async def main() -> int:
    failures = []

    def check(label, ok, detail=""):
        print(("ok   " if ok else "FAIL ") + label + (f"  [{detail}]" if detail else ""))
        if not ok:
            failures.append(label)

    async def pdf(name, base, r, mode):
        req = MapRequest(**service.fit_sheet(r["coords"]), base=base, title=name, trip_sheet=True,
                         routes=[RouteIn(name=name, coords=r["coords"], mode=mode)], **service.overlay_defaults(base))
        data, _, _ = await render.render_pdf(req)
        (OUT / f"water_{name.lower().replace(' ', '_')}.pdf").write_bytes(data)
        return data

    # a lake: straight across open water, not along a centre line and not round by road
    r = await routing.snap_route(TAHOE, "paddle")
    check("lake crossing is routed over open water", r["snapped"] and r["method"] == "water", r.get("method"))
    check("lake crossing is close to a straight line", km(r["coords"]) < 1.15 * km(TAHOE), f"{km(r['coords']):.1f} km")
    check("a lake crossing has no ascent and a paddling time",
          (st := await routing.route_stats(r["coords"], mode="paddle"))["ascent_m"] is None
          and abs(st["naismith_hours"] - km(r["coords"]) / 4.5) < 0.05)
    await pdf("Lake Tahoe", "opentopo", r, "paddle")

    # far out on a big lake no shoreline is near the points: the lake still has to be found
    r = await routing.snap_route(MID_TAHOE, "paddle")
    check("a short route far from shore on a big lake is still on water", r["snapped"] and r["method"] == "water",
          r.get("note") or r.get("method"))
    r = await routing.snap_route(OPEN_SEA, "sail")
    check("open sea with no coast near is a straight passage", r["snapped"] and r["method"] == "open", r.get("method"))

    # the sea: has to go round islands
    r = await routing.snap_route(SAN_JUAN, "sail")
    ratio = km(r["coords"]) / km(SAN_JUAN)
    check("sea passage goes round the islands", r["snapped"] and r["method"] == "water" and 1.15 < ratio < 2.0,
          f"{ratio:.2f} x straight")
    legs = water.legs(r["coords"])
    check("sea passage breaks into a short list of courses",
          0 < len(legs) <= 16 and abs(sum(lg["distance_m"] for lg in legs) / 1000 - km(r["coords"])) < 0.06 * km(r["coords"]),
          f"{len(legs)} legs")
    data = await pdf("San Juan Islands", "osm", r, "sail")
    check("trip sheet prints for a sailing route", data[:5] == b"%PDF-")

    # a river: the mapped channel, and the dam on it is reported
    r = await routing.snap_route(SAN_MARCOS, "paddle")
    check("river trip follows the river channel", r["snapped"] and r["method"] == "river", r.get("method"))
    check("river trip is longer than the straight line (it meanders)", km(r["coords"]) > 1.3 * km(SAN_MARCOS))
    check("the dam on the river is reported as a hazard", any(h["kind"] == "dam" for h in r.get("hazards", [])),
          ", ".join(f"{h['label']} {h.get('name') or ''}".strip() for h in r.get("hazards", [])))
    await pdf("San Marcos River", "usgs_topo", r, "paddle")

    # dry land: say so instead of drawing a paddle across the desert
    r = await routing.snap_route(DESERT, "paddle")
    check("no water means no water route, with a reason", not r["snapped"] and bool(r["note"]), r.get("note") or "")

    # walking is untouched
    r = await routing.snap_route([[-119.5584, 37.7325], [-119.5331, 37.7249]], "hiking")
    check("hiking routes still follow trails", r["snapped"] and r.get("mode") == "foot")

    # what the planner sees
    res = await ai._t_plan_route({"name": "Paddle", "profile": "paddle",
                                  "waypoints": [{"lat": p[1], "lon": p[0]} for p in SAN_MARCOS]}, {"units": "imperial"})
    check("planner gets a water route with its hazards",
          res["travel"] == "paddle" and res["snapped_to_water"] and res["hazards_on_route"]
          and ai.ROUTES[res["route_id"]]["mode"] == "paddle")

    await tiles.close_http()
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
