# Third-party material in this repository

MapMaker's own code is MIT licensed (see `LICENSE`). A few files from other projects are included
so the app and the static site work without extra downloads. They keep their own licences.

| Path | What | Licence |
|---|---|---|
| `static/vendor/leaflet/` | Leaflet 1.9.4, the on-screen map library | BSD 2-Clause |
| `app/fonts/LiberationSans-*.ttf` | Liberation Sans 2.1.5, the font used in the PDFs | SIL Open Font License 1.1 (`app/fonts/OFL-LICENSE.txt`) |
| `static/wheels/reportlab-*.whl` | ReportLab, the PDF library, for the in-browser engine | BSD |
| `static/wheels/pygeomag-*.whl` | pygeomag, World Magnetic Model calculation, for the in-browser engine | MIT; WMM coefficients are public domain (NOAA/NCEI) |

The static site also loads [Pyodide](https://pyodide.org) (MPL 2.0) from the jsDelivr CDN at run time.

Python dependencies installed from `requirements.txt` are all under permissive licences (MIT, BSD,
Apache 2.0, HPND). There is deliberately no AGPL or GPL dependency, so the project can be used in
closed or commercial settings.

## Map data

No map data is stored in this repository. Maps are assembled at run time from the sources listed in
the README, each under its own terms, and the attribution for whatever is on a sheet is printed in
its margin. The example images in `docs/examples/` use USGS data (public domain), OpenTopoMap
(CC-BY-SA), OpenStreetMap data (ODbL) and Mapzen/AWS terrain tiles (open data).
