"""Optional Telegram front end.

    /map Mount Whitney 1:24000          a printable map of a place
    /styles                             a picture of every map style
    /plan two-day loop near Half Dome   Claude plans the trip and sends the map with the route on it
    (send a .gpx file)                  a map of your own track, with a trip sheet

Runs on its own (it does not need the web server):

    python -m bots.telegram_bot

Needs TELEGRAM_BOT_TOKEN in .env (create a bot with @BotFather, free). The bot only works for
the chats listed in TELEGRAM_ALLOWED_CHAT_IDS (comma-separated; a group's id covers everyone in
that group). Until that is set it answers every message with the chat's id and nothing else;
once it is set, everyone else is ignored.

Maps cost nothing. /plan uses the Claude API (ANTHROPIC_API_KEY) and is capped per chat per day
by TELEGRAM_PLANS_PER_DAY (default 25).
"""
from __future__ import annotations

import asyncio
import datetime as dt
import os
import re

import httpx

from app import ai, dem, gallery, geo, magnetic, osm, render, routing, service, tiles
from app.cli import make_map
from app.config import LAYERS, PAPERS
from app.models import MapRequest, PlanRequest, RouteIn, WaypointIn

TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
ALLOWED = {int(x) for x in os.getenv("TELEGRAM_ALLOWED_CHAT_IDS", "").replace(" ", "").split(",") if x}
PLANS_PER_DAY = int(os.getenv("TELEGRAM_PLANS_PER_DAY", "25"))
UNITS = "metric" if os.getenv("TELEGRAM_UNITS", "imperial").lower().startswith("m") else "imperial"
API = f"https://api.telegram.org/bot{TOKEN}"
FILE_API = f"https://api.telegram.org/file/bot{TOKEN}"

HELP = (
    "I make printable hiking maps (PDF).\n\n"
    "MAPS\n"
    "/map <place>  a topo map of the place, e.g. /map Half Dome, Yosemite\n"
    "/sat <place>  the same on satellite, with contours and trails\n"
    "/styles  a picture of every map style, so you can pick one\n"
    "/styles <place>  the same, for your place\n\n"
    "TRIPS\n"
    "/plan <what you want to do>  I research trails, water and camps, plan a route and send the map. "
    "Hikes, and kayak, canoe or sailing trips (those are routed on the water). "
    "/plan again adjusts it, /reset starts over\n"
    "Send a .gpx file for a map of your own track (in a group, put /map in the file's caption)\n"
    "/where <place>  coordinates, grid reference, elevation, declination\n\n"
    "OPTIONS  add any of these after the place\n"
    "1:50000  scale (default 1:24000; bigger number = more area, less detail)\n"
    "base=usgs_topo  map style, see /styles\n"
    "landscape  turn the page sideways\n"
    "pages=2x1  several pages (across x down)\n"
    "a4 / letter / tabloid  paper size\n"
    "metric  metres and kilometres\n"
    "slopes  tint steep ground\n"
    "lidar  finest contours (US only)\n\n"
    "Example: /map Half Dome, Yosemite 1:25000 base=usgs_topo landscape"
)

_plan_sessions: dict[int, str] = {}          # chat id -> planner conversation
_plan_counts: dict[tuple[int, str], int] = {}  # (chat id, date) -> plans made
_plan_locks: dict[int, asyncio.Lock] = {}


