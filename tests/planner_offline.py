"""Exercise the planner loop with a scripted stand-in for the Claude API (no key, no cost)."""
import asyncio, json, sys
sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parent.parent))
from types import SimpleNamespace as NS
from app import ai, tiles
from app.models import PlanRequest as PlanBody

calls = {"n": 0, "kwargs": None}

def tool(id_, name, inp): return NS(type="tool_use", id=id_, name=name, input=inp)
def text(t): return NS(type="text", text=t)

class FakeStream:
    def __init__(self, kwargs): self.kwargs = kwargs
    async def __aenter__(self): return self
    async def __aexit__(self, *a): return False
    def _script(self):
        n = calls["n"]; msgs = self.kwargs["messages"]
        if n == 0:
            return [tool("t1", "geocode", {"query": "Happy Isles Trailhead, Yosemite"}),
                    tool("t2", "find_trails", {"lat": 37.7325, "lon": -119.5584, "radius_km": 3}),
                    tool("t3", "find_pois", {"lat": 37.7325, "lon": -119.5584, "radius_km": 3, "kinds": ["water", "camp", "bogus"]})], "tool_use"
        if n == 1:
            return [tool("t4", "plan_route", {"name": "Day 1", "waypoints": [{"lat": 37.7325, "lon": -119.5584}, {"lat": 37.7459, "lon": -119.5332}]}),
                    tool("t5", "get_weather", {"lat": 37.74, "lon": -119.55, "days": 3}),
                    tool("t6", "get_declination", {"lat": 37.74, "lon": -119.55}),
                    tool("t7", "get_elevation", {"points": [{"lat": 37.7459, "lon": -119.5332}]})], "tool_use"
        if n == 2:
            res = json.loads(next(b["content"] for b in msgs[-1]["content"] if b["tool_use_id"] == "t4"))
            return [tool("t8", "submit_plan", {"title": "Half Dome", "subtitle": "Day hike", "routes": [{"route_id": res["route_id"]}, ],
                     "waypoints": [{"lat": 37.7325, "lon": -119.5584, "name": "Happy Isles TH", "kind": "trailhead"}],
                     "map": {"center_lat": 37.74, "center_lon": -119.55, "scale": 25000}})], "tool_use"
        return [text("# Half Dome\n- Start early.\n")], "end_turn"
    def __aiter__(self):
        blocks, _ = self._script()
        async def gen():
            for b in blocks:
                yield NS(type="content_block_start", content_block=b)
                if b.type == "text":
                    yield NS(type="content_block_delta", delta=NS(type="text_delta", text=b.text))
        return gen()
    async def get_final_message(self):
        blocks, stop = self._script(); calls["n"] += 1
        return NS(content=blocks, stop_reason=stop, usage=NS(input_tokens=1000, output_tokens=200, cache_read_input_tokens=0, cache_creation_input_tokens=0, server_tool_use=None))

class FakeClient:
    def __init__(self, *a, **k):
        self.beta = NS(messages=NS(stream=lambda **kw: (calls.__setitem__("kwargs", kw), FakeStream(kw))[1]))
    async def close(self): pass

ai.anthropic.AsyncAnthropic = FakeClient

async def main():
    body = PlanBody(prompt="Day hike up Half Dome", lat=37.74, lon=-119.55, units="imperial", web=True)
    plan = None
    async for ev in ai.plan(body):
        if ev["type"] == "plan":
            plan = ev["plan"]; print("PLAN", plan["title"], len(plan["routes"]), "route(s)", len(plan["routes"][0]["coords"]), "pts", {k: v for k, v in plan["routes"][0]["stats"].items() if k != "profile"})
        elif ev["type"] in ("tool", "status", "error", "done", "session"): print(ev)
        elif ev["type"] == "text": print("TEXT", repr(ev["delta"]))
    kw = calls["kwargs"]
    print("request keys:", sorted(k for k in kw if k != "messages"), "| tools:", [t["name"] for t in kw["tools"]])
    sess = next(iter(ai.SESSIONS.values()))
    print("history roles:", [m["role"] for m in sess["messages"]])
    for m in sess["messages"]:
        if m["role"] == "user" and isinstance(m["content"], list):
            for b in m["content"]:
                print("  result", b["tool_use_id"], "ERR" if b.get("is_error") else "ok", b["content"][:110].replace("\n", " "))
    await tiles.close_http()
asyncio.run(main())
