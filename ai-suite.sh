#!/bin/sh
# AI Suite (Linux). Run it once from a terminal (./ai-suite.sh): it runs setup.py,
# which makes the app's own Python folder (.venv), installs what it needs and adds
# AI Suite to your app menu. After that, open it from the menu.
cd "$(dirname "$(readlink -f "$0")")" || exit 1
# A ready-to-run copy brings its own Python in .venv: the first time, setup.py runs with it (nothing to
# download) and removes .venv/first-run.
if [ -f .venv/first-run ] && [ -e .venv/bin/python ]; then
  echo "First time here: getting AI Suite ready. Everything it needs came with it - nothing to download."
  echo
  chmod +x .venv/bin/python* 2>/dev/null
  exec .venv/bin/python setup.py "$@"
fi
if [ ! -x .venv/bin/python ]; then
  echo "First time here: setting up AI Suite. This takes a few minutes."
  echo
  if ! command -v python3 >/dev/null 2>&1; then
    echo "AI Suite needs Python 3.9 or newer: install python3 (and python3-venv) with your package manager."
    exit 1
  fi
  exec python3 setup.py "$@"
fi
exec .venv/bin/python suite.py "$@"