def parse_map_args(text: str) -> tuple[str, dict]:
    """Split '/map Half Dome 1:50000 base=opentopo pages=2x1 landscape' into (place, options)."""
    opts: dict = {}
    words = []
    for tok in text.split():
        low = tok.lower()
        m = re.fullmatch(r"1:(\d{1,3}(?:,\d{3})+|\d+)", low)
        k = re.fullmatch(r"(\d+(?:\.\d+)?)k", low)
        if m:
            opts["scale"] = int(m.group(1).replace(",", ""))
        elif k:
            opts["scale"] = int(float(k.group(1)) * 1000)
        elif low.startswith("base=") and low[5:] in LAYERS:
            opts["base"] = low[5:]
        elif re.fullmatch(r"pages=[1-6]x[1-6]", low):
            opts["cols"], opts["rows"] = (int(v) for v in low[6:].split("x"))
        elif low in ("landscape", "portrait"):
            opts["orientation"] = low
        elif low in ("metric", "imperial"):
            opts["units"] = low
        elif low in PAPERS:
            opts["paper"] = low
        elif low == "lidar":
            opts["elevation"] = "lidar"
        elif low == "slopes":
            opts["slope_shading"] = True
        else:
            words.append(tok)
    return " ".join(words).strip(), opts


def _file_name(title: str, scale: int) -> str:
    return f"{re.sub(r'[^A-Za-z0-9]+', '-', title).strip('-').lower()[:40] or 'map'}-{scale}.pdf"


def _caption(title: str, scale: int, warnings: list[str]) -> str:
    text = f"{title}\n1:{scale:,} - print at 100% / actual size."
    if warnings:
        text += "\n" + "\n".join("Note: " + w for w in warnings)
    return text[:1000]


def _plain(markdown: str) -> str:
    """Telegram shows messages as plain text here, so turn the plan's markdown into something readable."""
    out = []
    for line in markdown.replace("\r", "").split("\n"):
        stripped = line.strip()
        if stripped.startswith("#"):
            line = stripped.lstrip("#").strip().upper()
        elif stripped[:2] in ("- ", "* "):
            line = line[: len(line) - len(stripped)] + "• " + stripped[2:]
        out.append(re.sub(r"\*\*(.+?)\*\*", r"\1", line).replace("`", ""))
    return "\n".join(out)


def _fits(req: MapRequest, points: list[list[float]]) -> bool:
    """True when every [lon, lat] point lands inside the sheet(s) the request describes, clear of the outer edge."""
    boxes = [p.bbox_ll() for p in render.layout_pages(req)]
    s0, w0, n0, e0 = (min(b[0] for b in boxes), min(b[1] for b in boxes), max(b[2] for b in boxes), max(b[3] for b in boxes))
    my, mx = (n0 - s0) * 0.03, (e0 - w0) * 0.03  # a waypoint on the neat line loses its label
    return all(s0 + my <= lat <= n0 - my and w0 + mx <= lon <= e0 - mx
               and any(s <= lat <= n and w <= lon <= e for s, w, n, e in boxes) for lon, lat in (pt[:2] for pt in points))


async def _sheet_for(points: list[list[float]], opts: dict, **extra) -> MapRequest:
    """A one-page sheet around the given [lon, lat] points, honouring any options the user typed."""
    base = opts.get("base", "opentopo")
    fit = service.fit_sheet(points, opts.get("paper", "letter"))
    fields = {**service.overlay_defaults(base), "units": UNITS, **fit, "base": base, **extra, **opts}
    return MapRequest(**fields)


# ----------------------------------------------------------------- commands
async def cmd_where(rest: str, chat_id: int, api) -> None:
    hits = await osm.geocode(rest)
    if not hits:
        await api.send(chat_id, "No match for that place.")
        return
    h = hits[0]
    ele = (await dem.sample_elevations([[h["lon"], h["lat"]]]))[0]
    d = magnetic.declination(h["lat"], h["lon"], ele or 0)
    await api.send(chat_id, f"{h['name']}\n{geo.fmt_latlon(h['lat'], h['lon'])}\nUTM {geo.utm_string(h['lat'], h['lon'])}\n"
                            f"USNG {geo.usng_string(h['lat'], h['lon'])}\n"
                            f"Elevation {'-' if ele is None else f'{ele:.0f} m / {ele / 0.3048:.0f} ft'}\n"
                            f"Declination {magnetic.fmt_angle(d['declination'])}")


