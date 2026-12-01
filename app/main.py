"""FastAPI application: JSON API, tile proxy and the static web UI."""
from __future__ import annotations

import asyncio
import datetime as dt
import json
import re
import time
import uuid
from contextlib import asynccontextmanager

from fastapi import FastAPI, File, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import ai, dem, osm, render, routing, service, tiles, weather
from .config import AUX_LAYERS, LAYERS, OUTPUT_DIR, PAPERS, STATIC_DIR
from .models import MapRequest, RouteIn, WaypointIn


@asynccontextmanager
async def lifespan(_app: FastAPI):
    yield
    await tiles.close_http()


app = FastAPI(title="HikeMapPrinter", lifespan=lifespan)

# ----------------------------------------------------------------------- jobs
JOBS: dict[str, dict] = {}
_render_lock = asyncio.Semaphore(2)


def _slug(text: str) -> str:
    s = re.sub(r"[^A-Za-z0-9]+", "-", text or "").strip("-").lower()
    return s[:40] or "map"


def _prune_jobs() -> None:
    cutoff = time.time() - 6 * 3600
    for k in [k for k, v in JOBS.items() if v["created"] < cutoff]:
        JOBS.pop(k, None)


def _png_dpi(req: MapRequest) -> int:
    """300 dpi for ordinary sheets, less for plotter sizes so the image stays manageable."""
    w, h, _ = PAPERS[req.paper]
    return int(min(300, (60e6 / (w * h)) ** 0.5))


class RenderBody(BaseModel):
    request: MapRequest
    format: str = "pdf"  # pdf | png
    preview: bool = False


async def _run_job(job: dict, body: RenderBody) -> None:
    def progress(msg: str) -> None:
        job["message"] = msg

    try:
        async with _render_lock:
            pdf, warnings, meta = await render.render_pdf(body.request, progress, preview=body.preview)
            stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
            name = f"{_slug(meta.get('title') or 'map')}-{body.request.scale}-{stamp}"
            if body.preview or body.format == "png":
                progress("Rasterising...")
                dpi = 110 if body.preview else _png_dpi(body.request)
                data = await asyncio.to_thread(render.pdf_to_png, pdf, dpi)
                ext, mime = "png", "image/png"
                if body.preview:
                    name = f"preview-{job['id']}"
            else:
                data, ext, mime = pdf, "pdf", "application/pdf"
            path = OUTPUT_DIR / f"{name}.{ext}"
            path.write_bytes(data)
            job.update(status="done", message="Done", file=str(path), mime=mime, filename=path.name,
                       warnings=warnings, meta=meta, size=len(data))
    except Exception as e:  # surface the reason to the UI instead of a bare 500
        job.update(status="error", message=f"{type(e).__name__}: {e}")


@app.post("/api/render")
async def start_render(body: RenderBody):
    _prune_jobs()
    job = {"id": uuid.uuid4().hex[:12], "status": "running", "message": "Starting...", "created": time.time()}
    JOBS[job["id"]] = job
    job["task"] = asyncio.create_task(_run_job(job, body))
    return {"job_id": job["id"]}


@app.get("/api/jobs/{job_id}")
async def job_status(job_id: str):
    job = JOBS.get(job_id)
    if not job:
        raise HTTPException(404, "Unknown job")
    return {k: v for k, v in job.items() if k not in ("task", "file")}


@app.get("/api/jobs/{job_id}/file")
async def job_file(job_id: str, download: bool = False):
    job = JOBS.get(job_id)
    if not job or job.get("status") != "done":
        raise HTTPException(404, "File not ready")
    return FileResponse(job["file"], media_type=job["mime"],
                        filename=job["filename"] if download else None,
                        content_disposition_type="attachment" if download else "inline")


@app.post("/api/render/sync")
async def render_sync(body: RenderBody):
    """Blocking variant for scripts and chat bots: returns the file directly."""
    async with _render_lock:
        pdf, warnings, _meta = await render.render_pdf(body.request, preview=body.preview)
    headers = {"X-Map-Warnings": json.dumps(warnings)[:3000]}
    if body.format == "png" or body.preview:
        png = await asyncio.to_thread(render.pdf_to_png, pdf, 110 if body.preview else _png_dpi(body.request))
        return Response(png, media_type="image/png", headers=headers)
    return Response(pdf, media_type="application/pdf", headers=headers)


# ------------------------------------------------------------- map metadata
@app.get("/api/config")
async def config():
    return service.config_payload(ai.status())


@app.post("/api/layout")
async def layout(req: MapRequest):
    return service.layout_payload(req)


@app.get("/api/geocode")
async def geocode(q: str):
    return {"results": await osm.geocode(q)}


@app.get("/api/point")
async def point(lat: float, lon: float):
    return await service.point_payload(lat, lon)


