"""Optional Telegram front end: send "/map Mount Whitney 1:24000" and get a PDF back.

Runs on its own (it does not need the web server):

    python -m bots.telegram_bot

Needs TELEGRAM_BOT_TOKEN in .env (create a bot with @BotFather, free). The bot only works for
the chats listed in TELEGRAM_ALLOWED_CHAT_IDS (comma-separated; a group's id covers everyone in
that group). Until that is set it answers every message with the chat's id and nothing else;
once it is set, everyone else is ignored. The bot never uses the Claude API.
"""
from __future__ import annotations

import asyncio
import os
import re

import httpx

from app import dem, geo, magnetic, osm, tiles
from app.cli import make_map
from app.config import LAYERS

TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
ALLOWED = {int(x) for x in os.getenv("TELEGRAM_ALLOWED_CHAT_IDS", "").replace(" ", "").split(",") if x}
API = f"https://api.telegram.org/bot{TOKEN}"

HELP = (
    "Send me a place and I will make a printable hiking map (PDF).\n\n"
    "/map <place> [1:24000] [base=usgs_topo] [pages=2x1] [landscape] [metric] [a4]\n"
    "/sat <place> ...  satellite with contours and trails\n"
    "/where <place>  coordinates, grid reference, elevation, declination\n\n"
    "Bases: " + ", ".join(LAYERS) + "\n"
    "Example: /map Half Dome, Yosemite 1:25000 landscape"
)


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
        elif low == "metric":
            opts["units"] = "metric"
        elif low in ("a4", "a3", "letter", "legal", "tabloid"):
            opts["paper"] = low
        else:
            words.append(tok)
    return " ".join(words).strip(), opts


async def handle(text: str, chat_id: int, send, send_doc) -> None:
    """Process one message. `send(chat_id, text)` and `send_doc(chat_id, name, data, caption)` do the I/O."""
    cmd, _, rest = text.strip().partition(" ")
    cmd = cmd.split("@")[0].lower()
    if not ALLOWED:
        # Not configured yet: tell whoever is setting it up which id to allow, and do nothing else.
        await send(chat_id, f"This bot is not set up yet. Put TELEGRAM_ALLOWED_CHAT_IDS={chat_id} in .env and "
                            "restart it to let this chat use it.")
        return
    if chat_id not in ALLOWED:
        # Strangers get no reply at all; the id is logged in case the owner wants to allow it.
        print(f"ignored a message from chat {chat_id} (not in TELEGRAM_ALLOWED_CHAT_IDS)")
        return
    if cmd in ("/start", "/help"):
        await send(chat_id, HELP)
    elif cmd == "/where":
        hits = await osm.geocode(rest)
        if not hits:
            await send(chat_id, "No match for that place.")
            return
        h = hits[0]
        ele = (await dem.sample_elevations([[h["lon"], h["lat"]]]))[0]
        d = magnetic.declination(h["lat"], h["lon"], ele or 0)
        await send(chat_id, f"{h['name']}\n{geo.fmt_latlon(h['lat'], h['lon'])}\nUTM {geo.utm_string(h['lat'], h['lon'])}\n"
                            f"USNG {geo.usng_string(h['lat'], h['lon'])}\n"
                            f"Elevation {'-' if ele is None else f'{ele:.0f} m / {ele / 0.3048:.0f} ft'}\n"
                            f"Declination {magnetic.fmt_angle(d['declination'])}")
    elif cmd in ("/map", "/sat", "/topo"):
        place, opts = parse_map_args(rest)
        if not place:
            await send(chat_id, "Which place? e.g. /map Mount Whitney 1:24000")
            return
        if cmd == "/sat":
            opts.setdefault("base", "esri_imagery")
        elif cmd == "/topo":
            opts.setdefault("base", "usgs_topo")
        await send(chat_id, f"Drawing {place}... this takes 10-60 seconds.")
        try:
            pdf, warnings, name = await make_map(place, **opts)
        except LookupError as e:
            await send(chat_id, str(e))
            return
        except Exception as e:
            await send(chat_id, f"Could not make that map: {type(e).__name__}: {e}")
            return
        scale = opts.get("scale", 24000)
        caption = f"{name}\n1:{scale:,} - print at 100% / actual size."
        if warnings:
            caption += "\n" + "\n".join("Note: " + w for w in warnings)[:600]
        fname = re.sub(r"[^A-Za-z0-9]+", "-", place).strip("-").lower()[:40] or "map"
        await send_doc(chat_id, f"{fname}-{scale}.pdf", pdf, caption[:1000])
    else:
        await send(chat_id, HELP)


async def main() -> None:
    if not TOKEN:
        raise SystemExit("Set TELEGRAM_BOT_TOKEN in .env first (talk to @BotFather to create a bot).")
    async with httpx.AsyncClient(timeout=httpx.Timeout(70.0, connect=15.0)) as tg:
        async def send(chat_id: int, text: str) -> None:
            await tg.post(f"{API}/sendMessage", json={"chat_id": chat_id, "text": text[:4000]})

        async def send_doc(chat_id: int, name: str, data: bytes, caption: str) -> None:
            await tg.post(f"{API}/sendDocument", data={"chat_id": str(chat_id), "caption": caption},
                          files={"document": (name, data, "application/pdf")}, timeout=180.0)

        print("Telegram bot running. Ctrl+C to stop.")
        offset = 0
        try:
            while True:
                try:
                    r = await tg.get(f"{API}/getUpdates", params={"timeout": 50, "offset": offset})
                    updates = r.json().get("result", [])
                except httpx.HTTPError:
                    await asyncio.sleep(5)
                    continue
                for u in updates:
                    offset = u["update_id"] + 1
                    msg = u.get("message") or {}
                    if msg.get("text"):
                        try:
                            await handle(msg["text"], msg["chat"]["id"], send, send_doc)
                        except Exception as e:  # one bad message must not stop the bot
                            print(f"error handling message: {type(e).__name__}: {e}")
        finally:
            await tiles.close_http()


if __name__ == "__main__":
    asyncio.run(main())
