"""Prepare the files the static (no-server) site needs.

    python scripts/build_static.py

Writes static/config.json (what /api/config would return), static/manifest.json (which engine
files and wheels the browser loads) and static/wheels/ (the two pure-Python dependencies
Pyodide does not bundle). Re-run it after adding a module to app/ or changing app/config.py;
commit the results. tests/static_site.py fails if they are out of date.
"""
from __future__ import annotations

import json
import pathlib
import subprocess
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

PYODIDE = "https://cdn.jsdelivr.net/pyodide/v0.29.5/full/"
# Modules the browser engine imports. The server, the planner and the CLI are not needed there.
MODULES = ["__init__", "runtime", "config", "geo", "models", "tiles", "dem", "osm", "routing", "magnetic",
           "weather", "water", "render", "service", "web"]
PACKAGES = ["numpy", "pillow", "contourpy", "pydantic", "micropip", "tzdata", "charset-normalizer"]
WHEELS = ["reportlab", "pygeomag"]


def build(download: bool = True) -> dict:
    from importlib import metadata

    from app import service, web

    static = ROOT / "static"
    wheels_dir = static / "wheels"
    wheels_dir.mkdir(exist_ok=True)
    wheels = []
    for name in WHEELS:
        version = metadata.version(name)
        found = sorted(wheels_dir.glob(f"{name}-{version}-*.whl"))
        if not found and download:
            for old in wheels_dir.glob(f"{name}-*.whl"):
                old.unlink()
            subprocess.check_call([sys.executable, "-m", "pip", "download", f"{name}=={version}", "--no-deps",
                                   "--only-binary=:all:", "--python-version", "3.13", "--platform", "any",
                                   "-d", str(wheels_dir), "-q"])
            found = sorted(wheels_dir.glob(f"{name}-{version}-*.whl"))
        if not found:
            raise SystemExit(f"missing wheel for {name} {version}; run scripts/build_static.py")
        wheels.append(f"wheels/{found[0].name}")

    files = [f"app/{m}.py" for m in MODULES] + sorted(f"app/fonts/{p.name}" for p in (ROOT / "app" / "fonts").glob("*.ttf"))
    for f in files:
        if not (ROOT / f).exists():
            raise SystemExit(f"listed in MODULES but missing: {f}")
    manifest = {"pyodide": PYODIDE, "packages": PACKAGES, "wheels": wheels, "files": files}
    config = service.config_payload(web.AI_STATUS)
    return {"manifest.json": manifest, "config.json": config}


def main() -> None:
    out = build()
    for name, data in out.items():
        (ROOT / "static" / name).write_text(json.dumps(data, indent=1) + "\n", encoding="utf-8", newline="\n")
        print("wrote static/" + name)
    for w in out["manifest.json"]["wheels"]:
        print("wheel  static/" + w)


if __name__ == "__main__":
    main()
