/* MapMaker web UI. Plain JS + Leaflet, no build step. */
(() => {
  "use strict";
  const $ = (id) => document.getElementById(id);
  const FT = 0.3048, MILE = 1609.344;
  const STORE_KEY = "mapmaker.v1";
  const SETTINGS = ["scale", "paper", "orientation", "cols", "rows", "base", "osm_trails", "osm_water", "osm_pois",
    "waymarked", "hillshade", "slope_shading", "north_arrow", "mag_lines", "elevation", "contours", "contour_interval", "grid", "units", "title", "subtitle",
    "notes", "date", "detail", "trip_sheet", "overview", "snap", "profile", "ai-web"];

  const S = {
    cfg: null, lat: 37.7456, lon: -119.5936, layout: null,
    routes: [], waypoints: [], active: null, selected: null, mode: "none",
    planText: "", aiSession: null, autoTitle: true, routeSeq: 0, uid: 1,
    staticMode: false,  // true on the static site: the engine runs in this browser, not on a server
  };
  let map, baseLayer, contourLayer, wayLayer, frameGroup, centerMarker, osmGroup, routeGroup, wpGroup;

  // ------------------------------------------------------------ helpers
  const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const imperial = () => $("units").value === "imperial";
  const fmtDist = (m, mode) => m == null ? "-" : mode === "sail" ? `${(m / 1852).toFixed(1)} nm` : imperial() ? `${(m / MILE).toFixed(1)} mi` : `${(m / 1000).toFixed(1)} km`;
  const onWater = (r) => r.mode === "paddle" || r.mode === "sail";
  const fmtEle = (m) => m == null ? "-" : imperial() ? `${Math.round(m / FT).toLocaleString()} ft` : `${Math.round(m).toLocaleString()} m`;
  const fmtHours = (h) => { if (h == null) return "-"; const m = Math.round(h * 60); return `${Math.floor(m / 60)} h ${String(m % 60).padStart(2, "0")} min`; };
  const fmtAngle = (d) => Math.abs(d) < 0.05 ? "0.0°" : `${Math.abs(d).toFixed(1)}° ${d > 0 ? "E" : "W"}`;
  const debounce = (fn, ms) => { let t; return (...a) => { clearTimeout(t); t = setTimeout(() => fn(...a), ms); }; };
  const val = (id) => { const el = $(id); return el.type === "checkbox" ? el.checked : el.value; };

  // On the static site the Python engine runs in a web worker (see worker.js) and answers the
  // same /api/... paths the server would.
  const Engine = {
    worker: null, seq: 0, pending: new Map(),
    start() {
      this.worker = new Worker("worker.js");
      const bar = $("engine");
      this.worker.onmessage = (e) => {
        const m = e.data;
        if (m.type === "boot") { bar.hidden = false; bar.className = "engine"; bar.textContent = m.text; }
        else if (m.type === "ready") { bar.hidden = true; }
        else if (m.type === "fatal") {
          bar.hidden = false; bar.className = "engine err";
          bar.textContent = `The in-browser map engine could not start (${m.text}). Try a current Chrome, Edge or Firefox, or run MapMaker locally.`;
        } else if (m.type === "progress") { const p = this.pending.get(m.id); if (p && p.onProgress) p.onProgress(m.text); }
        else if (m.type === "result") {
          const p = this.pending.get(m.id);
          this.pending.delete(m.id);
          if (p) (m.error ? p.reject(new Error(m.error)) : p.resolve(m));
        }
      };
    },
    call(path, body, onProgress) {
      const id = ++this.seq;
      return new Promise((resolve, reject) => {
        this.pending.set(id, { resolve, reject, onProgress });
        this.worker.postMessage({ id, path, body: body === undefined ? null : JSON.stringify(body) });
      });
    },
  };

  async function api(path, opts = {}) {
    if (S.staticMode) {
      let body = opts.json;
      if (opts.body instanceof FormData) body = { text: await opts.body.get("file").text() };
      const r = await Engine.call(path, body);
      return { ok: true, json: async () => r.json, blob: async () => new Blob([r.data]) };
    }
    const init = { ...opts };
    if (opts.json !== undefined) {
      init.method = "POST";
      init.headers = { "Content-Type": "application/json" };
      init.body = JSON.stringify(opts.json);
    }
    const res = await fetch(path, init);
    if (!res.ok) {
      let detail = res.statusText;
      try { const j = await res.json(); detail = typeof j.detail === "string" ? j.detail : JSON.stringify(j.detail); } catch { /* not json */ }
      throw new Error(detail);
    }
    return res;
  }
  const getJSON = async (path, opts) => (await api(path, opts)).json();

  function status(html, kind = "") {
    $("status").innerHTML = html ? `<div class="msg ${kind}">${kind === "busy" ? '<span class="spin"></span>' : ""}<div>${html}</div></div>` : "";
  }

  function haversine(lat1, lon1, lat2, lon2) {
    const r = Math.PI / 180, dp = (lat2 - lat1) * r, dl = (lon2 - lon1) * r;
    const a = Math.sin(dp / 2) ** 2 + Math.cos(lat1 * r) * Math.cos(lat2 * r) * Math.sin(dl / 2) ** 2;
    return 2 * 6371008.8 * Math.asin(Math.sqrt(a));
  }

  // -------------------------------------------------------- persistence
  const save = debounce(() => {
    const data = {
      lat: S.lat, lon: S.lon, autoTitle: S.autoTitle, planText: S.planText, settings: {},
      routes: S.routes.map((r) => ({ name: r.name, color: r.color, points: r.points, coords: r.coords, stats: r.stats, note: r.note, mode: r.mode || "foot" })),
      waypoints: S.waypoints.map((w) => ({ name: w.name, lat: w.lat, lon: w.lon, kind: w.kind, note: w.note })),
      view: map ? { c: [map.getCenter().lat, map.getCenter().lng], z: map.getZoom() } : null,
    };
    SETTINGS.forEach((id) => { data.settings[id] = val(id); });
    try { localStorage.setItem(STORE_KEY, JSON.stringify(data)); }
    catch { try { data.routes.forEach((r) => { r.stats = null; }); localStorage.setItem(STORE_KEY, JSON.stringify(data)); } catch { /* storage full */ } }
  }, 400);

  function restore() {
    let data;
    try { data = JSON.parse(localStorage.getItem(STORE_KEY) || "null"); } catch { data = null; }
    if (!data) return null;
    if (Number.isFinite(data.lat) && Number.isFinite(data.lon)) { S.lat = data.lat; S.lon = data.lon; }
    S.autoTitle = data.autoTitle !== false;
    S.planText = data.planText || "";
    for (const [id, v] of Object.entries(data.settings || {})) {
      const el = $(id);
      if (!el || id === "contour_interval") continue;
      if (el.type === "checkbox") el.checked = !!v;
      else if (el.tagName !== "SELECT" || [...el.options].some((o) => o.value === String(v))) el.value = v;
    }
    fillIntervals();
    if (data.settings && data.settings.contour_interval != null) {
      const el = $("contour_interval");
      if ([...el.options].some((o) => o.value === String(data.settings.contour_interval))) el.value = data.settings.contour_interval;
    }
    (data.routes || []).forEach((r) => S.routes.push({ id: S.uid++, name: r.name, color: r.color, points: r.points || [], coords: r.coords || [], stats: r.stats || null, note: r.note || null, mode: r.mode || "foot" }));
    (data.waypoints || []).forEach((w) => S.waypoints.push({ id: S.uid++, ...w }));
    return data.view;
  }

  // ------------------------------------------------------------- request
  function buildRequest(full = true) {
    const ci = $("contour_interval").value;
    return {
      lat: S.lat, lon: S.lon, scale: +$("scale").value, paper: $("paper").value, orientation: $("orientation").value,
      cols: Math.min(6, Math.max(1, +$("cols").value || 1)), rows: Math.min(6, Math.max(1, +$("rows").value || 1)),
      detail: +$("detail").value, base: $("base").value, units: $("units").value,
      contours: $("contours").value, contour_interval: ci ? +ci : null, hillshade: val("hillshade"),
      osm_trails: val("osm_trails"), osm_water: val("osm_water"), osm_pois: val("osm_pois"), waymarked: val("waymarked"),
      grid: $("grid").value, north_arrow: val("north_arrow"), mag_lines: val("mag_lines"),
      elevation: $("elevation").value, slope_shading: val("slope_shading"), title: $("title").value.trim(), subtitle: $("subtitle").value.trim(),
      notes: $("notes").value.trim(), date: $("date").value || null, overview: val("overview"), trip_sheet: val("trip_sheet"),
      forecast: true, plan_text: full ? S.planText : "",
      routes: full ? S.routes.filter((r) => r.coords.length >= 2).map((r) => ({ name: r.name, color: r.color, coords: r.coords, mode: r.mode || "foot" })) : [],
      waypoints: full ? S.waypoints.map((w) => ({ name: w.name, lat: w.lat, lon: w.lon, kind: w.kind || "other", note: w.note || "" })) : [],
    };
  }

  // -------------------------------------------------------------- layers
  const layerInfo = (id) => S.cfg.layers.find((l) => l.id === id);

  function setBaseLayer() {
    const info = layerInfo($("base").value);
    if (baseLayer) map.removeLayer(baseLayer);
    baseLayer = null;
    if (info.has_tiles) {
      // Self-hosted: tiles come through the server's disk cache. Static site: straight from the source.
      baseLayer = L.tileLayer(S.staticMode ? info.url : `/tiles/${info.id}/{z}/{x}/{y}`, {
        subdomains: info.subdomains || "abc",
        maxNativeZoom: info.maxzoom, maxZoom: 19, attribution: esc(info.attribution), crossOrigin: true,
      }).addTo(map);
      baseLayer.bringToBack();
    }
  }

  function baseDefaults() {
    // Sensible overlay defaults for each kind of base map; the user can still change them.
    const info = layerInfo($("base").value);
    const bare = !info.has_tiles;
    $("osm_trails").checked = true;  // always highlight trails: it is a hiking map
    $("osm_pois").checked = !info.trails;
    $("osm_water").checked = info.dark || bare;
    $("hillshade").checked = bare;
    $("contours").value = "auto";
  }

  function refreshOverlays() {
    if (contourLayer) { map.removeLayer(contourLayer); contourLayer = null; }
    if (wayLayer) { map.removeLayer(wayLayer); wayLayer = null; }
    const info = layerInfo($("base").value);
    if (S.layout && S.layout.contours_drawn && !S.staticMode) {
      const iv = (+$("contour_interval").value || S.layout.contour_interval_auto) * (imperial() ? FT : 1);
      contourLayer = L.tileLayer(`/tiles/contours/{z}/{x}/{y}.png?interval_m=${iv.toFixed(3)}&dark=${info.dark ? 1 : 0}`,
        { minZoom: 11, maxZoom: 19, maxNativeZoom: 15, opacity: 0.9 }).addTo(map);
    }
    if (val("waymarked")) wayLayer = L.tileLayer(S.staticMode ? "https://tile.waymarkedtrails.org/hiking/{z}/{x}/{y}.png" : "/tiles/waymarked/{z}/{x}/{y}", { maxNativeZoom: 17, maxZoom: 19, opacity: 0.85 }).addTo(map);
  }

  // --------------------------------------------------------------- layout
  const updateLayout = debounce(async () => {
    try {
      S.layout = await getJSON("/api/layout", { json: buildRequest(false) });
    } catch (e) { status(`Layout failed: ${esc(e.message)}`, "err"); return; }
    frameGroup.clearLayers();
    for (const p of S.layout.pages) {
      const [s, w, n, e] = p.bbox;
      const rect = L.rectangle([[s, w], [n, e]], { color: "#c00000", weight: 2, fillColor: "#ffcc00", fillOpacity: 0.04, interactive: false });
      frameGroup.addLayer(rect);
      if (p.label) rect.bindTooltip(p.label, { permanent: true, direction: "center", className: "frame-label" });
    }
    centerMarker.setLatLng([S.lat, S.lon]);
    const [fw, fh] = S.layout.frame_in, [gw, gh] = S.layout.ground_m;
    const cover = imperial() ? `${(gw / MILE).toFixed(1)} × ${(gh / MILE).toFixed(1)} mi` : `${(gw / 1000).toFixed(1)} × ${(gh / 1000).toFixed(1)} km`;
    const d = S.layout.declination;
    $("sheet-info").innerHTML = `Each page: <b>${fw} × ${fh} in</b> of map covering <b>${cover}</b> · ${S.layout.page_count} page${S.layout.page_count > 1 ? "s" : ""}`
      + `<br>Declination <b>${fmtAngle(d.declination)}</b> · UTM ${esc(S.layout.utm)}`;
    refreshOverlays();
    loadOsmOverlay();
    save();
  }, 140);

  function setCenter(lat, lon, pan = false) {
    S.lat = Math.max(-84, Math.min(84, lat));
    S.lon = ((lon + 180) % 360 + 360) % 360 - 180;
    if (pan) map.panTo([S.lat, S.lon]);
    updateLayout();
  }

  // ---------------------------------------------------------- OSM overlay
  const OSM_STYLE = {
    trail: { color: "#c80a0a", weight: 2, dashArray: "6 4" }, track: { color: "#7a4a14", weight: 2, dashArray: "9 4" },
    stream: { color: "#1a6bd1", weight: 1.3 }, river: { color: "#1a6bd1", weight: 2.6 },
    lake: { color: "#1a6bd1", weight: 1, fillColor: "#8fc4f5", fillOpacity: 0.35 },
    glacier: { color: "#7fb6e6", weight: 1, fillColor: "#e6f4ff", fillOpacity: 0.35 },
    road_minor: { color: "#666", weight: 1.2 }, road_major: { color: "#d9801a", weight: 2.6 },
  };
  const POI_COLOR = { peak: "#40210a", saddle: "#40210a", spring: "#0d66d9", water: "#0d66d9", waterfall: "#0d66d9", ford: "#0d66d9", camp: "#0d6b2e", hut: "#99141a", shelter: "#595959", trailhead: "#0d6b2e", parking: "#1a4dbf", viewpoint: "#801a99" };

  let osmData = null, osmKey = "", osmSeq = 0;

  function drawOsm() {
    osmGroup.clearLayers();
    const showT = val("osm_trails"), showW = val("osm_water"), showP = val("osm_pois");
    if (!osmData || !(showT || showW || showP)) return;
    const waterKinds = ["spring", "water", "waterfall", "ford", "stream", "river", "lake", "glacier"];
    L.geoJSON(osmData, {
      filter: (f) => {
        const k = f.properties.kind;
        if (k === "trail" || k === "track") return showT;
        if (waterKinds.includes(k)) return showW;
        return showP;
      },
      style: (f) => OSM_STYLE[f.properties.kind] || { color: "#555", weight: 1 },
      pointToLayer: (f, ll) => L.circleMarker(ll, { radius: 4.5, color: "#fff", weight: 1.2, fillColor: POI_COLOR[f.properties.kind] || "#333", fillOpacity: 1 }),
      onEachFeature: (f, layer) => {
        const p = f.properties;
        const bits = [p.name, p.kind.replace("_", " "), p.ele != null ? fmtEle(p.ele) : null, p.sac_scale, p.seasonal === "yes" || p.intermittent ? "seasonal" : null].filter(Boolean);
        layer.bindTooltip(esc(bits.join(" · ")), { sticky: true, className: "poi-tip" });
      },
    }).addTo(osmGroup);
  }

  // The sheet's trail data is fetched with the same queries the PDF uses, so it is cached by the
  // time you print. Ticking and unticking boxes only redraws; it never refetches.
  const loadOsmOverlay = debounce(async () => {
    if (!S.layout || !(val("osm_trails") || val("osm_water") || val("osm_pois"))) { osmGroup.clearLayers(); return; }
    if (S.layout.page_count > 9) { osmGroup.clearLayers(); status("Trail data is shown on screen for up to 9 pages; the PDF still includes it.", ""); return; }
    const req = buildRequest(false), info = layerInfo(req.base);
    const key = JSON.stringify([S.layout.pages.map((p) => p.bbox), info.dark || !info.has_tiles]);
    if (key === osmKey && osmData) { drawOsm(); return; }
    const seq = ++osmSeq;
    const loading = "Loading trails for the sheet (a new area can take up to a minute)...";
    if (!$("status").textContent.trim()) status(loading, "busy");
    try {
      const fc = await getJSON("/api/sheet-features", { json: req });
      if (seq !== osmSeq) return;
      osmData = fc; osmKey = key;
      drawOsm();
      if ($("status").textContent.trim() === loading) {
        const nTrails = fc.features.filter((f) => f.properties.kind === "trail" || f.properties.kind === "track").length;
        status(nTrails ? "" : "No trails are mapped in OpenStreetMap inside this sheet.", "");
      }
    } catch (e) {
      if (seq === osmSeq) status(`Trail data: ${esc(e.message)}`, "err");
    }
  }, 900);

  function locate(auto) {
    const fail = (msg) => { if (!auto) status(msg, "err"); };
    if (!window.isSecureContext || !navigator.geolocation) { fail("The browser only shares a location on http://localhost or HTTPS. Search for a place instead."); return; }
    if (!auto) status("Finding your location...", "busy");
    navigator.geolocation.getCurrentPosition((pos) => {
      setCenter(pos.coords.latitude, pos.coords.longitude);
      map.setView([pos.coords.latitude, pos.coords.longitude], 13);
      if (!auto) status("");
    }, (err) => fail(err.code === 1 ? "Location permission was denied. Allow it for this site (icon in the address bar), or search for a place."
      : "Could not determine your location. Search for a place instead."), { enableHighAccuracy: false, timeout: 12000, maximumAge: 600000 });
  }

  // --------------------------------------------------------------- routes
  const activeRoute = () => S.routes.find((r) => r.id === S.active) || null;

  const isPhone = () => window.matchMedia("(max-width: 760px)").matches;
  const closeSheet = () => $("app").classList.remove("sheet-open");

  function setMode(mode) {
    S.mode = mode;
    if (mode !== "none") closeSheet();  // on a phone the map has to be visible to tap on it
    $("mode-route").classList.toggle("on", mode === "route");
    $("mode-wp").classList.toggle("on", mode === "wp");
    $("map").classList.toggle("drawing", mode !== "none");
    if (mode !== "route") {
      const r = activeRoute();
      if (r && r.coords.length < 2) S.routes = S.routes.filter((x) => x !== r);
      S.active = null;
    }
    $("route-hint").textContent = mode === "route" ? "Click the map to add points. Drag a point to move it, right-click a point to delete it. Click “Draw route” again to finish."
      : mode === "wp" ? "Click the map to drop waypoints. They are numbered on the map and listed on the trip sheet."
        : "Click “Draw route”, then click the map to add points. Points can be dragged.";
    drawRoutes();
    renderLists();
  }

  async function refreshRoute(r) {
    const seq = ++S.routeSeq;
    if (r.points.length < 2) { r.coords = r.points.slice(); r.stats = null; drawRoutes(); renderLists(); return; }
    const profile = $("profile").value, afloat = profile === "paddle" || profile === "sail";
    status(afloat ? "Routing over water... the first route in a new area can take a minute." : "Routing along trails...", "busy");
    try {
      const res = await getJSON("/api/route", { json: { points: r.points, profile, snap: val("snap") } });
      if (seq !== S.routeSeq) return;
      r.coords = res.coords; r.stats = res.stats; r.mode = res.mode || "foot";
      const hz = (res.hazards || []).map((h) => `${h.label}${h.name ? ` (${h.name})` : ""} at ${fmtDist(h.m_along)}`);
      r.note = res.note || (hz.length ? `On this line: ${hz.join(", ")}. Scout or portage.` : null);
      status(res.note ? esc(res.note) : "", res.note ? "err" : "");
    } catch (e) {
      if (seq !== S.routeSeq) return;
      r.coords = r.points.slice(); r.stats = null;
      status(`Routing failed: ${esc(e.message)}`, "err");
    }
    drawRoutes(); renderLists(); save();
  }

  function drawRoutes() {
    routeGroup.clearLayers();
    for (const r of S.routes) {
      const ll = r.coords.map((c) => [c[1], c[0]]);
      if (ll.length >= 2) {
        L.polyline(ll, { color: "#fff", weight: 7, opacity: 0.7, interactive: false }).addTo(routeGroup);
        L.polyline(ll, { color: r.color, weight: 3.5, opacity: 0.95 }).addTo(routeGroup).on("click", (ev) => {
          if (S.mode !== "none") return;
          L.DomEvent.stopPropagation(ev); S.selected = r.id; renderLists();
        });
      }
      if (r.id === S.active) {
        r.points.forEach((p, i) => {
          const m = L.marker([p[1], p[0]], {
            draggable: true, zIndexOffset: 500,
            icon: L.divIcon({ className: "", html: `<div class="pt" style="width:14px;height:14px;background:${esc(r.color)}"></div>`, iconSize: [14, 14], iconAnchor: [7, 7] }),
          }).addTo(routeGroup);
          m.on("dragend", () => { const q = m.getLatLng(); r.points[i] = [q.lng, q.lat]; refreshRoute(r); });
          m.on("contextmenu", (ev) => { L.DomEvent.stop(ev); r.points.splice(i, 1); refreshRoute(r); });
          m.on("click", (ev) => L.DomEvent.stop(ev));
        });
      }
    }
    $("undo-pt").disabled = !(activeRoute() && activeRoute().points.length);
  }

  function drawWaypoints() {
    wpGroup.clearLayers();
    S.waypoints.forEach((w, i) => {
      const m = L.marker([w.lat, w.lon], {
        draggable: true, zIndexOffset: 400,
        icon: L.divIcon({ className: "", html: `<div class="wp-icon">${i + 1}</div>`, iconSize: [22, 22], iconAnchor: [11, 11] }),
      }).addTo(wpGroup);
      m.bindTooltip(esc(w.name), { direction: "right", offset: [10, 0] });
      m.on("dragend", () => { const q = m.getLatLng(); w.lat = q.lat; w.lon = q.lng; renderLists(); save(); });
      m.on("click", (ev) => L.DomEvent.stop(ev));
    });
  }

  function renderLists() {
    const rl = $("route-list");
    rl.innerHTML = "";
    for (const r of S.routes) {
      const li = document.createElement("li");
      if (r.id === S.active || (S.active == null && r.id === S.selected)) li.classList.add("active");
      const s = r.stats;
      const meta = !s ? (r.coords.length < 2 ? "click the map to add points" : "measuring...")
        : onWater(r) ? `${fmtDist(s.distance_m, r.mode)} · ~${fmtHours(s.naismith_hours)} ${r.mode === "sail" ? "at 5 kn" : "paddling, still water"}`
          : `${fmtDist(s.distance_m)} · +${fmtEle(s.ascent_m)} / −${fmtEle(s.descent_m)} · ~${fmtHours(s.naismith_hours)}`;
      li.innerHTML = `<input type="color" value="${esc(r.color)}" aria-label="Route colour">
        <input type="text" value="${esc(r.name)}" aria-label="Route name">
        <span class="acts"><button data-a="edit" title="Edit points">✎</button><button data-a="zoom" title="Zoom to route">⌖</button><button data-a="del" title="Delete route">✕</button></span>
        <span class="meta">${esc(meta)}</span>${r.note ? `<span class="note">${esc(r.note)}</span>` : ""}`;
      li.querySelector("input[type=color]").addEventListener("input", (e) => { r.color = e.target.value; drawRoutes(); drawProfile(); save(); });
      li.querySelector("input[type=text]").addEventListener("change", (e) => { r.name = e.target.value || "Route"; save(); });
      li.querySelector(".meta").addEventListener("click", () => { S.selected = r.id; renderLists(); });
      li.querySelectorAll("button").forEach((b) => b.addEventListener("click", () => {
        if (b.dataset.a === "del") { S.routes = S.routes.filter((x) => x !== r); if (S.active === r.id) setMode("none"); }
        else if (b.dataset.a === "zoom" && r.coords.length) map.fitBounds(L.latLngBounds(r.coords.map((c) => [c[1], c[0]])).pad(0.1));
        else if (b.dataset.a === "edit") {
          if (!r.points.length) { status("Imported and planner routes have no editable points; draw a new route to change the line.", ""); return; }
          S.active = r.id; S.mode = "route"; $("mode-route").classList.add("on"); $("mode-wp").classList.remove("on"); $("map").classList.add("drawing");
        }
        drawRoutes(); renderLists(); save();
      }));
      rl.appendChild(li);
    }
    const wl = $("wp-list");
    wl.innerHTML = "";
    S.waypoints.forEach((w, i) => {
      const li = document.createElement("li");
      li.innerHTML = `<span class="num">${i + 1}</span><input type="text" value="${esc(w.name)}" aria-label="Waypoint name">
        <span class="acts"><button data-a="zoom" title="Go to waypoint">⌖</button><button data-a="del" title="Delete waypoint">✕</button></span>
        <span class="meta">${w.lat.toFixed(5)}, ${w.lon.toFixed(5)}</span>
        <span class="note"><input type="text" value="${esc(w.note || "")}" placeholder="Note for the trip sheet" aria-label="Waypoint note"></span>`;
      const [nameEl, noteEl] = li.querySelectorAll("input[type=text]");
      nameEl.addEventListener("change", (e) => { w.name = e.target.value || `WP${i + 1}`; drawWaypoints(); save(); });
      noteEl.addEventListener("change", (e) => { w.note = e.target.value; save(); });
      li.querySelector("[data-a=del]").addEventListener("click", () => { S.waypoints.splice(i, 1); drawWaypoints(); renderLists(); save(); });
      li.querySelector("[data-a=zoom]").addEventListener("click", () => map.setView([w.lat, w.lon], Math.max(map.getZoom(), 14)));
      wl.appendChild(li);
    });
    drawProfile();
  }

  function drawProfile() {
    const cv = $("profile-chart");
    const r = S.routes.find((x) => x.id === (S.active ?? S.selected)) || S.routes.find((x) => x.stats && x.stats.profile && x.stats.profile.length > 2);
    if (!r || !r.stats || !r.stats.profile || r.stats.profile.length < 3) { cv.hidden = true; return; }
    cv.hidden = false;
    const ctx = cv.getContext("2d"), W = cv.width, H = cv.height, pad = { l: 58, r: 12, t: 22, b: 26 };
    const prof = r.stats.profile, total = prof[prof.length - 1][0];
    const eu = imperial() ? FT : 1, du = imperial() ? MILE : 1000;
    let lo = Infinity, hi = -Infinity;
    prof.forEach((p) => { lo = Math.min(lo, p[1]); hi = Math.max(hi, p[1]); });
    const span = Math.max(hi - lo, 30); lo -= span * 0.08; hi += span * 0.1;
    const X = (d) => pad.l + d / total * (W - pad.l - pad.r), Y = (e) => H - pad.b - (e - lo) / (hi - lo) * (H - pad.t - pad.b);
    ctx.clearRect(0, 0, W, H);
    ctx.font = "600 13px Segoe UI, sans-serif"; ctx.fillStyle = "#1d241f"; ctx.textAlign = "left";
    ctx.fillText(`${r.name} - ${fmtDist(total)}, max ${fmtEle(r.stats.max_ele_m)}`, pad.l, 15);
    ctx.font = "11px Consolas, monospace"; ctx.strokeStyle = "#d3ccba"; ctx.lineWidth = 1;
    for (let i = 0; i <= 3; i++) {
      const e = lo + (hi - lo) * i / 3, y = Y(e);
      ctx.beginPath(); ctx.moveTo(pad.l, y); ctx.lineTo(W - pad.r, y); ctx.stroke();
      ctx.fillStyle = "#5d665f"; ctx.textAlign = "right"; ctx.fillText(Math.round(e / eu).toLocaleString(), pad.l - 6, y + 4);
    }
    ctx.textAlign = "center";
    for (let i = 0; i <= 4; i++) { const d = total * i / 4; ctx.fillText((d / du).toFixed(1), X(d), H - 8); }
    ctx.beginPath(); ctx.moveTo(X(0), H - pad.b);
    prof.forEach((p) => ctx.lineTo(X(p[0]), Y(p[1])));
    ctx.lineTo(X(total), H - pad.b); ctx.closePath();
    ctx.globalAlpha = 0.2; ctx.fillStyle = r.color; ctx.fill(); ctx.globalAlpha = 1;
    ctx.beginPath(); prof.forEach((p, i) => (i ? ctx.lineTo(X(p[0]), Y(p[1])) : ctx.moveTo(X(p[0]), Y(p[1]))));
    ctx.strokeStyle = r.color; ctx.lineWidth = 2; ctx.stroke();
  }

  function contentBounds() {
    const pts = [];
    S.routes.forEach((r) => r.coords.forEach((c) => pts.push([c[1], c[0]])));
    S.waypoints.forEach((w) => pts.push([w.lat, w.lon]));
    return pts.length ? L.latLngBounds(pts) : null;
  }

  function fitSheet(onePage) {
    const b = contentBounds();
    if (!b || !S.layout) { status("Draw or import a route first.", ""); return; }
    const c = b.getCenter(), [fw, fh] = S.layout.frame_in;
    const wM = Math.max(haversine(c.lat, b.getWest(), c.lat, b.getEast()), 200) * 1.1;
    const hM = Math.max(haversine(b.getSouth(), c.lng, b.getNorth(), c.lng), 200) * 1.1;
    if (onePage) {
      const need = Math.max(wM / (fw * 0.0254), hM / (fh * 0.0254));
      const sc = S.cfg.scales.find((x) => x >= need) || S.cfg.scales[S.cfg.scales.length - 1];
      ensureScaleOption(sc); $("scale").value = sc; $("cols").value = 1; $("rows").value = 1;
    } else {
      const sc = +$("scale").value, ov = 0.5;
      $("cols").value = Math.min(6, Math.max(1, Math.ceil((wM / (sc * 0.0254) - ov) / (fw - ov))));
      $("rows").value = Math.min(6, Math.max(1, Math.ceil((hM / (sc * 0.0254) - ov) / (fh - ov))));
    }
    setCenter(c.lat, c.lng);
    map.fitBounds(b.pad(0.25));
  }

  // ---------------------------------------------------------------- render
  let lastPdfUrl = null;

  async function render(format, preview) {
    const btns = ["preview", "make-pdf", "make-png"].map($);
    btns.forEach((b) => { b.disabled = true; });
    status(preview ? "Rendering preview..." : "Starting...", "busy");
    const warnList = (w) => ((w || []).length ? `<ul>${w.map((x) => `<li>${esc(x)}</li>`).join("")}</ul>` : "");
    const pages = (n) => `${n} map page${n > 1 ? "s" : ""}`;
    const showPreview = (url, isPdf) => {
      // Phone browsers cannot show a PDF inside a page; hand it to the system viewer instead.
      if (isPdf && isPhone()) { status(`Preview ready: <a href="${url}" target="_blank" rel="noopener">open preview</a>`); return true; }
      $("modal-img").hidden = isPdf; $("modal-pdf").hidden = !isPdf;
      if (isPdf) $("modal-pdf").src = url; else $("modal-img").src = url;
      $("modal-open").href = url; $("modal").hidden = false;
    };
    try {
      if (S.staticMode) {
        const r = await Engine.call("/api/render", { request: buildRequest(true), format: "pdf", preview }, (t) => status(esc(t), "busy"));
        if (lastPdfUrl) URL.revokeObjectURL(lastPdfUrl);
        const url = lastPdfUrl = URL.createObjectURL(new Blob([r.data], { type: "application/pdf" }));
        const warn = warnList(r.json.warnings);
        if (preview) { if (!showPreview(url, true)) status(warn ? `Preview ready.${warn}` : "", ""); }
        else {
          const name = `${(r.json.meta.title || "map").replace(/[^A-Za-z0-9]+/g, "-").replace(/^-|-$/g, "").toLowerCase() || "map"}-${$("scale").value}.pdf`;
          status(`<span class="ok">${esc(name)}</span> (${(r.json.size / 1e6).toFixed(1)} MB, ${pages(r.json.meta.pages)}) - <a href="${url}" target="_blank" rel="noopener">open</a> · <a href="${url}" download="${esc(name)}">download</a><br>Print at 100% (“actual size”) so the scale stays true.${warn}`);
        }
      } else {
        const { job_id } = await getJSON("/api/render", { json: { request: buildRequest(true), format, preview } });
        for (;;) {
          await new Promise((r) => setTimeout(r, 650));
          const job = await getJSON(`/api/jobs/${job_id}`);
          if (job.status === "running") { status(esc(job.message), "busy"); continue; }
          if (job.status === "error") throw new Error(job.message);
          const url = `/api/jobs/${job_id}/file`;
          const warn = warnList(job.warnings);
          if (preview) { showPreview(`${url}?t=${Date.now()}`, false); status(warn ? `Preview ready.${warn}` : "", ""); }
          else status(`<span class="ok">${esc(job.filename)}</span> (${(job.size / 1e6).toFixed(1)} MB, ${pages(job.meta.pages)}) - <a href="${url}" target="_blank" rel="noopener">open</a> · <a href="${url}?download=true">download</a><br>Print at 100% (“actual size”) so the scale stays true.${warn}`);
          break;
        }
      }
    } catch (e) { status(`Could not make the map: ${esc(e.message)}`, "err"); }
    btns.forEach((b) => { b.disabled = false; });
  }

  // --------------------------------------------------------------- planner
  function md(text) {
    const inline = (s) => esc(s)
      .replace(/\*\*(.+?)\*\*/g, "<b>$1</b>").replace(/`([^`]+)`/g, "<code>$1</code>")
      .replace(/\[([^\]]+)\]\((https?:\/\/[^\s)]+)\)/g, '<a href="$2" target="_blank" rel="noopener noreferrer">$1</a>');
    let html = "", list = false;
    for (const raw of text.split("\n")) {
      const line = raw.trimEnd(), t = line.trim();
      const bullet = /^[-*•]\s+/.test(t);
      if (list && !bullet) { html += "</ul>"; list = false; }
      if (!t) continue;
      if (t.startsWith("#")) { const lvl = t.match(/^#+/)[0].length; html += `<h${lvl <= 2 ? 3 : 4}>${inline(t.replace(/^#+\s*/, ""))}</h${lvl <= 2 ? 3 : 4}>`; }
      else if (bullet) { if (!list) { html += "<ul>"; list = true; } html += `<li>${inline(t.replace(/^[-*•]\s+/, ""))}</li>`; }
      else html += `<p>${inline(t)}</p>`;
    }
    return html + (list ? "</ul>" : "");
  }

  function applyPlan(plan) {
    setMode("none");
    S.routes = plan.routes.map((r, i) => ({ id: S.uid++, name: r.name, color: S.cfg.route_colors[i % S.cfg.route_colors.length], points: [], coords: r.coords, stats: r.stats, note: null, mode: r.mode || "foot" }));
    S.waypoints = plan.waypoints.map((w) => ({ id: S.uid++, name: w.name, lat: w.lat, lon: w.lon, kind: w.kind, note: w.note }));
    if (plan.title) { $("title").value = plan.title; S.autoTitle = false; }
    if (plan.subtitle) $("subtitle").value = plan.subtitle;
    $("trip_sheet").checked = true;
    const m = plan.map;
    if (m && Number.isFinite(m.center_lat) && Number.isFinite(m.center_lon)) {
      if (m.scale >= 1000) { ensureScaleOption(m.scale); $("scale").value = m.scale; }
      if (m.orientation) $("orientation").value = m.orientation;
      $("cols").value = Math.min(6, Math.max(1, m.cols || 1)); $("rows").value = Math.min(6, Math.max(1, m.rows || 1));
      S.lat = m.center_lat; S.lon = m.center_lon;
    }
    drawRoutes(); drawWaypoints(); renderLists(); updateLayout();
    const b = contentBounds();
    if (b) map.fitBounds(b.pad(0.25)); else map.setView([S.lat, S.lon], 13);
  }

  async function runPlanner() {
    const prompt = $("ai-prompt").value.trim();
    if (!prompt) { $("ai-prompt").focus(); return; }
    const go = $("ai-go"), log = $("ai-log"), out = $("ai-text");
    go.disabled = true; log.hidden = false; log.innerHTML = ""; $("ai-usage").textContent = "";
    let text = "", thinkEl = null;
    const line = (t, cls = "") => { const d = document.createElement("div"); d.className = cls; d.textContent = t; log.appendChild(d); log.scrollTop = log.scrollHeight; return d; };
    line("Sending to Claude...");
    const b = map.getBounds();
    try {
      const res = await api("/api/ai/plan", { json: {
        prompt, session_id: S.aiSession, lat: S.lat, lon: S.lon, bbox: [b.getSouth(), b.getWest(), b.getNorth(), b.getEast()],
        units: $("units").value, web: val("ai-web"),
        routes: S.routes.filter((r) => r.coords.length >= 2).map((r) => ({ name: r.name, coords: [r.coords[0], r.coords[r.coords.length - 1]] })),
        waypoints: S.waypoints.map((w) => ({ name: w.name, lat: w.lat, lon: w.lon })),
      } });
      const reader = res.body.getReader(), dec = new TextDecoder();
      let buf = "";
      for (;;) {
        const { done, value } = await reader.read();
        if (done) break;
        buf += dec.decode(value, { stream: true });
        let idx;
        while ((idx = buf.indexOf("\n\n")) >= 0) {
          const chunk = buf.slice(0, idx); buf = buf.slice(idx + 2);
          if (!chunk.startsWith("data: ")) continue;
          const ev = JSON.parse(chunk.slice(6));
          if (ev.type === "session") S.aiSession = ev.session_id;
          else if (ev.type === "status") { thinkEl = null; line(ev.text); }
          else if (ev.type === "thinking") { if (!thinkEl) thinkEl = line("", "think"); thinkEl.textContent += ev.delta; log.scrollTop = log.scrollHeight; }
          else if (ev.type === "tool") { thinkEl = null; if (text.trim()) { line(text.trim().slice(0, 300)); text = ""; out.hidden = true; } line(`• ${ev.text}`); }
          else if (ev.type === "text") { thinkEl = null; text += ev.delta; out.hidden = false; out.innerHTML = md(text); }
          else if (ev.type === "plan") { applyPlan(ev.plan); line("✓ Plan placed on the map"); }
          else if (ev.type === "error") line(`✗ ${ev.message}`);
          else if (ev.type === "done") {
            const u = ev.usage;
            $("ai-usage").textContent = `${ev.model}: ${(u.input + u.cache_read + u.cache_write).toLocaleString()} tokens in, ${u.output.toLocaleString()} out`
              + (u.web_searches ? `, ${u.web_searches} web search${u.web_searches > 1 ? "es" : ""}` : "") + (ev.cost_usd != null ? ` · about $${ev.cost_usd.toFixed(2)}` : "");
          }
        }
      }
      if (text.trim()) { S.planText = text.trim(); $("ai-prompt").value = ""; $("ai-prompt").placeholder = "Ask a follow-up, e.g. “make day 2 shorter” or “add a bail-out route”."; save(); }
    } catch (e) { line(`✗ ${e.message}`); }
    go.disabled = false;
  }

  // --------------------------------------------------------------- weather
  async function loadWeather() {
    $("wx").textContent = "Loading forecast...";
    try {
      const fc = await getJSON(`/api/weather?lat=${S.lat}&lon=${S.lon}&units=${$("units").value}`);
      const u = fc.units, n = (v, d = 0) => (v == null ? "-" : v.toFixed(d));
      $("wx").innerHTML = `<table><tr><th>Date</th><th>Weather</th><th>Hi/Lo ${u.temp}</th><th>Precip</th><th>Wind ${u.wind}</th><th>Sun</th></tr>`
        + fc.days.map((d) => `<tr><td>${esc(d.date.slice(5))}</td><td>${esc(d.summary)}</td><td>${n(d.t_max)} / ${n(d.t_min)}</td><td>${n(d.precip_prob)}% ${n(d.precip, 2)} ${u.precip}</td><td>${n(d.wind)} (${n(d.gust)})</td><td>${esc(d.sunrise)}-${esc(d.sunset)}</td></tr>`).join("")
        + `</table><p class="hint">Open-Meteo, model elevation ${fmtEle(fc.model_elevation_m)}, times in ${esc(fc.timezone || "local time")}.</p>`;
    } catch (e) { $("wx").textContent = e.message; }
  }

  // ----------------------------------------------------------------- init
  function ensureScaleOption(sc) {
    const el = $("scale");
    if ([...el.options].some((o) => +o.value === +sc)) return;
    const o = new Option(`1:${(+sc).toLocaleString()}`, sc);
    const after = [...el.options].find((x) => +x.value > +sc);
    el.insertBefore(o, after || null);
  }

  function fillIntervals() {
    const el = $("contour_interval"), prev = el.value;
    const opts = imperial() ? [20, 40, 80, 100, 200, 500] : [5, 10, 20, 25, 50, 100];
    el.innerHTML = '<option value="">Auto for scale</option>' + opts.map((v) => `<option value="${v}">${v} ${imperial() ? "ft" : "m"}</option>`).join("");
    if ([...el.options].some((o) => o.value === prev)) el.value = prev;
  }

  async function init() {
    try {
      S.cfg = await getJSON("/api/config");
    } catch {
      // No server answering: this is the static site. Run the engine in the browser instead.
      S.cfg = await (await fetch("config.json")).json();
      S.staticMode = true;
      Engine.start();
      $("make-png").hidden = true;
    }
    const scaleNotes = { 24000: " - USGS 7.5′ quad", 25000: " - 4 cm = 1 km", 50000: " - 2 cm = 1 km", 62500: " - about 1 in = 1 mi", 63360: " - 1 in = 1 mi", 100000: " - 1 cm = 1 km" };
    $("scale").innerHTML = S.cfg.scales.map((s) => `<option value="${s}">1:${s.toLocaleString()}${scaleNotes[s] || ""}</option>`).join("");
    $("scale").value = 24000;
    $("paper").innerHTML = S.cfg.papers.map((p) => `<option value="${p.id}">${esc(p.name)}</option>`).join("");
    $("base").innerHTML = S.cfg.layers.map((l) => `<option value="${l.id}">${esc(l.name)}</option>`).join("");
    const now = new Date();  // local date, not UTC
    $("date").value = `${now.getFullYear()}-${String(now.getMonth() + 1).padStart(2, "0")}-${String(now.getDate()).padStart(2, "0")}`;
    fillIntervals();
    const firstRun = !localStorage.getItem(STORE_KEY);
    const view = restore();
    if (firstRun) baseDefaults();
    // Start where the user is, unless they have already picked a place.
    const untouched = firstRun || (Math.abs(S.lat - 37.7456) < 1e-6 && Math.abs(S.lon + 119.5936) < 1e-6 && !S.routes.length);

    if (S.cfg.ai.enabled) $("ai-model").textContent = `(${S.cfg.ai.model})`;
    else {
      $("ai-on").hidden = true; $("ai-off").hidden = false; $("ai-off").textContent = S.cfg.ai.reason;
      if (S.staticMode) $("ai-off").insertAdjacentHTML("beforeend", ' <a href="../#run">Get the full version</a>.');
    }

    map = L.map("map", { zoomControl: true, worldCopyJump: true }).setView(view ? view.c : [S.lat, S.lon], view ? view.z : 12);
    L.control.scale({ imperial: true, metric: true }).addTo(map);
    frameGroup = L.layerGroup().addTo(map);
    osmGroup = L.layerGroup().addTo(map);
    routeGroup = L.layerGroup().addTo(map);
    wpGroup = L.layerGroup().addTo(map);
    centerMarker = L.marker([S.lat, S.lon], {
      draggable: true, zIndexOffset: 300, title: "Drag to move the sheet",
      icon: L.divIcon({ className: "center-handle", iconSize: [30, 30], iconAnchor: [15, 15],
        html: '<svg width="30" height="30" viewBox="0 0 30 30"><circle cx="15" cy="15" r="7" fill="#fff8" stroke="#c00000" stroke-width="2"/><path d="M15 1v9M15 20v9M1 15h9M20 15h9" stroke="#c00000" stroke-width="2"/></svg>' }),
    }).addTo(map);
    centerMarker.on("dragend", () => { const p = centerMarker.getLatLng(); setCenter(p.lat, p.lng); });
    setBaseLayer();

    // map interaction
    map.on("mousemove", (e) => { $("coords").textContent = `${e.latlng.lat.toFixed(5)}, ${e.latlng.lng.toFixed(5)}`; });
    map.on("moveend", save);
    map.on("contextmenu", (e) => setCenter(e.latlng.lat, e.latlng.lng));
    map.on("click", async (e) => {
      const { lat, lng } = e.latlng;
      if (S.mode === "route") {
        let r = activeRoute();
        if (!r) {
          r = { id: S.uid++, name: `Route ${S.routes.length + 1}`, color: S.cfg.route_colors[S.routes.length % S.cfg.route_colors.length], points: [], coords: [], stats: null, note: null, mode: "foot" };
          S.routes.push(r); S.active = r.id;
        }
        r.points.push([lng, lat]);
        refreshRoute(r);
      } else if (S.mode === "wp") {
        S.waypoints.push({ id: S.uid++, name: `WP${S.waypoints.length + 1}`, lat, lon: lng, kind: "other", note: "" });
        drawWaypoints(); renderLists(); save();
      } else {
        const pop = L.popup().setLatLng(e.latlng).setContent("Looking up...").openOn(map);
        try {
          const p = await getJSON(`/api/point?lat=${lat}&lon=${lng}`);
          pop.setContent(`<div class="info-pop"><b>${lat.toFixed(5)}, ${lng.toFixed(5)}</b><br>UTM ${esc(p.utm)}<br>USNG ${esc(p.usng)}<br>Elevation ${fmtEle(p.elevation_m)}<br>Declination ${fmtAngle(p.declination.declination)}</div>`);
        } catch (err) { pop.setContent(esc(err.message)); }
      }
    });

    // settings
    const relayout = ["scale", "paper", "orientation", "cols", "rows", "contours", "contour_interval", "date"];
    SETTINGS.forEach((id) => $(id).addEventListener("change", () => {
      if (id === "base") { baseDefaults(); setBaseLayer(); updateLayout(); }
      else if (id === "units") { fillIntervals(); renderLists(); updateLayout(); }
      else if (relayout.includes(id)) updateLayout();
      else if (id === "waymarked") refreshOverlays();
      else if (["osm_trails", "osm_water", "osm_pois"].includes(id)) loadOsmOverlay();
      else if (id === "title") S.autoTitle = !$("title").value.trim();
      else if (id === "snap" || id === "profile") { const r = activeRoute(); if (r) refreshRoute(r); }
      save();
    }));

    // search
    $("search-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      const q = $("search").value.trim(), ul = $("search-results");
      if (!q) return;
      ul.hidden = false; ul.innerHTML = "<li>Searching...</li>";
      try {
        const { results } = await getJSON(`/api/geocode?q=${encodeURIComponent(q)}`);
        ul.innerHTML = results.length ? "" : "<li>No matches. Try adding a state or country, or paste lat, lon.</li>";
        results.forEach((r) => {
          const li = document.createElement("li");
          li.tabIndex = 0;
          const [head, ...rest] = r.name.split(", ");
          li.innerHTML = `${esc(head)}<small>${esc(rest.join(", "))}${r.type ? ` · ${esc(r.type)}` : ""}</small>`;
          const pick = () => {
            ul.hidden = true;
            if (S.autoTitle || !$("title").value.trim()) { $("title").value = r.type === "coordinates" ? "" : head; S.autoTitle = true; }
            setCenter(r.lat, r.lon);
            map.setView([r.lat, r.lon], 13);
          };
          li.addEventListener("click", pick);
          li.addEventListener("keydown", (ev) => { if (ev.key === "Enter") pick(); });
          ul.appendChild(li);
        });
        if (results.length === 1) ul.firstChild.click();
      } catch (err) { ul.innerHTML = `<li>${esc(err.message)}</li>`; }
    });

    // buttons
    $("locate").addEventListener("click", () => locate(false));
    $("open-sheet").addEventListener("click", () => $("app").classList.add("sheet-open"));
    $("close-sheet").addEventListener("click", closeSheet);
    ["center-here", "fit-one", "fit-multi"].forEach((id) => $(id).addEventListener("click", closeSheet));
    $("center-here").addEventListener("click", () => { const c = map.getCenter(); setCenter(c.lat, c.lng); });
    $("fit-one").addEventListener("click", () => fitSheet(true));
    $("fit-multi").addEventListener("click", () => fitSheet(false));
    $("mode-route").addEventListener("click", () => setMode(S.mode === "route" ? "none" : "route"));
    $("mode-wp").addEventListener("click", () => setMode(S.mode === "wp" ? "none" : "wp"));
    $("undo-pt").addEventListener("click", () => { const r = activeRoute(); if (r && r.points.length) { r.points.pop(); refreshRoute(r); } });
    $("clear-all").addEventListener("click", () => {
      if (!S.routes.length && !S.waypoints.length) return;
      if (!confirm("Remove all routes and waypoints from the map?")) return;
      S.routes = []; S.waypoints = []; S.planText = ""; setMode("none"); drawWaypoints(); save();
    });
    $("gpx-file").addEventListener("change", async (e) => {
      const file = e.target.files[0];
      if (!file) return;
      status("Reading GPX...", "busy");
      try {
        const fd = new FormData(); fd.append("file", file);
        const data = await getJSON("/api/gpx/import", { method: "POST", body: fd });
        for (const r of data.routes) {
          const route = { id: S.uid++, name: r.name, color: S.cfg.route_colors[S.routes.length % S.cfg.route_colors.length], points: [], coords: r.coords, stats: null, note: null };
          S.routes.push(route);
          getJSON("/api/route/stats", { json: { coords: r.coords } }).then((st) => { route.stats = st; renderLists(); save(); }).catch(() => {});
        }
        data.waypoints.forEach((w) => S.waypoints.push({ id: S.uid++, name: w.name, lat: w.lat, lon: w.lon, kind: "other", note: w.note || "" }));
        drawRoutes(); drawWaypoints(); renderLists(); save();
        const b = contentBounds(); if (b) map.fitBounds(b.pad(0.2));
        status(`Imported ${data.routes.length} track(s) and ${data.waypoints.length} waypoint(s). Use “Fit route” to place the sheet.`);
      } catch (err) { status(`GPX import failed: ${esc(err.message)}`, "err"); }
      e.target.value = "";
    });
    $("gpx-export").addEventListener("click", async () => {
      const req = buildRequest(true);
      if (!req.routes.length && !req.waypoints.length) { status("Nothing to export yet.", ""); return; }
      try {
        const res = await api("/api/gpx/export", { json: { name: req.title || "Hiking map", routes: req.routes, waypoints: req.waypoints } });
        const a = document.createElement("a");
        a.href = URL.createObjectURL(await res.blob()); a.download = `${(req.title || "route").replace(/[^\w-]+/g, "-")}.gpx`;
        a.click(); setTimeout(() => URL.revokeObjectURL(a.href), 5000);
      } catch (err) { status(`GPX export failed: ${esc(err.message)}`, "err"); }
    });
    $("preview").addEventListener("click", () => render("png", true));
    $("make-pdf").addEventListener("click", () => render("pdf", false));
    $("make-png").addEventListener("click", () => render("png", false));
    $("ai-go").addEventListener("click", runPlanner);
    $("ai-reset").addEventListener("click", () => { S.aiSession = null; $("ai-log").hidden = true; $("ai-text").hidden = true; $("ai-usage").textContent = ""; $("ai-prompt").placeholder = "Describe the trip you want planned."; });
    $("wx-go").addEventListener("click", loadWeather);
    $("modal-close").addEventListener("click", () => { $("modal").hidden = true; });
    $("modal").addEventListener("click", (e) => { if (e.target.id === "modal") $("modal").hidden = true; });
    $("toggle-side").addEventListener("click", () => { $("app").classList.toggle("collapsed"); setTimeout(() => map.invalidateSize(), 50); });
    document.addEventListener("keydown", (e) => {
      if (e.key !== "Escape") return;
      if (!$("modal").hidden) $("modal").hidden = true;
      else if ($("app").classList.contains("sheet-open")) closeSheet();
      else if (S.mode !== "none") setMode("none");
    });

    if (S.planText) { $("ai-text").hidden = false; $("ai-text").innerHTML = md(S.planText); }
    drawRoutes(); drawWaypoints(); renderLists(); updateLayout();
    if (untouched) locate(true);
  }

  init().catch((e) => status(`Could not start: ${esc(e.message)}. Is the server running?`, "err"));
})();
