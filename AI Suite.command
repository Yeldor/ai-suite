#!/bin/bash
# AI Suite (macOS). Double-click to open; the very first time it runs setup.py,
# which makes the app's own Python folder (.venv) and installs what it needs.
# (Downloaded? The first time, right-click it and choose Open.)
cd "$(dirname "$0")" || exit 1
# A ready-to-run copy brings its own Python in .venv: the first time, setup.py runs with it (nothing to
# download) and removes .venv/first-run. A downloaded copy is marked by macOS as from the internet, which
# would stop its Python: that mark is taken off this folder first.
if [ -f .venv/first-run ] && [ -e .venv/bin/python ]; then
  echo "First time here: getting AI Suite ready. Everything it needs came with it - nothing to download."
  echo
  xattr -dr com.apple.quarantine . 2>/dev/null
  chmod +x .venv/bin/python* 2>/dev/null
  .venv/bin/python setup.py || { echo; read -r -p "Setup stopped - press Return to close." _; exit 1; }
  echo
  echo "You can close this window."
  exit 0
fi
if [ ! -x .venv/bin/python ]; then
  echo "First time here: setting up AI Suite. This takes a few minutes."
  echo
  if ! command -v python3 >/dev/null 2>&1; then
    echo "AI Suite needs Python 3.9 or newer. macOS offers to install it now (the Command Line"
    echo "Developer Tools) - or get it from https://www.python.org/downloads/ - then open this again."
    xcode-select --install 2>/dev/null
    read -r -p "Press Return to close." _
    exit 1
  fi
  python3 setup.py || { echo; read -r -p "Setup stopped - press Return to close." _; exit 1; }
  echo
  echo "You can close this window."
  exit 0
fi
nohup .venv/bin/python suite.py >/dev/null 2>&1 &
disown
echo "AI Suite is opening. You can close this window."
