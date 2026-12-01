/* MapMaker engine worker.

   On the static site there is no server: this worker runs the same Python map engine
   (the app/ folder) inside the browser with Pyodide and answers the page's requests. */
"use strict";

let web = null;

const boot = (async () => {
  const say = (text) => postMessage({ type: "boot", text });
  say("Downloading the map engine (about 20 MB the first time)...");
  const manifest = await (await fetch("manifest.json")).json();
  importScripts(manifest.pyodide + "pyodide.js");
  const py = await loadPyodide({ indexURL: manifest.pyodide });
  say("Loading map libraries...");
  await py.loadPackage(manifest.packages);
  const micropip = py.pyimport("micropip");
  // deps=false: the wheels' own requirements (Pillow, charset-normalizer) are already loaded from
  // Pyodide above, and Pyodide's Pillow is older than the pin reportlab declares but works fine.
  await micropip.install.callKwargs(manifest.wheels.map((w) => new URL(w, self.location.href).href), { deps: false });
  say("Starting MapMaker...");
  await Promise.all(manifest.files.map(async (f) => {
    const res = await fetch("../" + f);
    if (!res.ok) throw new Error(`could not load ${f} (HTTP ${res.status})`);
    const path = "/home/pyodide/" + f;
    py.FS.mkdirTree(path.slice(0, path.lastIndexOf("/")));
    py.FS.writeFile(path, new Uint8Array(await res.arrayBuffer()));
  }));
  web = py.pyimport("app.web");
  postMessage({ type: "ready" });
})().catch((e) => postMessage({ type: "fatal", text: String((e && e.message) || e) }));

onmessage = async (ev) => {
  const { id, path, body } = ev.data;
  await boot;
  if (!web) { postMessage({ type: "result", id, error: "The map engine could not start in this browser." }); return; }
  try {
    const progress = (msg) => postMessage({ type: "progress", id, text: String(msg) });
    const res = await web.handle(path, body, progress);
    const [text, data] = res.toJs();
    res.destroy();
    const json = JSON.parse(text);
    if (json.error) postMessage({ type: "result", id, error: json.error });
    else if (data) postMessage({ type: "result", id, json, data }, [data.buffer]);
    else postMessage({ type: "result", id, json, data: null });
  } catch (e) {
    postMessage({ type: "result", id, error: String((e && e.message) || e) });
  }
};
