#!/usr/bin/env python3
"""browser_setup: let the browser extension (browser_ext/) start its helper (browser_host.py).

    python browser_setup.py             connect every browser found here
    python browser_setup.py --status    what is connected
    python browser_setup.py --remove    undo it

A browser starts a helper only when it is registered for this person, by name, for one extension ID.
Registering writes one small file (browser_native.json, in this folder on Windows; in each browser's own
NativeMessagingHosts folder on macOS and Linux) and, on Windows, one registry value per browser under
HKEY_CURRENT_USER. Nothing runs because of it until the extension's panel is opened. Standard library
only; the hub's "In your browser…" window uses it too.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys

APP_DIR = os.path.dirname(os.path.abspath(__file__))
EXT_DIR = os.path.join(APP_DIR, "browser_ext")
HOST = "com.aisuite.browser"
MANIFEST = os.path.join(APP_DIR, "browser_native.json")
IS_WIN, IS_MAC = os.name == "nt", sys.platform == "darwin"

# id, name, registry key (Windows), profile folder (macOS), profile folder (Linux), where the program is, its extensions page
BROWSERS = [
    ("edge", "Microsoft Edge", r"Software\Microsoft\Edge", "Microsoft Edge", "microsoft-edge",
     [r"%ProgramFiles(x86)%\Microsoft\Edge\Application\msedge.exe", r"%ProgramFiles%\Microsoft\Edge\Application\msedge.exe",
      "/Applications/Microsoft Edge.app", "microsoft-edge", "microsoft-edge-stable"], "edge://extensions"),
    ("chrome", "Google Chrome", r"Software\Google\Chrome", "Google/Chrome", "google-chrome",
     [r"%ProgramFiles%\Google\Chrome\Application\chrome.exe", r"%ProgramFiles(x86)%\Google\Chrome\Application\chrome.exe",
      r"%LocalAppData%\Google\Chrome\Application\chrome.exe", "/Applications/Google Chrome.app", "google-chrome", "google-chrome-stable"],
     "chrome://extensions"),
    ("brave", "Brave", r"Software\BraveSoftware\Brave-Browser", "BraveSoftware/Brave-Browser", "BraveSoftware/Brave-Browser",
     [r"%ProgramFiles%\BraveSoftware\Brave-Browser\Application\brave.exe", r"%LocalAppData%\BraveSoftware\Brave-Browser\Application\brave.exe",
      "/Applications/Brave Browser.app", "brave-browser", "brave"], "brave://extensions"),
    ("vivaldi", "Vivaldi", r"Software\Vivaldi", "Vivaldi", "vivaldi",
     [r"%LocalAppData%\Vivaldi\Application\vivaldi.exe", r"%ProgramFiles%\Vivaldi\Application\vivaldi.exe", "/Applications/Vivaldi.app", "vivaldi", "vivaldi-stable"],
     "vivaldi://extensions"),
    ("chromium", "Chromium", r"Software\Chromium", "Chromium", "chromium",
     [r"%LocalAppData%\Chromium\Application\chrome.exe", "/Applications/Chromium.app", "chromium", "chromium-browser"], "chrome://extensions"),
]


def extension_id() -> str:
    """The extension's ID: the first half of its public key's SHA-256, written with a-p."""
    with open(os.path.join(EXT_DIR, "manifest.json"), encoding="utf-8") as f:
        key = base64.b64decode(json.load(f)["key"])
    return "".join(chr(97 + int(c, 16)) for c in hashlib.sha256(key).hexdigest()[:32])


def extension_version() -> str:
    with open(os.path.join(EXT_DIR, "manifest.json"), encoding="utf-8") as f:
        return json.load(f)["version"]


def launcher() -> str:
    return os.path.join(APP_DIR, "browser-host.bat" if IS_WIN else "browser-host.sh")


def _program(b) -> str:
    for p in b[5]:
        if IS_WIN and p.startswith("%"):
            p = os.path.expandvars(p)
            if os.path.isfile(p):
                return p
        elif IS_MAC and p.startswith("/"):
            if os.path.isdir(p):
                return p
        elif not IS_WIN and not IS_MAC and "/" not in p and "\\" not in p:
            p = shutil.which(p)
            if p:
                return p
    return ""


def _folder(b) -> str:
    home = os.path.expanduser("~")
    root = os.path.join(home, "Library", "Application Support", b[3]) if IS_MAC else os.path.join(home, ".config", b[4])
    return os.path.join(root, "NativeMessagingHosts")


def _record() -> dict:
    return {"name": HOST, "description": "AI Suite: your own AI model in the browser", "path": launcher(), "type": "stdio",
            "allowed_origins": [f"chrome-extension://{extension_id()}/"]}


def _registered(b) -> str:
    """The registration file a browser would use, or ''."""
    if IS_WIN:
        import winreg
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, b[2] + r"\NativeMessagingHosts" + "\\" + HOST) as k:
                return winreg.QueryValueEx(k, "")[0]
        except OSError:
            return ""
    p = os.path.join(_folder(b), HOST + ".json")
    return p if os.path.isfile(p) else ""


def _points_here(path: str) -> bool:
    try:
        with open(path, encoding="utf-8") as f:
            r = json.load(f)
        return os.path.normcase(r["path"]) == os.path.normcase(launcher()) and r["allowed_origins"] == _record()["allowed_origins"]
    except (OSError, ValueError, KeyError, TypeError):
        return False


def _write(path: str) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path + ".tmp", "w", encoding="utf-8") as f:
        json.dump(_record(), f, indent=2)
    os.replace(path + ".tmp", path)


def connect(only=None) -> list:
    """Register the helper with every browser found (or the ids in `only`). [{"id", "name", "ok"}]."""
    if not IS_WIN:
        os.chmod(launcher(), os.stat(launcher()).st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    out = []
    for b in BROWSERS:
        if (b[0] not in only) if only else not _program(b):
            continue
        try:
            if IS_WIN:
                import winreg
                _write(MANIFEST)
                with winreg.CreateKey(winreg.HKEY_CURRENT_USER, b[2] + r"\NativeMessagingHosts" + "\\" + HOST) as k:
                    winreg.SetValueEx(k, "", 0, winreg.REG_SZ, MANIFEST)
            else:
                _write(os.path.join(_folder(b), HOST + ".json"))
            out.append({"id": b[0], "name": b[1], "ok": _points_here(_registered(b))})
        except OSError as e:
            out.append({"id": b[0], "name": b[1], "ok": False, "error": str(e)})
    return out


def disconnect() -> list:
    """Take the helper out of every browser. The names it was taken out of."""
    gone = []
    for b in BROWSERS:
        if not _registered(b):
            continue
        try:
            if IS_WIN:
                import winreg
                winreg.DeleteKey(winreg.HKEY_CURRENT_USER, b[2] + r"\NativeMessagingHosts" + "\\" + HOST)
            else:
                os.remove(os.path.join(_folder(b), HOST + ".json"))
            gone.append(b[1])
        except OSError:
            pass
    if os.path.isfile(MANIFEST):
        os.remove(MANIFEST)
    return gone


def status() -> dict:
    """What the hub's window shows: each browser here, and whether it is connected to this copy."""
    rows = []
    for b in BROWSERS:
        prog, reg = _program(b), _registered(b)
        if prog or reg:
            rows.append({"id": b[0], "name": b[1], "installed": bool(prog), "connected": bool(reg) and _points_here(reg),
                         "elsewhere": bool(reg) and not _points_here(reg), "page": b[6]})
    return {"browsers": rows, "folder": EXT_DIR, "id": extension_id(), "version": extension_version(),
            "ready": os.path.isfile(launcher()) and os.path.isfile(os.path.join(EXT_DIR, "manifest.json"))}