async def cmd_map(cmd: str, rest: str, chat_id: int, api) -> None:
    place, opts = parse_map_args(rest)
    if not place:
        await api.send(chat_id, "Which place? e.g. /map Mount Whitney 1:24000")
        return
    if cmd == "/sat":
        opts.setdefault("base", "esri_imagery")
    elif cmd == "/topo":
        opts.setdefault("base", "usgs_topo")
    opts.setdefault("units", UNITS)
    await api.send(chat_id, f"Drawing {place}... this takes 10-60 seconds.")
    try:
        pdf, warnings, name = await make_map(place, **opts)
    except LookupError as e:
        await api.send(chat_id, str(e))
        return
    scale = opts.get("scale", 24000)
    await api.send_doc(chat_id, _file_name(place, scale), pdf, _caption(name, scale, warnings))


async def cmd_styles(rest: str, chat_id: int, api) -> None:
    """One picture showing the same place in every style, each labelled with the word to type."""
    place, opts = parse_map_args(rest)
    if place:
        hits = await osm.geocode(place)
        if not hits:
            await api.send(chat_id, f"Could not find '{place}'.")
            return
        lat, lon, label = hits[0]["lat"], hits[0]["lon"], hits[0]["name"].split(",")[0]
    else:
        lat, lon, label = 37.7459, -119.5332, "Half Dome, Yosemite"
    await api.send(chat_id, f"Drawing every style for {label}... up to a minute the first time.")
    sheet = await gallery.style_sheet(lat, lon, label, opts.get("units", UNITS))
    where = place or "<place>"
    await api.send_photo(chat_id, "styles.jpg", sheet,
                         f"{label} in every style. To use one: /map {where} base=usgs_topo\n"
                         "'slopes' and 'lidar' can be added to any map. /help lists the other options.")


async def cmd_gpx(data: bytes, filename: str, caption: str, chat_id: int, api) -> None:
    try:
        gpx = routing.parse_gpx(data)
    except ValueError as e:
        await api.send(chat_id, str(e))
        return
    _, opts = parse_map_args(re.sub(r"^/\w+(@\w+)?", "", caption or "").strip())
    points = [c for r in gpx["routes"] for c in r["coords"]] + [[w["lon"], w["lat"]] for w in gpx["waypoints"]]
    title = (gpx["routes"][0]["name"] if gpx["routes"] else "") or os.path.splitext(filename)[0]
    await api.send(chat_id, f"Drawing {title}... this takes 10-60 seconds.")
    req = await _sheet_for(
        points, opts, title=title[:60], trip_sheet=True,
        routes=[RouteIn(name=r["name"][:40], coords=r["coords"]) for r in gpx["routes"][:6]],
        waypoints=[WaypointIn(name=w["name"][:40], lat=w["lat"], lon=w["lon"], note=w.get("note", "")[:200])
                   for w in gpx["waypoints"][:40]])
    pdf, warnings, _ = await render.render_pdf(req)
    await api.send_doc(chat_id, _file_name(title, req.scale), pdf, _caption(title, req.scale, warnings))


