#!/bin/sh
# Start this computer's host server so other computers on the network can use its
# cards (Linux). Nothing to install. Keep it running while sharing (Ctrl+C stops it).
cd "$(dirname "$(readlink -f "$0")")" || exit 1
PY=python3
[ -f .venv/ai-suite-runtime.json ] && chmod +x .venv/bin/python* 2>/dev/null
[ -x .venv/bin/python ] && PY=.venv/bin/python
if ! command -v "$PY" >/dev/null 2>&1; then
  echo "The host server needs Python 3.9 or newer: install python3 with your package manager."
  exit 1
fi
exec "$PY" start_host.py "$@"