def open_extensions_page(browser_id: str) -> bool:
    """Open a browser on its own extensions page (a person's click in the hub)."""
    b = next((x for x in BROWSERS if x[0] == browser_id), None)
    prog = _program(b) if b else ""
    if not prog:
        return False
    try:
        cmd = ["open", "-a", prog, b[6]] if IS_MAC else [prog, b[6]]
        subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return True
    except OSError:
        return False


def main(argv: list) -> int:
    if "--status" in argv:
        s = status()
        for r in s["browsers"]:
            print(f"  {r['name']}: " + ("connected" if r["connected"] else "connected to another copy of AI Suite" if r["elsewhere"] else "not connected"))
        if not s["browsers"]:
            print("  No supported browser found (Edge, Chrome, Brave, Vivaldi, Chromium).")
        return 0
    if "--remove" in argv:
        gone = disconnect()
        print("Taken out of: " + (", ".join(gone) if gone else "nothing was connected"))
        return 0
    done = connect()
    if not done:
        print("No supported browser found (Edge, Chrome, Brave, Vivaldi, Chromium).")
        return 1
    for r in done:
        print(f"  {r['name']}: " + ("connected" if r["ok"] else "couldn't connect: " + r.get("error", "it didn't stay registered")))
    print("\nThen, once per browser:\n"
          "  1. Open its extensions page (edge://extensions or chrome://extensions)\n"
          "  2. Turn on Developer mode\n"
          "  3. Load unpacked, and choose this folder:\n"
          f"     {EXT_DIR}\n")
    return 0 if all(r["ok"] for r in done) else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