async def cmd_plan(rest: str, chat_id: int, api) -> None:
    if not rest:
        await api.send(chat_id, "Tell me the trip, e.g. /plan easy 6 mile loop with a waterfall near Asheville, this Saturday\n"
                                "or /plan half-day kayak trip on Lady Bird Lake in Austin")
        return
    if not ai.status()["enabled"]:
        await api.send(chat_id, "Planning is switched off: there is no ANTHROPIC_API_KEY in .env on the computer running me.")
        return
    today = (chat_id, dt.date.today().isoformat())
    if _plan_counts.get(today, 0) >= PLANS_PER_DAY:
        await api.send(chat_id, f"This chat has used its {PLANS_PER_DAY} plans for today. /map still works.")
        return
    lock = _plan_locks.setdefault(chat_id, asyncio.Lock())
    if lock.locked():
        await api.send(chat_id, "Still working on the previous plan for this chat. One at a time.")
        return
    async with lock:
        _plan_counts[today] = _plan_counts.get(today, 0) + 1
        status_id = await api.send(chat_id, "Planning... this usually takes 1-3 minutes.")
        body = PlanRequest(prompt=rest, session_id=_plan_sessions.get(chat_id), units=UNITS, web=True)
        plan, text, error, last_edit = None, "", None, 0.0
        async for ev in ai.plan(body):
            if ev["type"] == "session":
                _plan_sessions[chat_id] = ev["session_id"]
            elif ev["type"] == "tool":
                text = ""  # anything said before a tool call was working notes, not the plan
                now = asyncio.get_running_loop().time()
                if status_id and now - last_edit > 4:  # keep well inside Telegram's edit rate limit
                    last_edit = now
                    await api.edit(chat_id, status_id, f"Planning... {ev['text']}")
            elif ev["type"] == "text":
                text += ev["delta"]
            elif ev["type"] == "plan":
                plan = ev["plan"]
            elif ev["type"] == "error":
                error = ev["message"]
        if error:
            await api.send(chat_id, f"The planner stopped: {error}")
            return
        text = text.strip()
        if text:
            readable = _plain(text)
            for i in range(0, len(readable), 3900):
                await api.send(chat_id, readable[i:i + 3900])
        if not plan:
            if not text:
                await api.send(chat_id, "The planner finished without a plan. Try describing the trip differently.")
            return
        routes = [RouteIn(name=r["name"][:40], coords=r["coords"], mode=r.get("mode", "foot"))
                  for r in plan["routes"] if len(r["coords"]) >= 2]
        waypoints = [WaypointIn(**w) for w in plan["waypoints"]]
        points = [c for r in routes for c in r.coords] + [[w.lon, w.lat] for w in waypoints]
        if not points:
            return
        if status_id:
            await api.edit(chat_id, status_id, "Planning... drawing the map.")
        req = await _sheet_for(points, {}, title=plan["title"][:60], subtitle=plan.get("subtitle", "")[:80],
                               routes=routes, waypoints=waypoints, trip_sheet=True, plan_text=text)
        m = plan.get("map") or {}
        if m.get("scale") and m.get("center_lat") is not None:
            # Use the sheet the planner chose (its write-up refers to it), as long as everything is on it.
            try:
                chosen = req.model_copy(update={
                    "lat": m["center_lat"], "lon": m["center_lon"], "scale": int(m["scale"]),
                    "orientation": m.get("orientation") or req.orientation,
                    "cols": min(3, max(1, m.get("cols") or 1)), "rows": min(3, max(1, m.get("rows") or 1))})
                chosen = MapRequest(**chosen.model_dump())  # re-validate the planner's numbers
                if _fits(chosen, points):
                    req = chosen
            except ValueError:
                pass
        pdf, warnings, _ = await render.render_pdf(req)
        await api.send_doc(chat_id, _file_name(plan["title"], req.scale), pdf, _caption(plan["title"], req.scale, warnings))


