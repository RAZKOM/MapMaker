#!/usr/bin/env sh
# Starts MapMaker. The first run sets up the Python environment in .venv.
#   ./run.sh            set up if needed, then start the server
#   ./run.sh --setup    set up only (used by scripts/service.sh)
set -e
cd "$(dirname "$0")"

pick_python() {
  for p in python3.13 python3.12 python3.11 python3.14 python3; do
    if command -v "$p" >/dev/null 2>&1 &&
       "$p" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)' 2>/dev/null; then
      echo "$p"
      return
    fi
  done
}

if [ ! -x .venv/bin/python ]; then
  echo "Setting up the Python environment, this takes a minute..."
  if command -v uv >/dev/null 2>&1; then
    # uv fetches a suitable Python by itself, whatever the system ships
    uv venv --quiet --python 3.13 .venv
    uv pip install --quiet --python .venv/bin/python -r requirements.txt
  else
    PY=$(pick_python)
    if [ -z "$PY" ]; then
      echo "MapMaker needs Python 3.11 or newer (macOS: brew install python; Debian/Ubuntu: apt install python3 python3-venv)." >&2
      exit 1
    fi
    "$PY" -m venv .venv
    .venv/bin/python -m pip install -q --upgrade pip
    .venv/bin/python -m pip install -q -r requirements.txt
  fi
fi
[ -f .env ] || cp .env.example .env
[ "$1" = "--setup" ] && { echo "Environment ready."; exit 0; }
exec .venv/bin/python run.py
