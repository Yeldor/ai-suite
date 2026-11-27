#!/bin/bash
# Start this computer's host server so other computers on the network can use its
# cards (macOS). Nothing to install. Keep this window open while sharing.
# (Downloaded? The first time, right-click it and choose Open.)
cd "$(dirname "$0")" || exit 1
PY=python3
# (a ready-to-run copy's own Python: macOS's "from the internet" mark would stop it, so it comes off this folder)
[ -f .venv/ai-suite-runtime.json ] && { xattr -dr com.apple.quarantine . 2>/dev/null; chmod +x .venv/bin/python* 2>/dev/null; }
[ -x .venv/bin/python ] && PY=.venv/bin/python
if ! command -v "$PY" >/dev/null 2>&1; then
  echo "The host server needs Python 3.9 or newer: https://www.python.org/downloads/"
  xcode-select --install 2>/dev/null
  read -r -p "Press Return to close." _
  exit 1
fi
"$PY" start_host.py "$@"
echo
read -r -p "The host server stopped. Press Return to close." _
