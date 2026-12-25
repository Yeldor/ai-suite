#!/bin/sh
# Started by the browser for the AI Suite extension (browser_setup.py registers it).
cd "$(dirname "$0")" || exit 1
PY=.venv/bin/python
[ -x "$PY" ] || PY=python3
exec "$PY" -u browser_host.py "$@"