async def handle(message: dict, api) -> None:
    """Process one Telegram message. `api` does the I/O (see TelegramAPI); tests pass a fake."""
    chat_id = message["chat"]["id"]
    text = (message.get("text") or message.get("caption") or "").strip()
    doc = message.get("document") or {}
    is_gpx = str(doc.get("file_name", "")).lower().endswith(".gpx")
    if not text and not is_gpx:
        return
    if not ALLOWED:
        # Not configured yet: tell whoever is setting it up which id to allow, and do nothing else.
        await api.send(chat_id, f"This bot is not set up yet. Put TELEGRAM_ALLOWED_CHAT_IDS={chat_id} in .env and "
                                "restart it to let this chat use it.")
        return
    if chat_id not in ALLOWED:
        # Strangers get no reply at all; the id is logged in case the owner wants to allow it.
        print(f"ignored a message from chat {chat_id} (not in TELEGRAM_ALLOWED_CHAT_IDS)")
        return
    cmd, _, rest = text.partition(" ")
    cmd, rest = cmd.split("@")[0].lower(), rest.strip()
    try:
        if is_gpx:
            if doc.get("file_size", 0) > 15_000_000:
                await api.send(chat_id, "That GPX file is too large (15 MB max).")
                return
            await cmd_gpx(await api.download(doc["file_id"]), doc["file_name"], text, chat_id, api)
        elif cmd in ("/start", "/help"):
            await api.send(chat_id, HELP)
        elif cmd == "/styles":
            await cmd_styles(rest, chat_id, api)
        elif cmd == "/where":
            await cmd_where(rest, chat_id, api)
        elif cmd in ("/map", "/sat", "/topo"):
            await cmd_map(cmd, rest, chat_id, api)
        elif cmd == "/plan":
            await cmd_plan(rest, chat_id, api)
        elif cmd == "/reset":
            _plan_sessions.pop(chat_id, None)
            await api.send(chat_id, "Started a fresh planning conversation.")
        elif cmd.startswith("/"):
            await api.send(chat_id, HELP)
    except Exception as e:  # tell the chat what went wrong instead of going quiet
        await api.send(chat_id, f"That did not work: {type(e).__name__}: {e}"[:900])


class TelegramAPI:
    def __init__(self, client: httpx.AsyncClient):
        self.http = client

    async def send(self, chat_id: int, text: str) -> int | None:
        r = await self.http.post(f"{API}/sendMessage", json={"chat_id": chat_id, "text": text[:4000],
                                                             "disable_web_page_preview": True})
        return (r.json().get("result") or {}).get("message_id")

    async def edit(self, chat_id: int, message_id: int, text: str) -> None:
        await self.http.post(f"{API}/editMessageText", json={"chat_id": chat_id, "message_id": message_id,
                                                             "text": text[:4000]})

    async def send_doc(self, chat_id: int, name: str, data: bytes, caption: str) -> None:
        await self.http.post(f"{API}/sendDocument", data={"chat_id": str(chat_id), "caption": caption},
                             files={"document": (name, data, "application/pdf")}, timeout=240.0)

    async def send_photo(self, chat_id: int, name: str, data: bytes, caption: str) -> None:
        await self.http.post(f"{API}/sendPhoto", data={"chat_id": str(chat_id), "caption": caption[:1000]},
                             files={"photo": (name, data, "image/jpeg")}, timeout=240.0)

    async def download(self, file_id: str) -> bytes:
        info = (await self.http.get(f"{API}/getFile", params={"file_id": file_id})).json()
        r = await self.http.get(f"{FILE_API}/{info['result']['file_path']}", timeout=120.0)
        r.raise_for_status()
        return r.content


async def main() -> None:
    if not TOKEN:
        raise SystemExit("Set TELEGRAM_BOT_TOKEN in .env first (talk to @BotFather to create a bot).")
    busy = asyncio.Semaphore(3)  # a slow plan must not hold up everyone else's maps
    tasks: set[asyncio.Task] = set()

    async with httpx.AsyncClient(timeout=httpx.Timeout(70.0, connect=15.0)) as client:
        api = TelegramAPI(client)

        async def run(message: dict) -> None:
            async with busy:
                try:
                    await handle(message, api)
                except Exception as e:  # one bad message must not stop the bot
                    print(f"error handling message: {type(e).__name__}: {e}")

        print(f"Telegram bot running for {len(ALLOWED)} chat(s). Ctrl+C to stop.")
        offset = 0
        try:
            while True:
                try:
                    r = await client.get(f"{API}/getUpdates", params={"timeout": 50, "offset": offset})
                    updates = r.json().get("result", [])
                except (httpx.HTTPError, ValueError):
                    await asyncio.sleep(5)
                    continue
                for u in updates:
                    offset = u["update_id"] + 1
                    if u.get("message"):
                        task = asyncio.create_task(run(u["message"]))
                        tasks.add(task)
                        task.add_done_callback(tasks.discard)
        finally:
            await tiles.close_http()


if __name__ == "__main__":
    asyncio.run(main())
