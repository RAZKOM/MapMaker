"""The few things that differ between ordinary Python and Python running in a browser (Pyodide).

MapMaker's map engine runs in both: behind the FastAPI server when self-hosted, and as
WebAssembly inside the visitor's browser on the static site. Everything platform-specific
lives here so the rest of the code does not have to care.
"""
from __future__ import annotations

import asyncio
import json
import sys
from urllib.parse import urlencode

IS_BROWSER = sys.platform == "emscripten"

# Sent on every request when self-hosted (browsers set their own User-Agent). The volunteer-run
# tile and API servers require an identifying User-Agent; it deliberately holds nothing personal.
USER_AGENT = "HikeMapPrinter/1.0 (self-hosted personal hiking map tool)"


async def run_cpu(fn, *args):
    """Run CPU-heavy work off the event loop: a worker thread natively, inline in the browser."""
    if IS_BROWSER:  # no threads in WebAssembly; yield once so queued messages are not starved
        await asyncio.sleep(0)
        return fn(*args)
    return await asyncio.to_thread(fn, *args)


if IS_BROWSER:

    class HTTPError(Exception):
        pass

    class _Response:
        def __init__(self, status: int, content: bytes, headers: dict):
            self.status_code, self.content, self.headers = status, content, headers

        @property
        def text(self) -> str:
            return self.content.decode("utf-8", "replace")

        def json(self):
            return json.loads(self.content)

        def raise_for_status(self) -> None:
            if self.status_code >= 400:
                raise HTTPError(f"HTTP {self.status_code}")

    class _FetchClient:
        """Just enough of httpx.AsyncClient's surface, implemented with the browser's fetch()."""

        is_closed = False

        async def _request(self, method: str, url: str, params=None, data=None, timeout=30.0) -> _Response:
            import js
            from pyodide.http import pyfetch

            if params:
                url += ("&" if "?" in url else "?") + urlencode(params)
            options: dict = {"method": method}
            if data is not None:
                options["body"] = urlencode(data)
                options["headers"] = {"Content-Type": "application/x-www-form-urlencoded"}
            try:
                options["signal"] = js.AbortSignal.timeout(int(float(timeout or 30.0) * 1000))
                r = await pyfetch(url, **options)
                return _Response(r.status, await r.bytes(), {k.lower(): v for k, v in dict(r.headers).items()})
            except Exception as e:  # network failure, CORS refusal or timeout
                raise HTTPError(str(e)) from e

        async def get(self, url, params=None, timeout=30.0, **_):
            return await self._request("GET", url, params=params, timeout=timeout)

        async def post(self, url, data=None, timeout=100.0, **_):
            return await self._request("POST", url, data=data, timeout=timeout)

        async def aclose(self) -> None:
            pass

    _client = _FetchClient()

    def http() -> _FetchClient:
        return _client

    async def close_http() -> None:
        pass

else:
    import httpx

    HTTPError = httpx.HTTPError
    _client: httpx.AsyncClient | None = None

    def http() -> httpx.AsyncClient:
        global _client
        if _client is None or _client.is_closed:
            _client = httpx.AsyncClient(
                headers={"User-Agent": USER_AGENT, "Accept-Language": "en"},
                timeout=httpx.Timeout(30.0, connect=10.0),
                follow_redirects=True,
                limits=httpx.Limits(max_connections=40, max_keepalive_connections=20),
            )
        return _client

    async def close_http() -> None:
        global _client
        if _client is not None and not _client.is_closed:
            await _client.aclose()
        _client = None
