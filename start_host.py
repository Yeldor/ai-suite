#!/usr/bin/env python3
"""Start this computer's host server, so other computers on the network can use its cards.

    "Start host.bat" (Windows), "Start host.command" (macOS), ./start-host.sh (Linux) run this.
    python3 start_host.py [--name "Kitchen PC"] [--port 47800] [--no-browser]
                          [--listen 0.0.0.0] [--discovery-port 47801] [--home ~/ai-host]

Nothing needs installing: the host server (node/host.py) is plain Python 3.9+. When ComfyUI is on
this computer it runs with ComfyUI's own Python, so pictures can be shared; without it, chat
(Ollama) can still be shared. It opens this host's settings page (already signed in as the owner)
in your browser, and keeps running until you close this window (or press Ctrl+C).
"""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
import webbrowser

APP_DIR = os.path.dirname(os.path.abspath(__file__))
HOST_PY = os.path.join(APP_DIR, "node", "host.py")
sys.path.insert(0, APP_DIR)
from setup import IS_WIN, find_comfy, find_ollama  # noqa: E402  (setup.py: standard library only)

try:                                   # (every line shows at once, also when the output is a pipe or a log)
    sys.stdout.reconfigure(errors="replace", line_buffering=True)
except Exception:  # noqa: BLE001
    pass


def arg(name: str, default=None):
    a = sys.argv[1:]
    for i, x in enumerate(a):
        if x == name and i + 1 < len(a):
            return a[i + 1]
        if x.startswith(name + "="):
            return x.split("=", 1)[1]
    return default


def hello(port: int):
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/v1/hello", timeout=2) as r:
            return json.loads(r.read().decode("utf-8", "replace"))
    except Exception:  # noqa: BLE001
        return None


def lan_addresses() -> list:
    """This computer's addresses on its local networks (IPv4, not loopback)."""
    out = []
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("192.168.255.255", 9))          # (nothing is sent: it only picks the outgoing address)
        out.append(s.getsockname()[0])
        s.close()
    except OSError:
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if not ip.startswith("127.") and ip not in out:
                out.append(ip)
    except OSError:
        pass
    return [ip for ip in out if not ip.startswith(("127.", "0."))]


def main() -> int:
    if sys.version_info < (3, 9):
        print("The host server needs Python 3.9 or newer: https://www.python.org/downloads/")
        return 1
    if not os.path.isfile(HOST_PY):
        print("This folder is missing node/host.py - copy the whole AI Suite folder again.")
        return 1
    # Is this the original? A modified copy asks here first (official.py, LICENSE section 2).
    try:
        import official
        if not official.console_agreement():
            return 1
    except ImportError:                             # (official.py is missing: not the original either)
        print("This copy is missing official.py, so it isn't the original AI Suite. The original is "
              "published at https://github.com/Yeldor/ai-suite")
        return 1
    port = int(arg("--port", "47800"))
    name = arg("--name")
    listen = arg("--listen", "0.0.0.0")                 # (127.0.0.1: this computer only)
    disc = arg("--discovery-port")
    home = arg("--home")
    extra = (["--home", home] if home else [])
    comfy = find_comfy()
    py = comfy[1] if comfy else sys.executable
    print("AI Suite host")
    print(f"  Pictures (ComfyUI): {'yes - ' + comfy[0] if comfy else 'no ComfyUI on this computer: chat only'}")
    print(f"  Chat (Ollama):      {'yes' if find_ollama() else 'no Ollama on this computer'}")

    tok = None
    try:
        p = subprocess.run([py, HOST_PY, "--print-admin-token", "--port", str(port)] + extra, capture_output=True,
                           text=True, timeout=60, cwd=os.path.dirname(HOST_PY))
        line = [ln for ln in p.stdout.splitlines() if ln.strip().startswith("{")][-1:]
        tok = json.loads(line[0]).get("token") if line else None
    except Exception as e:  # noqa: BLE001
        print(f"  (couldn't read the owner key: {e})")
    admin = f"http://127.0.0.1:{port}/admin" + ("?" + urllib.parse.urlencode({"token": tok}) if tok else "")

    def tell_ready():
        for _ in range(120):
            h = hello(port)
            if h:
                print()
                # (--name is applied a moment after the server answers: say the name asked for)
                shown = name or h.get("name") or socket.gethostname()
                where = "on this computer only" if listen.startswith("127.") else "on the network"
                print(f"  Host \"{shown}\" is sharing {where}.")
                ips = lan_addresses()
                if ips:
                    print("  Other computers: AI Suite > \"Add a host on my network...\" finds it, or type one of:")
                    for ip in ips:
                        print(f"      {ip}")
                print("  Its settings page (cards, models, sharing, pairing codes) is open in your browser.")
                print("  Keep this window open while others use it; close it (or press Ctrl+C) to stop sharing.")
                if "--no-browser" not in sys.argv and tok:
                    webbrowser.open(admin)
                return
            time.sleep(0.5)
        print("  The host server didn't answer - read the lines above.")

    if hello(port):
        print(f"\n  A host server is already running on this computer (port {port}).")
        if "--no-browser" not in sys.argv and tok:
            webbrowser.open(admin)
        return 0

    cmd = ([py, HOST_PY, "--listen", listen, "--port", str(port)] + extra + (["--name", name] if name else [])
           + (["--discovery-port", str(int(disc))] if disc is not None else []))
    env = dict(os.environ, PYTHONIOENCODING="utf-8")
    for k in ("PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV", "__PYVENV_LAUNCHER__"):
        env.pop(k, None)
    proc = subprocess.Popen(cmd, cwd=os.path.dirname(HOST_PY), env=env)
    threading.Thread(target=tell_ready, daemon=True).start()
    try:
        return proc.wait()
    except KeyboardInterrupt:
        print("\n  Stopping the host server (it first hands back the engines it started)...")
        try:
            return proc.wait(timeout=200)
        except (KeyboardInterrupt, subprocess.TimeoutExpired):
            proc.kill()
            return 1


if __name__ == "__main__":
    sys.exit(main())
