"""Drive the web UI in a headless Chromium browser over the DevTools protocol.

    python run.py                       (in one terminal)
    python tests/ui_e2e.py [out_dir]    (in another)

Needs Edge or Chrome installed. Costs nothing: it never calls the trip planner.
"""
import json
import os
import pathlib
import sys
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from _browser import Browser, paddle_route  # noqa: E402

BASE = os.getenv("MAPMAKER_URL", "http://127.0.0.1:8642")
OUT = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else pathlib.Path(__file__).parent / "out")
OUT.mkdir(parents=True, exist_ok=True)

b = Browser()
cmd, js, click, wait_for, set_value, problems = b.cmd, b.js, b.click, b.wait_for, b.set_value, b.problems


def shot(name):
    b.shot(OUT / name)


try:
    # A fixed fake position, so the "start where I am" path is exercised (Zion Canyon).
    cmd("Browser.grantPermissions", origin=BASE, permissions=["geolocation"])
    cmd("Emulation.setGeolocationOverride", latitude=37.2594, longitude=-112.9507, accuracy=30)
    cmd("Page.navigate", url=BASE + "/")
    wait_for("document.getElementById('sheet-info').textContent.length > 10", label="initial layout")
    wait_for("/12S/.test(document.getElementById('sheet-info').textContent)", 30, "geolocation centred the sheet")
    print("first run, located:", js("document.getElementById('sheet-info').textContent"))
    print("defaults:", js("['osm_trails','osm_water','osm_pois'].map(i=>document.getElementById(i).checked)"))
    wait_for("document.querySelectorAll('.leaflet-overlay-pane path').length > 10", 150, "trails drawn on screen without printing")
    print("trail paths on screen:", js("document.querySelectorAll('.leaflet-overlay-pane path').length"))
    shot("ui_located.png")

    # search
    js("document.getElementById('search').value='Half Dome, Yosemite'; document.getElementById('search-form').requestSubmit()")
    wait_for("document.querySelectorAll('#search-results li').length > 0 && !document.querySelector('#search-results li').textContent.startsWith('Searching')", label="search results")
    print("top result:", js("document.querySelector('#search-results li').textContent"))
    js("document.querySelector('#search-results li').click()")
    time.sleep(1.5)
    print("title:", js("document.getElementById('title').value"))

    set_value("base", "usgs_imagery")
    time.sleep(1.0)
    print("after imagery:", js("['osm_trails','osm_water','osm_pois','hillshade'].map(i=>document.getElementById(i).checked)"))
    set_value("scale", "50000")

    # draw a route with two clicks, add a waypoint
    js("document.getElementById('mode-route').click()")
    click(800, 520)
    time.sleep(0.6)
    click(905, 455)
    wait_for("document.querySelector('#route-list .meta') && /mi/.test(document.querySelector('#route-list .meta').textContent)", label="route stats")
    print("route:", js("document.querySelector('#route-list .meta').textContent"))
    js("document.getElementById('mode-route').click(); document.getElementById('mode-wp').click()")
    click(905, 455)
    time.sleep(0.4)
    js("document.getElementById('mode-wp').click()")
    print("waypoints:", js("document.querySelectorAll('#wp-list li').length"), "| profile:", js("!document.getElementById('profile-chart').hidden"))
    js("document.getElementById('fit-one').click()")
    time.sleep(2.5)
    print("fit ->", js("document.getElementById('scale').value"))

    click(1100, 300)
    wait_for("document.querySelector('.info-pop')", 40, "point popup")
    print("popup:", (js("(document.querySelector('.info-pop')||{}).innerText") or "").replace("\n", " | "))

    js("document.getElementById('preview').click()")
    wait_for("!document.getElementById('modal').hidden && document.getElementById('modal-img').naturalWidth > 0", 200, "preview")
    print("preview px:", js("[document.getElementById('modal-img').naturalWidth, document.getElementById('modal-img').naturalHeight]"))
    js("document.getElementById('modal-close').click()")

    set_value("trip_sheet", True)
    set_value("detail", "1")
    js("document.getElementById('make-pdf').click()")
    wait_for("/open/.test(document.getElementById('status').innerText) || document.querySelector('#status .err')", 300, "pdf")
    print("pdf:", js("document.getElementById('status').innerText").replace("\n", " | "))
    js("document.getElementById('wx-go').click()")
    wait_for("document.querySelector('#wx table')", 40, "forecast")
    shot("ui_final.png")

    # a route on water: across a lake, with a paddling time and no ascent
    water = paddle_route(b)
    print("paddle route:", water or "MISSING", "| note:", js("(document.querySelector('#route-list .note')||{}).textContent"))
    if not water:
        problems.append("no paddling route was drawn on the lake")
    shot("ui_paddle.png")
    print("PROBLEMS:", json.dumps(problems, indent=1) if problems else "none")
finally:
    b.close()
sys.exit(1 if problems else 0)
