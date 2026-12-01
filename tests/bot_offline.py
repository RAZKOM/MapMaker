"""Exercise the Telegram bot's handlers without Telegram and without spending API credits.

    python tests/bot_offline.py [out_dir]

Messages are fed straight into the handler with a fake Telegram API that records what the bot
would send. /plan runs against a scripted stand-in for Claude; the map data it uses is real.
"""
import asyncio
import json
import pathlib
import sys
from types import SimpleNamespace as NS

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import ai, routing, tiles  # noqa: E402
from bots import telegram_bot as tb  # noqa: E402

OUT = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else pathlib.Path(__file__).parent / "out")
OUT.mkdir(parents=True, exist_ok=True)


class FakeTelegram:
    def __init__(self, files=None):
        self.sent, self.docs, self.edits, self.photos, self.files = [], [], [], [], files or {}

    async def send_photo(self, chat_id, name, data, caption):
        self.photos.append((chat_id, name, data, caption))

    async def send(self, chat_id, text):
        self.sent.append((chat_id, text))
        return len(self.sent)

    async def edit(self, chat_id, message_id, text):
        self.edits.append(text)

    async def send_doc(self, chat_id, name, data, caption):
        self.docs.append((chat_id, name, data, caption))

    async def download(self, file_id):
        return self.files[file_id]


# ---- scripted Claude: geocode -> route -> submit plan -> final text ----------
turn = {"n": 0}


class FakeStream:
    def __init__(self, kwargs):
        self.kwargs = kwargs

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    def _script(self):
        tool = lambda i, name, inp: NS(type="tool_use", id=i, name=name, input=inp)  # noqa: E731
        n, msgs = turn["n"], self.kwargs["messages"]
        if n == 0:
            return [tool("t1", "plan_route", {"name": "Mist Trail", "waypoints": [
                {"lat": 37.7325, "lon": -119.5584}, {"lat": 37.7249, "lon": -119.5331}]})], "tool_use"
        if n == 1:
            res = json.loads(next(b["content"] for b in msgs[-1]["content"] if b["tool_use_id"] == "t1"))
            return [tool("t2", "submit_plan", {"title": "Nevada Fall", "subtitle": "Day hike", "routes": [{"route_id": res["route_id"]}],
                                               "waypoints": [{"lat": 37.7325, "lon": -119.5584, "name": "Happy Isles", "kind": "trailhead"}]})], "tool_use"
        return [NS(type="text", text="# Nevada Fall\n- Start early.\n- Carry water.\n")], "end_turn"

    def __aiter__(self):
        blocks, _ = self._script()

        async def gen():
            for b in blocks:
                yield NS(type="content_block_start", content_block=b)
                if b.type == "text":
                    yield NS(type="content_block_delta", delta=NS(type="text_delta", text=b.text))
        return gen()

    async def get_final_message(self):
        blocks, stop = self._script()
        turn["n"] += 1
        return NS(content=blocks, stop_reason=stop, usage=NS(input_tokens=10, output_tokens=10, cache_read_input_tokens=0,
                                                              cache_creation_input_tokens=0, server_tool_use=None))


class FakeClaude:
    def __init__(self, *a, **k):
        self.beta = NS(messages=NS(stream=lambda **kw: FakeStream(kw)))

    async def close(self):
        pass


async def main() -> int:
    failures = []

    def check(label, ok):
        print(("ok   " if ok else "FAIL ") + label)
        if not ok:
            failures.append(label)

    msg = lambda chat, text=None, **extra: {"chat": {"id": chat}, **({"text": text} if text else {}), **extra}  # noqa: E731

    # access rules
    tb.ALLOWED = {-100}
    api = FakeTelegram()
    await tb.handle(msg(999, "/map Mount Whitney"), api)
    check("stranger gets no reply and no map", not api.sent and not api.docs)
    tb.ALLOWED = set()
    await tb.handle(msg(555, "/map Mount Whitney"), api)
    check("unconfigured bot only reports the chat id", len(api.sent) == 1 and "555" in api.sent[0][1] and not api.docs)
    tb.ALLOWED = {-100}

    # /map
    api = FakeTelegram()
    await tb.handle(msg(-100, "/map@SomeBot Mount Whitney 1:24000 base=usgs_topo"), api)
    check("/map sends a PDF", len(api.docs) == 1 and api.docs[0][2][:5] == b"%PDF-")

    # /styles: one labelled picture of every style
    api = FakeTelegram()
    await tb.handle(msg(-100, "/styles"), api)
    ok = len(api.photos) == 1 and api.photos[0][2][:3] == b"\xff\xd8\xff"
    check("/styles sends a JPEG of every style", ok)
    if ok:
        (OUT / "bot_styles.jpg").write_bytes(api.photos[0][2])
    await tb.handle(msg(-100, "/help"), api)
    check("/help points at /styles and explains the options", "/styles" in api.sent[-1][1] and "landscape" in api.sent[-1][1])

    # GPX upload (as a group would send it: a document with /map in the caption)
    line = (await routing.snap_route([[-119.5584, 37.7325], [-119.5331, 37.7249]], "hiking"))["coords"]
    gpx = routing.build_gpx([{"name": "Morning walk", "coords": line}], [{"name": "Car", "lat": 37.7325, "lon": -119.5584}])
    api = FakeTelegram(files={"f1": gpx.encode()})
    await tb.handle(msg(-100, caption="/map base=usgs_topo", document={"file_id": "f1", "file_name": "walk.gpx", "file_size": len(gpx)}), api)
    check("GPX upload sends a PDF named after the track", len(api.docs) == 1 and api.docs[0][1].startswith("morning-walk"))
    if api.docs:
        (OUT / "bot_gpx.pdf").write_bytes(api.docs[0][2])

    # /plan with scripted Claude
    real_client, real_status = ai.anthropic.AsyncAnthropic, ai.status
    ai.anthropic.AsyncAnthropic = FakeClaude
    ai.status = lambda: {"enabled": True, "model": "scripted", "reason": ""}
    try:
        api = FakeTelegram()
        await tb.handle(msg(-100, "/plan day hike to Nevada Fall"), api)
        texts = [t for _, t in api.sent]
        check("/plan sends the written plan", any("Carry water" in t for t in texts))
        check("plan text is readable in Telegram (no raw markdown)", any("NEVADA FALL" in t and "• Start early." in t for t in texts))
        check("/plan sends a PDF with the route", len(api.docs) == 1 and api.docs[0][2][:5] == b"%PDF-")
        check("/plan showed progress", any("Routing" in e or "drawing" in e for e in api.edits))
        if api.docs:
            (OUT / "bot_plan.pdf").write_bytes(api.docs[0][2])
            print("     caption:", api.docs[0][3].replace("\n", " | "))
        tb.PLANS_PER_DAY = 1
        api = FakeTelegram()
        await tb.handle(msg(-100, "/plan another one"), api)
        check("daily plan cap is enforced", not api.docs and "plans for today" in api.sent[0][1])
    finally:
        ai.anthropic.AsyncAnthropic, ai.status = real_client, real_status
    await tiles.close_http()
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
