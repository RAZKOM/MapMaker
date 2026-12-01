"""Tiny DevTools-protocol driver for the browser tests (headless Edge or Chrome, no extra packages)."""
from __future__ import annotations

import base64
import itertools
import json
import os
import pathlib
import shutil
import subprocess
import tempfile
import time
import urllib.request

from websockets.sync.client import connect


def find_browser() -> str:
    candidates = [
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    ] + [shutil.which(n) or "" for n in ("google-chrome", "chromium", "chromium-browser", "msedge")]
    for c in candidates:
        if c and os.path.exists(c):
            return c
    raise SystemExit("No Edge/Chrome found.")


class Browser:
    def __init__(self, port: int = 9377, size: str = "1440,950"):
        self.problems: list[str] = []
        self.profile = tempfile.mkdtemp(prefix="mapmaker-test-")
        self.proc = subprocess.Popen(
            [find_browser(), "--headless=new", "--disable-gpu", "--no-first-run", f"--remote-debugging-port={port}",
             f"--user-data-dir={self.profile}", f"--window-size={size}",
             *os.getenv("MAPMAKER_BROWSER_ARGS", "").split(), "about:blank"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(80):
            try:
                tabs = json.load(urllib.request.urlopen(f"http://127.0.0.1:{port}/json"))
                break
            except Exception:
                time.sleep(0.25)
        else:
            raise SystemExit("browser did not start")
        self.ws = connect(next(t for t in tabs if t["type"] == "page")["webSocketDebuggerUrl"], max_size=None)
        self.ids = itertools.count(1)
        for domain in ("Runtime", "Page", "Log"):
            self.cmd(f"{domain}.enable")

    def cmd(self, method: str, **params):
        i = next(self.ids)
        self.ws.send(json.dumps({"id": i, "method": method, "params": params}))
        while True:
            m = json.loads(self.ws.recv())
            if m.get("id") == i:
                if "error" in m:
                    raise RuntimeError(m["error"])
                return m.get("result", {})
            if m.get("method") == "Runtime.exceptionThrown":
                d = m["params"]["exceptionDetails"]
                self.problems.append("EXCEPTION " + d.get("text", "") + " "
                                     + str(d.get("exception", {}).get("description", ""))[:300])
            elif m.get("method") == "Runtime.consoleAPICalled" and m["params"]["type"] == "error":
                self.problems.append("CONSOLE " + " ".join(
                    str(a.get("value", a.get("description", ""))) for a in m["params"]["args"])[:300])
            elif m.get("method") == "Log.entryAdded" and m["params"]["entry"]["level"] == "error":
                e = m["params"]["entry"]
                self.problems.append("LOG " + e["text"][:200] + " " + e.get("url", "")[-90:])

    def js(self, expr: str):
        r = self.cmd("Runtime.evaluate", expression=expr, awaitPromise=True, returnByValue=True)
        if "exceptionDetails" in r:
            raise RuntimeError(r["exceptionDetails"])
        return r["result"].get("value")

    def goto(self, url: str) -> None:
        self.cmd("Page.navigate", url=url)

    def shot(self, path: pathlib.Path) -> None:
        path.write_bytes(base64.b64decode(self.cmd("Page.captureScreenshot", format="png")["data"]))

    def click(self, x: float, y: float) -> None:
        for t in ("mousePressed", "mouseReleased"):
            self.cmd("Input.dispatchMouseEvent", type=t, x=x, y=y, button="left", clickCount=1)

    def wait_for(self, expr: str, timeout: float = 90, label: str = "") -> bool:
        t0 = time.time()
        while time.time() - t0 < timeout:
            if self.js(f"!!({expr})"):
                return True
            time.sleep(0.4)
        self.problems.append(f"TIMEOUT waiting for {label or expr}")
        return False

    def set_value(self, el_id: str, value) -> None:
        self.js(f"(() => {{ const e = document.getElementById('{el_id}'); "
                f"if (e.type === 'checkbox') e.checked = {json.dumps(value)}; else e.value = {json.dumps(value)}; "
                "e.dispatchEvent(new Event('change')); })()")

    def close(self) -> None:
        self.proc.terminate()
        shutil.rmtree(self.profile, ignore_errors=True)


def paddle_route(b: "Browser", timeout: float = 420) -> str:
    """Draw a two-point paddling route in the middle of Lake Tahoe; returns its summary line ('' on failure)."""
    b.js("document.getElementById('search').value='Lake Tahoe'; document.getElementById('search-form').requestSubmit()")
    b.wait_for("document.querySelectorAll('#search-results li').length > 0 && "
               "!document.querySelector('#search-results li').textContent.startsWith('Searching')", 60, "lake search")
    b.js("document.querySelector('#search-results li').click()")
    time.sleep(2.0)
    b.set_value("profile", "paddle")
    b.js("document.getElementById('mode-route').click()")
    cx, cy = b.js("(() => { const r = document.getElementById('map').getBoundingClientRect(); "
                  "return [Math.round(r.left + r.width / 2), Math.round(r.top + r.height / 2)]; })()")
    b.click(cx, cy)
    time.sleep(0.6)
    b.click(cx + 70, cy - 50)
    found = "[...document.querySelectorAll('#route-list .meta')].find((m) => /paddling/.test(m.textContent))"
    b.wait_for(f"!!{found}", timeout, "water route")
    summary = b.js(f"({found} || {{}}).textContent") or ""
    note = b.js(f"(({found} || document.body).parentElement.querySelector('.note') || {{}}).textContent") or ""
    b.js("document.getElementById('mode-route').click()")
    return "" if "straight" in note else summary  # straight lines mean the router found no water
