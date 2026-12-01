"""Prove the static site works with no backend at all.

    python tests/static_site.py [out_dir]

Serves the repository with a plain file server, opens static/ in a headless browser, waits
for the in-browser engine and makes a real PDF. Also checks that static/manifest.json and
static/config.json are up to date with the code.

Set MAPMAKER_SITE=https://example.org to run the same check against a deployed copy.
"""
import base64
import functools
import http.server
import json
import os
import pathlib
import sys
import threading
import time

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

from _browser import Browser, paddle_route  # noqa: E402

OUT = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else pathlib.Path(__file__).parent / "out")
OUT.mkdir(parents=True, exist_ok=True)
PORT = 8651
SITE = os.getenv("MAPMAKER_SITE", f"http://127.0.0.1:{PORT}").rstrip("/")


class Quiet(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *args):
        pass


def check_generated_files() -> list[str]:
    import build_static

    problems = []
    for name, data in build_static.build(download=False).items():
        on_disk = json.loads((ROOT / "static" / name).read_text(encoding="utf-8"))
        if on_disk != data:
            problems.append(f"static/{name} is stale; run scripts/build_static.py")
    return problems


def main() -> int:
    problems = check_generated_files()
    server = http.server.ThreadingHTTPServer(("127.0.0.1", PORT), functools.partial(Quiet, directory=str(ROOT)))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    b = Browser(port=9379)
    try:
        t0 = time.time()
        b.goto(f"{SITE}/static/")
        print("testing", SITE)
        b.wait_for("document.getElementById('base') && document.getElementById('base').options.length > 3", 30, "static config")
        # Fresh profile: deny geolocation so the default location is used.
        if not b.wait_for("document.getElementById('sheet-info').textContent.length > 10", 240, "engine boot + first layout"):
            print("engine banner:", b.js("document.getElementById('engine').textContent"))
        print(f"engine ready and first layout after {time.time() - t0:.0f}s:", b.js("document.getElementById('sheet-info').textContent"))
        print("planner panel:", b.js("document.getElementById('ai-off').textContent")[:70], "| PNG button hidden:", b.js("document.getElementById('make-png').hidden"))

        b.js("document.getElementById('search').value='Half Dome, Yosemite'; document.getElementById('search-form').requestSubmit()")
        b.wait_for("document.querySelectorAll('#search-results li').length > 0 && !document.querySelector('#search-results li').textContent.startsWith('Searching')", 60, "search")
        print("search:", b.js("document.querySelector('#search-results li').textContent")[:60])
        b.js("document.querySelector('#search-results li').click()")
        b.set_value("base", "usgs_topo")
        b.wait_for("document.querySelectorAll('.leaflet-overlay-pane path').length > 10", 180, "trail overlay from in-browser engine")
        print("trail paths on screen:", b.js("document.querySelectorAll('.leaflet-overlay-pane path').length"))

        b.js("document.getElementById('mode-route').click()")
        b.click(800, 520)
        time.sleep(0.6)
        b.click(905, 455)
        b.wait_for("document.querySelector('#route-list .meta') && /mi/.test(document.querySelector('#route-list .meta').textContent)", 90, "routing")
        print("route:", b.js("(document.querySelector('#route-list .meta')||{}).textContent"))
        b.js("document.getElementById('mode-route').click()")
        b.set_value("trip_sheet", True)
        b.shot(OUT / "static_ui.png")

        t1 = time.time()
        b.js("document.getElementById('make-pdf').click()")
        b.wait_for("/open/.test(document.getElementById('status').innerText) || document.querySelector('#status .err')", 420, "pdf")
        print(f"pdf after {time.time() - t1:.0f}s:", b.js("document.getElementById('status').innerText").replace("\n", " | "))
        b64 = b.js("""(async () => {
            const a = document.querySelector('#status a');
            if (!a) return '';
            const buf = new Uint8Array(await (await fetch(a.href)).arrayBuffer());
            let s = ''; for (let i = 0; i < buf.length; i += 32768) s += String.fromCharCode.apply(null, buf.subarray(i, i + 32768));
            return btoa(s);
        })()""")
        pdf = base64.b64decode(b64 or "")
        if pdf[:5] != b"%PDF-":
            problems.append("no PDF came back from the in-browser engine")
        else:
            (OUT / "static_site.pdf").write_bytes(pdf)
            print(f"PDF from the browser engine: {len(pdf) / 1e6:.1f} MB -> {OUT / 'static_site.pdf'}")
        water = paddle_route(b)
        print("paddle route from the in-browser engine:", water or "MISSING")
        if not water:
            problems.append("no paddling route came back from the in-browser engine")
        b.shot(OUT / "static_paddle.png")
        problems += [x for x in b.problems if "/api/config" not in x]  # that 404 is how the page detects static mode
    finally:
        b.close()
        server.shutdown()
    print("PROBLEMS:", json.dumps(problems, indent=1) if problems else "none")
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