@app.post("/api/sheet-features")
async def sheet_features(req: MapRequest):
    try:
        return await service.sheet_features(req)
    except ValueError as ex:
        raise HTTPException(400, str(ex)) from ex
    except Exception as ex:
        raise HTTPException(502, str(ex)) from ex


@app.get("/api/weather")
async def get_weather(lat: float, lon: float, units: str = "imperial"):
    try:
        return await weather.forecast(lat, lon, units)
    except Exception as ex:
        raise HTTPException(502, f"Forecast unavailable: {ex}") from ex


# ------------------------------------------------------------------ routing
class RouteBody(BaseModel):
    points: list[list[float]]  # [lon, lat]
    profile: str = "hiking"
    snap: bool = True


@app.post("/api/route")
async def route(body: RouteBody):
    try:
        return await service.route_payload(body.points, body.profile, body.snap)
    except ValueError as ex:
        raise HTTPException(400, str(ex)) from ex


class StatsBody(BaseModel):
    coords: list[list[float]]


@app.post("/api/route/stats")
async def route_stats(body: StatsBody):
    return await routing.route_stats(body.coords)


@app.post("/api/gpx/import")
async def gpx_import(file: UploadFile = File(...)):
    data = await file.read()
    if len(data) > 25_000_000:
        raise HTTPException(413, "GPX file too large (25 MB max)")
    try:
        return routing.parse_gpx(data)
    except ValueError as e:
        raise HTTPException(400, str(e)) from e


class GpxBody(BaseModel):
    name: str = "Hiking map"
    routes: list[RouteIn] = Field(default_factory=list)
    waypoints: list[WaypointIn] = Field(default_factory=list)


@app.post("/api/gpx/export")
async def gpx_export(body: GpxBody):
    xml = routing.build_gpx([r.model_dump() for r in body.routes], [w.model_dump() for w in body.waypoints],
                            body.name)
    return Response(xml, media_type="application/gpx+xml",
                    headers={"Content-Disposition": f'attachment; filename="{_slug(body.name)}.gpx"'})


# -------------------------------------------------------------------- tiles
_EMPTY_PNG = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c4890000000d49444154789c6360000002"
    "00000500017a5eab3f0000000049454e44ae426082")


@app.get("/tiles/contours/{z}/{x}/{y}.png")
async def contour_tile(z: int, x: int, y: int, interval_m: float = Query(12.192, gt=0.5, lt=2000),
                       dark: int = 0):
    try:
        png = await dem.contour_tile_png(z, x, y, interval_m, bool(dark))
    except Exception:
        png = _EMPTY_PNG
    return Response(png, media_type="image/png", headers={"Cache-Control": "public, max-age=86400"})


@app.get("/tiles/{layer}/{z}/{x}/{y}")
async def tile_proxy(layer: str, z: int, x: int, y: int):
    """Serves tiles through the local disk cache so browsing and printing share downloads."""
    if layer not in LAYERS and layer not in AUX_LAYERS:
        raise HTTPException(404, "Unknown layer")
    ld = tiles.layer_def(layer)
    if z > ld["maxzoom"] or z < 0:
        raise HTTPException(404, "Zoom out of range")
    data = await tiles.fetch_tile(layer, z, x, y)
    if not data:
        return Response(_EMPTY_PNG, media_type="image/png", headers={"Cache-Control": "max-age=300"})
    mime = "image/png" if data[:4] == b"\x89PNG" else "image/jpeg"
    return Response(data, media_type=mime, headers={"Cache-Control": "public, max-age=604800"})


# ------------------------------------------------------------------ planner
class PlanBody(BaseModel):
    prompt: str
    session_id: str | None = None
    lat: float | None = None
    lon: float | None = None
    bbox: list[float] | None = None  # s, w, n, e of the current view
    units: str = "imperial"
    web: bool = True
    routes: list[RouteIn] = Field(default_factory=list)
    waypoints: list[WaypointIn] = Field(default_factory=list)


@app.post("/api/ai/plan")
async def ai_plan(body: PlanBody):
    if not ai.status()["enabled"]:
        raise HTTPException(503, ai.status()["reason"])

    async def stream():
        async for event in ai.plan(body):
            yield f"data: {json.dumps(event)}\n\n"

    return StreamingResponse(stream(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.get("/api/ai/route/{route_id}")
async def ai_route(route_id: str):
    r = ai.ROUTES.get(route_id)
    if not r:
        raise HTTPException(404, "Unknown route")
    return r


@app.exception_handler(Exception)
async def unhandled(_request, exc: Exception):
    return JSONResponse({"detail": f"{type(exc).__name__}: {exc}"}, status_code=500)


app.mount("/", StaticFiles(directory=STATIC_DIR, html=True), name="static")
