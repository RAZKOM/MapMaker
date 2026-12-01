# MapMaker

Type a place, get a print-ready hiking map.

MapMaker builds topographic maps for the trail: contours, trails, water, scale bars, a UTM grid and
a true/magnetic north diagram, laid out on the paper size you choose and exported as a PDF.
Everything comes from free, keyless open data.

It runs two ways from the same code:

- **In the browser, with no server.** The repository doubles as a static site: the Python map engine
  runs inside the visitor's browser as WebAssembly. Nothing to install, nothing uploaded.
- **On your own machine.** Clone and run it for faster rendering, a disk cache, PNG export, a command
  line, a Telegram bot and the optional Claude trip planner (the only part that can cost money).

![The MapMaker web UI](docs/examples/ui.jpg)

## Examples

| USGS topo with a routed hike | Aerial imagery with generated contours |
|---|---|
| [![Half Dome](docs/examples/half-dome-usgs-topo.jpg)](docs/examples/half-dome-usgs-topo.jpg) | [![Grand Canyon](docs/examples/grand-canyon-imagery.jpg)](docs/examples/grand-canyon-imagery.jpg) |
| Half Dome, Yosemite. Trail overlay, mile marks, waypoints, magnetic north lines. | Bright Angel and South Kaibab, Grand Canyon. 40 ft contours drawn over public-domain imagery. |

| Fully vector map (no base tiles) | OpenTopoMap, metric |
|---|---|
| [![Matterhorn](docs/examples/matterhorn-vector.jpg)](docs/examples/matterhorn-vector.jpg) | [![Tre Cime](docs/examples/tre-cime-opentopomap.jpg)](docs/examples/tre-cime-opentopomap.jpg) |
| Matterhorn. Contours, hillshade and OpenStreetMap data only, so it stays sharp at any zoom. | Tre Cime di Lavaredo, Dolomites. Trails highlighted over the base map. |

| Zoomed in | Trip sheet page |
|---|---|
| [![Detail](docs/examples/grand-canyon-detail.jpg)](docs/examples/grand-canyon-detail.jpg) | [![Trip sheet](docs/examples/half-dome-trip-sheet.jpg)](docs/examples/half-dome-trip-sheet.jpg) |
| Trails, contours, labels and symbols are vectors. | Route stats, elevation profile, waypoint grid references, sun times. |

`python scripts/make_examples.py` regenerates these.

## Run it locally

Windows: double-click `run.bat`. Linux/macOS: `./run.sh`. Or by hand (Python 3.11+):

```
python -m venv .venv
.venv/bin/pip install -r requirements.txt        # Windows: .venv\Scripts\pip
.venv/bin/python run.py                          # Windows: .venv\Scripts\python run.py
```

Open http://localhost:8642. It starts at your location if the browser may share it; otherwise search
for a place. Pick a scale and paper size and press **Make PDF**. Print at **100% / actual size** so
the scale stays true.

## The static site

