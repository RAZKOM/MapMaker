# MapMaker

Type a place, get a print-ready hiking map.

MapMaker builds topographic maps for the trail: contours, trails, water, scale bars, a UTM grid and
a true/magnetic north diagram, laid out on the paper size you choose and exported as a PDF.
Everything comes from free, keyless open data.

**Try it now: [map.razkom.com](https://map.razkom.com)**

It runs two ways from the same code:

- **In the browser, with no server**, at [map.razkom.com](https://map.razkom.com). The Python map
  engine runs inside your browser as WebAssembly. Nothing to install, nothing uploaded.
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

| Paddling: routed on the water | Sailing: round the islands |
|---|---|
| [![Lake Travis](docs/examples/lake-travis-paddle.jpg)](docs/examples/lake-travis-paddle.jpg) | [![San Juan Islands](docs/examples/san-juan-sail.jpg)](docs/examples/san-juan-sail.jpg) |
| Lake Travis, Texas. The line follows the reservoir, never the road beside it. | Friday Harbor to Eastsound, San Juan Islands. Marks every nautical mile; the trip sheet lists the courses to steer. |

`python scripts/make_examples.py` regenerates these.

## Run it locally

```
git clone https://github.com/RAZKOM/MapMaker.git
cd MapMaker
```

Then on Windows double-click `run.bat`; on Linux/macOS run `./run.sh`. Or by hand (Python 3.11+):

```
python -m venv .venv
.venv/bin/pip install -r requirements.txt        # Windows: .venv\Scripts\pip
.venv/bin/python run.py                          # Windows: .venv\Scripts\python run.py
```

Open http://localhost:8642. It starts at your location if the browser may share it; otherwise search
for a place. Pick a scale and paper size and press **Make PDF**. Print at **100% / actual size** so
the scale stays true.

### Keep it running

To have the server (and the Telegram bot, if configured) start at login and stay up in the
background on macOS or Linux:

```
scripts/service.sh install      # also: restart, status, logs, uninstall
```

Settings live in `.env` (copy `.env.example`); run `scripts/service.sh restart` after changing them.

- `MAPMAKER_HOST=0.0.0.0` makes it reachable from other devices on your network at
  `http://<computer-name>.local:8642`. Anyone who can reach it can also use the trip planner on
  your API key, so only do this on a network you trust.
- `ANTHROPIC_API_KEY` turns on the trip planner.
- `TELEGRAM_BOT_TOKEN` (from @BotFather) turns on the bot. Message it once and it replies with the
  chat's id; put that in `TELEGRAM_ALLOWED_CHAT_IDS` (a group's id covers everyone in the group).
  From then on it ignores every other chat. Its commands are listed under "Without the browser".
- `MAPMAKER_LOCAL_NAME=map` advertises the computer as `map.local` on your network, so the address
  becomes `http://map.local:8642`.

## How the browser version works

The repository root is itself the website: `index.html` is the landing page and `static/` is the
map maker. When the page finds no server behind it, it starts a web worker (`static/worker.js`),
loads [Pyodide](https://pyodide.org) and runs the engine in `app/` right in the browser. The first
visit downloads about 20 MB, then it is cached.

| Not in the browser version | Reason |
|---|---|
| Trip planner | An API key cannot be kept private in a web page |
| PNG export | Needs a native PDF rasteriser; the browser already opens the PDF |
| Live contour preview while panning | Contours still appear in the preview and the PDF |
| Shared disk cache | Your browser's cache is used instead |

To run the browser version from a clone, serve the folder with any static file server:

```
python -m http.server 8000        # from the repository root, then open http://localhost:8000/
```

If you add a module to `app/` or change `app/config.py`, run `python scripts/build_static.py` and
commit the result; `tests/static_site.py` fails if you forget.

## What goes on the map

- **Base maps**: OpenTopoMap, USGS Topo, USGS aerial imagery, Esri World Imagery, Sentinel-2 cloudless,
  CyclOSM, OpenStreetMap, or a vector map drawn only from contours and OpenStreetMap data.
- **Contours** generated from elevation data (any interval, feet or metres) with labelled index
  lines, plus optional hillshade. Drawn automatically when the base map has none. In the United
  States you can switch the elevation source to **USGS lidar** (3DEP, down to 1 m) for far finer
  contours; it is fetched for just the sheet you are making.
- **Slope angle shading** tints ground of 27 degrees and steeper in four bands, the usual
  avalanche-terrain classes. Best with lidar elevation.
- **Trails, tracks, streams, springs, fords, peaks, camps, huts, trailheads** from OpenStreetMap,
  with names, and a legend listing only what is on the sheet. The same data is shown on screen
  inside the sheet frame, so what you see is what prints.
- **Scale**: ratio, metric and imperial bar scales, "1 in = / 1 cm =" statement.
- **North**: a true-north arrow on the map, and a true / magnetic / grid north diagram with the
  declination for the trip date (World Magnetic Model, computed locally), yearly drift and bearing
  conversion. Optional magnetic north lines across the map for compass work.
- **Grids**: UTM grid with USGS-style labels plus lat/lon ticks, or a lat/lon graticule. The centre is
  given in lat/lon, UTM and USNG/MGRS.
- **Routes and waypoints**: click to draw routes that follow mapped trails, GPX import/export,
  distance marks, numbered waypoints.
- **Routes on water**: set *Routing style* to **Paddle** or **Sail** and the line stays on the water.
  See [On the water](#on-the-water).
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

## On the water

Kayak, canoe, packraft, paddleboard and sailing trips are routed on water, not on the nearest trail
or road. Pick **Paddle** or **Sail** under *Routing style* and click the put-in, the take-out and
anything the line should pass.

- **Rivers and canals** follow the mapped channel (OpenStreetMap waterway centre lines, through
  BRouter's river profile).
- **Lakes, wide rivers and the sea** are crossed over the mapped water surface: OpenStreetMap water
  areas and coastlines are turned into a grid, and the shortest way through it is straightened into
  legs you could steer. *Paddle* keeps a little off the shore, *Sail* keeps well off it. The line
  goes round islands and headlands, and says so when no water connects two points (a dam, a portage).
- **Hazards on the line** are listed for paddling routes: weirs, dams, waterfalls, rapids and locks
  mapped on or beside it, with how far along they are.
- **The trip sheet** gives a time at a still-water pace (4.5 km/h paddling, 5 knots under sail,
  nautical miles for sailing) and, for crossings and passages, a table of legs with true and magnetic
  course, distance and time. The forecast table shows where the wind comes from.

![Courses on the trip sheet](docs/examples/san-juan-courses.jpg)

What it does not know: depth, tides, currents, whether a river has enough water or too much, rapids
that nobody mapped, shipping lanes and local rules. The line is a sketch to check against a chart or a
river guide, and the trip sheet says so. With the trip planner switched on, Claude also looks up
launch sites, the wave forecast, and live river levels from USGS gauges (United States), and searches
for the rest.

## Trip planner (optional)

Put `ANTHROPIC_API_KEY=...` in `.env` (copy `.env.example`) and restart. In the **Trip planner** panel
describe the trip: a hike, or a trip by kayak, canoe or sail ("two days down the San Marcos River",
"a day sail out of Friday Harbor"). Claude looks up trails, water, camps and trailheads in
OpenStreetMap, routes along trails or over water, checks elevation and the forecast, optionally
researches conditions and permits on the web, then puts the route, waypoints and map settings on your
sheet and writes the plan for the trip sheet.
Each request shows its token use and approximate cost (a simple day hike is around $0.20 with the
default model). `CLAUDE_MODEL` and `CLAUDE_EFFORT` in `.env` change the model.

## Without the browser

```
python -m app.cli "Half Dome, Yosemite" --scale 25000 --base usgs_topo --lidar -o halfdome.pdf
python -m app.cli "Half Dome, Yosemite" --styles -o styles.jpg     # every style on one picture
python -m bots.telegram_bot                      # needs TELEGRAM_BOT_TOKEN in .env
```

The Telegram bot answers in a chat or group:

| Send | Get back |
|---|---|
| `/map Half Dome, Yosemite 1:25000 landscape` | The map as a PDF. Options: `base=usgs_topo`, `pages=2x1`, `metric`, `a4`, `lidar`, `slopes` |
| `/sat Enchanted Rock` | Satellite with contours and trails |
| `/styles` or `/styles Enchanted Rock` | One picture of the place in every map style, each labelled with the word to type |
| a `.gpx` file (in a group, put `/map` in the caption) | A map fitted to your track, with a trip sheet |
| `/plan easy 6 mile loop with a waterfall near Asheville` | Claude plans it, then sends the written plan and the map with the route. `/plan` again adjusts it, `/reset` starts over |
| `/plan half-day kayak trip on Lady Bird Lake` | The same for a trip by kayak, canoe or sail: routed on the water, with launches, hazards, wind and river level |
| `/where Ben Nevis` | Coordinates, grid reference, elevation, declination |

Maps are free. `/plan` uses your Claude API key, limited to `TELEGRAM_PLANS_PER_DAY` (default 25) per
chat per day.

`POST /api/render/sync` with `{"request": {"lat": .., "lon": .., "scale": 24000, ...}}` returns the PDF
directly, which is all a Discord bot or script needs. Field names are in `app/models.py`.

## Being a good neighbour

Every data source below is a free public or volunteer-run service, so MapMaker:

- caps tiles per printed page (lower for volunteer-run servers) and limits parallel requests;
- fetches trail data once per sheet and shares it between the screen and the PDF;
- caches every tile and query: on disk when run locally, in the browser cache otherwise;
- sends one place search per second at most.

Please use it for the maps you need, not to bulk-download regions.

## Data sources

| Data | Source | Terms |
|---|---|---|
| Topo base | OpenTopoMap, CyclOSM, OpenStreetMap | CC-BY-SA / ODbL |
| US topo and imagery | USGS The National Map | Public domain |
| World imagery | Esri World Imagery | Free to view; Esri's terms, not an open licence |
| World imagery (10 m) | Sentinel-2 cloudless by EOX | CC BY-NC-SA 4.0 |
| Elevation | Mapzen Terrain Tiles on AWS (3DEP, SRTM, ...) | Open data |
| Lidar elevation (US) | USGS 3DEP elevation service | Public domain |
| Trails, water, POIs | OpenStreetMap via Overpass API | ODbL |
| Place search | Nominatim and Photon | ODbL |
| Trail and river routing | BRouter (brouter.de) | Open source, free service |
| Lake and sea routing | OpenStreetMap water areas and coastlines via Overpass API | ODbL |
| Wave forecast (planner) | Open-Meteo Marine | CC BY 4.0, free for non-commercial use |
| River levels (planner, US) | USGS Water Services | Public domain |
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
  breaks, load or conditions. On water they assume still water: 4.5 km/h paddling, 5 knots sailing.
- Water routes are drawn from mapped water surfaces only. Nothing checks depth, tide, current, river
  level or rapids, and the elevation tiles are not a chart: below-sea-level terrain is flattened
  rather than drawn as depth contours. Carry the proper chart or guide.
- WMM2025 is valid through 2029; dates outside that window are flagged.

## Project layout

```
index.html  landing page for the static site
app/        the map engine: tiles, elevation, OSM, routing on land and water, renderer (render.py)
            server only: main.py (API), ai.py (planner), cli.py     browser only: web.py
static/     web UI (plain JS + Leaflet, no build step), worker.js and wheels for the static site
bots/       optional Telegram bot
scripts/    build_static.py (static-site manifest), make_examples.py (README images)
tests/      render, water routing, planner, bot, UI and static-site tests
docs/       example images
cache/      downloaded tiles and query results (safe to delete; not committed)
output/     generated PDFs and PNGs (not committed)
```

## Tests

```
python tests/render_smoke.py        # renders two real sheets
python tests/water_routing.py       # paddling and sailing routes stay on the water (live map data)
python tests/planner_offline.py     # planner loop with a scripted stand-in for the API (free)
python tests/bot_offline.py         # Telegram bot handlers with a fake Telegram and scripted planner
python tests/ui_e2e.py              # drives the UI in headless Edge/Chrome; start the server first
python tests/static_site.py         # serves the repo as static files and makes a PDF in the browser
                                    # set MAPMAKER_SITE=https://... to test a deployed copy instead
```

## Licence

MIT, see `LICENSE`. Bundled third-party files and their licences are listed in `THIRD_PARTY.md`.
Map data is not part of this repository and stays under its sources' terms.