The repository root is a ready-made website: `index.html` is the landing page and `static/` is the
map maker. Served by any plain file host, the page notices there is no server, starts a web worker
(`static/worker.js`), loads [Pyodide](https://pyodide.org) and runs the engine in `app/` right in
the browser. The first visit downloads about 20 MB, then it is cached.

To publish it with GitHub Pages: **Settings > Pages > Deploy from a branch**, pick your main branch
and the `/ (root)` folder. The site appears at `https://<user>.github.io/<repo>/`.

To try the static site on your own machine:

```
python -m http.server 8000        # from the repository root
# then open http://localhost:8000/
```

What the static site leaves out, and why:

| Not on the static site | Reason |
|---|---|
| Trip planner | An API key cannot be kept private in a web page |
| PNG export | Needs a native PDF rasteriser; the browser already opens the PDF |
| Live contour preview while panning | Contours still appear in the preview and the PDF |
| Shared disk cache | Each visitor's browser cache is used instead |

After adding a module to `app/` or changing `app/config.py`, run `python scripts/build_static.py`
and commit the result; `tests/static_site.py` fails if you forget.

## What goes on the map

- **Base maps**: OpenTopoMap, USGS Topo, USGS aerial imagery, Esri World Imagery, Sentinel-2 cloudless,
  CyclOSM, OpenStreetMap, or a vector map drawn only from contours and OpenStreetMap data.
- **Contours** generated from elevation tiles (any interval, feet or metres) with labelled index
  lines, plus optional hillshade. Drawn automatically when the base map has none.
- **Trails, tracks, streams, springs, fords, peaks, camps, huts, trailheads** from OpenStreetMap,
  with names, and a legend listing only what is on the sheet. The same data is shown on screen
  inside the sheet frame, so what you see is what prints.
- **Scale**: ratio, metric and imperial bar scales, "1 in = / 1 cm =" statement.
- **North**: true / magnetic / grid north diagram with the declination for the trip date (World
  Magnetic Model, computed locally), yearly drift and bearing conversion. Optional magnetic north
  lines across the map for compass work.
- **Grids**: UTM grid with USGS-style labels plus lat/lon ticks, or a lat/lon graticule. The centre is
  given in lat/lon, UTM and USNG/MGRS.
- **Routes and waypoints**: click to draw routes that follow mapped trails, GPX import/export,
  distance marks, numbered waypoints.
- **Multi-page sets** up to 6 x 6 with overlap, "next page" labels and an index page.
- **Trip sheet**: route stats, elevation profiles, waypoint table, sunrise/sunset, forecast, the trip
  plan, and leave-behind details.

### Sharpness

Trails, contours, grids, labels and the margin are vectors and stay sharp at any zoom. The base map
is made of image tiles and is embedded pixel-for-pixel (maps losslessly, photos as high-quality
JPEG). **Base map sharpness** chooses how fine those tiles are:

| Setting | Effect |
|---|---|
| Larger labels | One zoom level coarser: bigger base-map text, a quarter of the tiles |
| Balanced | 150-300 px per printed inch for maps, 250-500 for imagery |
| Sharper / Sharpest | 2x / 4x the detail, 4x / 16x the tiles and file size; text baked into map tiles prints smaller |

Each source has a ceiling (USGS stops at zoom 16) and a per-page tile budget, lower for volunteer-run
servers; MapMaker steps down and says so rather than exceed either. For a map that is sharp without
limit, use the vector base.

## Trip planner (optional)

Put `ANTHROPIC_API_KEY=...` in `.env` (copy `.env.example`) and restart. In the **Trip planner** panel
describe the trip. Claude looks up trails, water, camps and trailheads in OpenStreetMap, routes along
trails, checks elevation and the forecast, optionally researches conditions and permits on the web,
then puts the route, waypoints and map settings on your sheet and writes the plan for the trip sheet.
Each request shows its token use and approximate cost (a simple day hike is around $0.20 with the
default model). `CLAUDE_MODEL` and `CLAUDE_EFFORT` in `.env` change the model.

## Without the browser

```
python -m app.cli "Half Dome, Yosemite" --scale 25000 --base usgs_topo -o halfdome.pdf
python -m bots.telegram_bot                      # needs TELEGRAM_BOT_TOKEN in .env
```

`POST /api/render/sync` with `{"request": {"lat": .., "lon": .., "scale": 24000, ...}}` returns the PDF
directly, which is all a Discord bot or script needs. Field names are in `app/models.py`.

## Being a good neighbour

Every data source below is a free public or volunteer-run service, so MapMaker:

- caps tiles per printed page (lower for volunteer-run servers) and limits parallel requests;
- fetches trail data once per sheet and shares it between the screen and the PDF;
- caches every tile and query: on disk when self-hosted, in the browser cache on the static site;
- sends one place search per second at most.

On the static site each visitor's browser talks to those services directly, the same way any web map
does, so load is spread across visitors rather than concentrated on one server. That is fine at
hobby scale. If a site built on this becomes popular, or you want to charge for it, host your own
tiles instead of leaning on volunteer servers (see below). Please do not use MapMaker to
bulk-download regions.

### Going bigger: your own data

There is a downloadable, offline form of nearly everything MapMaker uses, so a deployment does not
have to depend on anyone else's servers:

- **Base map**: [Protomaps](https://protomaps.com) publishes the whole OpenStreetMap planet as one
  PMTiles file (vector tiles, on the order of 100 GB; regional extracts are far smaller). A
  PMTiles file sits on plain static storage and is read with HTTP range requests, no tile server.
  [OpenFreeMap](https://openfreemap.org) offers the same kind of tiles as a free hosted service.
- **Elevation**: the Mapzen terrain tiles are an open dataset on AWS and can be copied;
  [Mapterhorn](https://mapterhorn.com) publishes newer terrain as PMTiles. In the US, USGS 3DEP
  lidar (1 m) is public domain and far more detailed than what MapMaker draws contours from today.
- **Trails and POIs**: OpenStreetMap extracts from [Geofabrik](https://download.geofabrik.de), and
  official US trail data from the Forest Service and National Park Service.

Using vector tiles would need a vector renderer for the base map, which MapMaker does not have yet;
its "Custom vector" base already draws contours and OpenStreetMap data without any base tiles.

## Data sources

| Data | Source | Terms |
|---|---|---|
| Topo base | OpenTopoMap, CyclOSM, OpenStreetMap | CC-BY-SA / ODbL |
| US topo and imagery | USGS The National Map | Public domain |
| World imagery | Esri World Imagery | Free to view; Esri's terms, not an open licence |
| World imagery (10 m) | Sentinel-2 cloudless by EOX | CC BY-NC-SA 4.0 |
| Elevation | Mapzen Terrain Tiles on AWS (3DEP, SRTM, ...) | Open data |
| Trails, water, POIs | OpenStreetMap via Overpass API | ODbL |
| Place search | Nominatim and Photon | ODbL |
| Trail routing | BRouter (brouter.de) | Open source, free service |
| Forecast | Open-Meteo | CC BY 4.0, free for non-commercial use |
| Declination | NOAA/NCEI World Magnetic Model 2025 | Public domain |

Attribution for whatever is on a sheet is printed in its margin. If you share maps made with Esri or
Sentinel-2 imagery, check their terms first.

## Accuracy

- Maps are drawn in Web Mercator with the scale exact at the sheet's centre latitude. Across one
  page the error is a fraction of a percent; the margin states the latitude.
- OpenStreetMap trails, springs and camps can be missing, wrong or seasonal. In towns, paved
  unnamed walkways and car parks away from trails are left out on purpose. Verify anything
  safety-critical.
- Time estimates use Naismith's rule (5 km/h + 1 h per 600 m of climb) with no allowance for
  breaks, load or conditions.
- WMM2025 is valid through 2029; dates outside that window are flagged.

## Project layout

```
index.html  landing page for the static site
app/        the map engine: tiles, elevation, OSM, routing, renderer (render.py)
            server only: main.py (API), ai.py (planner), cli.py     browser only: web.py
static/     web UI (plain JS + Leaflet, no build step), worker.js and wheels for the static site
bots/       optional Telegram bot
scripts/    build_static.py (static-site manifest), make_examples.py (README images)
tests/      render, planner, UI and static-site tests
docs/       example images
cache/      downloaded tiles and query results (safe to delete; not committed)
output/     generated PDFs and PNGs (not committed)
```

## Tests

```
python tests/render_smoke.py        # renders two real sheets
python tests/planner_offline.py     # planner loop with a scripted stand-in for the API (free)
python tests/ui_e2e.py              # drives the UI in headless Edge/Chrome; start the server first
python tests/static_site.py         # serves the repo as static files and makes a PDF in the browser
```

## Licence

MIT, see `LICENSE`. Bundled third-party files and their licences are listed in `THIRD_PARTY.md`.
Map data is not part of this repository and stays under its sources' terms.
