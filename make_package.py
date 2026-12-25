#!/usr/bin/env python3
"""Build the install file to give someone else - one zip for Windows, macOS and Linux.

    python make_package.py                 -> dist/AI-Suite-<version>.zip       (the whole app)
    python make_package.py --host-only     -> dist/AI-Suite-host-<version>.zip  (only "Start host": share cards)
    python make_package.py --with-thumbs   (also Visual Builder's template pictures, about 126 MB)
    python make_package.py --ready [SYSTEM] -> dist/AI-Suite-<version>-<System>.zip: ready to run, with its
                                           own Python and libraries (offline.py) - nothing to install, no
                                           internet. SYSTEM: windows-x64 | mac-arm64 | mac-x64 | linux-x64
                                           (default: this computer's). Works with --host-only too.

The AI Suite does the same from its hub ("Give AI Suite to someone…", suite.py -> build()), so every copy
can hand on the version it runs. The version is the date of the newest file that goes in plus a short code
over all of them, so two copies with the same files say the same version.

Only the files listed below go in - never .env, nodes.json, chats, settings, axioms / dogmas, models,
.venv, builds or backups. Then every file put in is scanned for this computer's private details (the
values in .env, the keys in nodes.json and the host's owner key, this computer's user and machine
name): if any is found, the zip is deleted and the build stops, naming the file.
"""
from __future__ import annotations

import glob
import hashlib
import json
import base64
import os
import re
import sys
import time
import zipfile

APP = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, APP)
import official  # noqa: E402  (OFFICIAL.json: the signed record of an original release)
ROOT = "AI Suite"                                     # the folder inside the zip

APP_FILES = [
    # read first (they come first in the zip, so they're on top when it's opened)
    "START HERE.txt", "Getting Started.pdf", "README.md", "LICENSE",
    "docs/manual-eli5.md", "docs/manual-in-depth.md",
    # is this the original? (official.py: the signed release record, the agreement for modified copies)
    "official.py", "updater.py",
    # the hub, Visual Builder, the host list and its settings, Bootleg Claude
    "suite.py", "compute_nodes.py", "hosts_ui.py", "visual_builder.py", "vb_app.js", "gui.py", "host_link.py",
    "config.py", "conversations.py", "diagnose.py", "dogmas.py", "hf_discover.py", "model_manager.py",
    "model_registry.py", "model_updates.py", "router.py", "ssh_tunnel.py", "switching_agent.py", "theme.py",
    "workspace.py", "commands.py", "run.py", "run_interactive.py", "osbits.py", "research.py", "attachments.py",
    # these, so the copy they get can be handed on too (ready to run: offline.py)
    "make_package.py", "offline.py",
    # setting up and starting
    "setup.py", "start_host.py", "requirements.txt", ".env.example",
    "AI Suite.bat", "Bootleg Claude.bat", "Start host.bat", "AI Suite.command", "Start host.command",
    "ai-suite.sh", "start-host.sh",
]
CODE_DIRS = ["brains", "core", "tools"]                # their *.py files
# the side panel for Edge / Chrome, its helper and how it's registered
BROWSER_FILES = ["browser_host.py", "browser_agent.py", "browser_setup.py", "browser-host.bat", "browser-host.sh"] + [
    f"browser_ext/{f}" for f in ("manifest.json", "background.js", "browser.js", "bubble.css", "bubble.html", "bubble.js",
                                 "page.js", "panel.css", "panel.html", "panel.js", "rules.js",
                                 "icons/16.png", "icons/32.png", "icons/48.png", "icons/128.png")]
NODE_FILES = ["agent.py", "gpus.py", "vb_common.py", "appspecs.json", "host.py", "share.py",
              "host_ui/admin.html", "host_ui/overlay.js", "host_ui/waiting.html", "host_ui/join.html",
              "tlsconn.py"]
VB_FILES = ["vb_ui/index.html", "vb_ui/wait.html"]
HOST_ONLY = ["START HERE.txt", "Getting Started.pdf", "LICENSE", "docs/manual-eli5.md", "docs/manual-in-depth.md",
             "official.py", "updater.py", "start_host.py", "setup.py",
             "Start host.bat", "Start host.command", "start-host.sh"]
EXECUTABLE = {"AI Suite.command", "Start host.command", "ai-suite.sh", "start-host.sh", "browser-host.sh", "setup.py", "start_host.py"}
TEXT_EXT = {".py", ".js", ".html", ".json", ".txt", ".md", ".bat", ".command", ".sh", ".example", ".css"}
THUMBS_DIR = os.path.join("vb_ui", "thumbs")
VERSION_FILE = "VERSION.txt"      # written into every package: "<date> <code>" (see version())


def file_list(host_only: bool, thumbs: bool) -> list:
    files = [os.path.join("node", f) for f in NODE_FILES]
    if host_only:
        return HOST_ONLY + files
    files = APP_FILES + files + VB_FILES + BROWSER_FILES
    for d in CODE_DIRS:
        files += sorted(os.path.relpath(p, APP) for p in glob.glob(os.path.join(APP, d, "*.py")))
    if thumbs:
        files += thumb_files()
    return files


def thumb_files() -> list:
    return sorted(os.path.relpath(p, APP) for p in glob.glob(os.path.join(APP, THUMBS_DIR, "*")) if os.path.isfile(p))


def version(host_only: bool = False) -> dict:
    """{"date": newest file's day (YYYY-MM-DD), "code": 8 hex over every file's name and bytes, "label"}
    for what would go in (template pictures left out: they don't change the app)."""
    h, newest = hashlib.sha256(), 0.0
    for rel in file_list(host_only, False):
        path = os.path.join(APP, rel)
        try:
            data = open(path, "rb").read()
            newest = max(newest, os.path.getmtime(path))
        except OSError:
            data = b""
        h.update(rel.replace(os.sep, "/").encode() + b"\0" + data + b"\0")
    date = time.strftime("%Y-%m-%d", time.localtime(newest or time.time()))
    code = h.hexdigest()[:8]
    # A copy made from a package keeps the package's date while its files are unchanged (some unzip
    # tools give every file the day it was unzipped, which would make the same version look newer).
    try:
        old_date, old_code = open(os.path.join(APP, VERSION_FILE), encoding="utf-8").read().split()[:2]
        if old_code == code and re.fullmatch(r"\d{4}-\d{2}-\d{2}", old_date):
            date = old_date
    except (OSError, ValueError):
        pass
    return {"date": date, "code": code, "label": f"{date} ({code})"}


def file_name(host_only: bool = False, ver: dict | None = None, ready: str | None = None) -> str:
    ver = ver or version(host_only)
    end = ""
    if ready:
        import offline
        end = "-" + offline.TARGETS[ready]["file"]
    return f"AI-Suite{'-host' if host_only else ''}-{ver['date']}{end}.zip"


def instructions(name: str, host_only: bool = False, ready: str | None = None) -> str:
    """What the person who gets the file does - short, for a message or the zip's comment."""
    if ready:
        return ready_instructions(name, host_only, ready)
    if host_only:
        start = ("  Windows: double-click  Start host.bat\n"
                 "  Mac:     right-click  Start host.command > Open  (the first time; then double-click)\n"
                 "  Linux:   in a terminal in that folder:  ./start-host.sh\n"
                 "It opens its settings page in the browser; make pairing codes there (Computers).")
        what = "lets other computers on your network use this computer's graphics cards"
    else:
        start = ("  Windows: double-click  AI Suite.bat\n"
                 "  Mac:     right-click  AI Suite.command > Open  (the first time; then double-click)\n"
                 "  Linux:   in a terminal in that folder:  ./ai-suite.sh\n"
                 "The first start sets everything up (a few minutes, needs internet).")
        what = "chat with AI and make pictures on your own graphics cards, or another computer's on your network"
    return (f"How to install AI Suite ({what})\n"
            f"1. Unzip {name}  (Windows: right-click > Extract All. Mac: double-click it.)\n"
            f"2. If this computer has no Python 3.9 or newer, install it from https://www.python.org/downloads/\n"
            f"   (Windows: tick \"Add python.exe to PATH\" in the installer.)\n"
            f"3. Open the \"AI Suite\" folder and start it:\n{start}\n"
            f"More help: \"START HERE.txt\" and \"Getting Started.pdf\" in that folder.\n"
            f"Works on Windows, macOS and Linux.")


def ready_instructions(name: str, host_only: bool, ready: str) -> str:
    """The steps for a ready-to-run file: one system, nothing to install, no internet."""
    import offline
    t = offline.TARGETS[ready]
    app = "Start host" if host_only else "AI Suite"
    if t["os"] == "windows":
        start = (f"   Double-click  {app}.bat\n"
                 f"   If Windows asks whether to run it, choose Run (or More info > Run anyway).")
        unzip = "right-click it > Extract All"
        later = "" if host_only else " It can add a desktop shortcut for next time."
    elif t["os"] == "mac":
        start = (f"   Right-click  {app}.command  and choose Open, then Open again (the first time only).\n"
                 f"   If macOS still won't open it: System Settings > Privacy & Security > Open Anyway.")
        unzip = "double-click it"
        later = "" if host_only else f" After that, double-click {app}.command (or keep it in the Dock)."
    else:
        start = f"   In a terminal in that folder:  ./{'start-host.sh' if host_only else 'ai-suite.sh'}"
        unzip = "unzip it, or open it with your file manager"
        later = "" if host_only else " It adds AI Suite to your app menu for next time."
    what = ("lets other computers on your network use this computer's graphics cards" if host_only else
            "chat with AI and make pictures on your own graphics cards, or another computer's on your network")
    first = ("It shares until you close its window; make pairing codes on its settings page (Computers)." if host_only
             else "The first start takes a few seconds and needs no internet." + later)
    return (f"How to install AI Suite ({what})\n"
            f"This file is for {t['label']} and has everything in it: no Python, nothing to download.\n"
            f"1. Unzip {name}  ({unzip}).\n"
            f"2. Open the \"AI Suite\" folder and start it:\n{start}\n"
            f"{first}\n"
            f"More help: \"START HERE.txt\" and \"Getting Started.pdf\" in that folder.")


def ready_targets() -> list:
    """The systems a ready-to-run file can be made for, this computer's first: whether everything for it is
    already here (no download) and roughly how big the file is."""
    try:
        import offline
    except ImportError:
        return []
    mine = offline.this_target()
    out = []
    for key, t in offline.TARGETS.items():
        try:
            st = offline.status(key)
        except Exception:  # noqa: BLE001
            st = {"ready": False, "own": False}
        out.append({"key": key, "label": t["label"], "mine": key == mine, "here": st["ready"],
                    "mb": t.get("mb"), "host_mb": t.get("host_mb")})
    out.sort(key=lambda r: not r["mine"])
    return out


def info() -> dict:
    """What the hub's "Give AI Suite to someone" panel shows before anything is made."""
    full, host = version(False), version(True)
    thumbs = thumb_files()
    thumbs_mb = sum(os.path.getsize(os.path.join(APP, f)) for f in thumbs) / 1e6
    missing = [f for f in file_list(False, False) if not os.path.isfile(os.path.join(APP, f))]
    return {
        "version": full["label"], "host_version": host["label"],
        "name": file_name(False, full), "host_name": file_name(True, host),
        "instructions": instructions(file_name(False, full)),
        "host_instructions": instructions(file_name(True, host), host_only=True),
        "thumbs": bool(thumbs), "thumbs_mb": round(thumbs_mb),
        "complete": not missing, "missing": missing,
        "ready": ready_targets(),
        # every choice's file name and steps: choices[""|system]["full"|"host"] = {"name", "steps"}
        "choices": {key: {kind: {"name": file_name(kind == "host", host if kind == "host" else full, key or None),
                                 "steps": instructions(file_name(kind == "host", host if kind == "host" else full,
                                                                 key or None), kind == "host", key or None)}
                          for kind in ("full", "host")}
                    for key in [""] + [r["key"] for r in ready_targets()]},
    }


def private_strings() -> list:
    """[(where it comes from, value)]: this computer's private details, so none can slip into a package -
    values from .env, the keys in nodes.json, the host's owner key, the user and machine names. Read here
    only, never printed (a hit names where the detail comes from, not the detail). Values under 6
    characters and local addresses are left out: they are ordinary words in the code."""
    found = []

    def add(label, v):
        v = (v or "").strip()
        if len(v) >= 6 and not re.search(r"localhost|127\.0\.0\.1|^~/|^https?://$", v, re.I):
            found.append((label, v))
    env = os.path.join(APP, ".env")
    if os.path.isfile(env):
        for line in open(env, encoding="utf-8", errors="replace"):
            m = re.match(r"\s*([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)", line)
            if m and re.search(r"KEY|TOKEN|SECRET|PASS|HOST|USER", m.group(1)):
                # (an inline comment starts at a "#" with space - or nothing - before it: "KEY=   # TODO" is empty)
                add(".env " + m.group(1), re.split(r"(?:^|\s)#", m.group(2), maxsplit=1)[0].strip().strip('"').strip("'"))
    try:
        nodes = json.load(open(os.path.join(APP, "nodes.json"), encoding="utf-8"))
        for n in nodes.get("nodes", []):
            for k in ("token", "url", "host_id", "host", "user"):
                if isinstance(n.get(k), str):
                    add(f"nodes.json {n.get('id')}.{k}", n[k])
    except (OSError, ValueError, AttributeError):
        pass
    try:
        add("the host's owner key", open(os.path.join(os.path.expanduser("~"), "ai-host", "admin_token"),
                                         encoding="utf-8").read())
    except OSError:
        pass
    for k in ("USERNAME", "USER", "COMPUTERNAME"):
        add("this computer's " + k, os.environ.get(k))
    return found


def _hit(text: str, value: str) -> bool:
    """Is the value in the text as a whole word (short values) or anywhere (long keys and tokens)?"""
    v = value.lower()
    if len(v) >= 16:
        return v in text
    return re.search(r"(?<![a-z0-9])" + re.escape(v) + r"(?![a-z0-9])", text) is not None


def _kept_record(code: dict):
    """This copy's own OFFICIAL.json when it is signed by the original author and lists exactly these
    program files with these bytes (an official copy handed on unchanged), else None."""
    try:
        with open(os.path.join(APP, official.MANIFEST), encoding="utf-8") as f:
            rec = json.load(f)
        sig = base64.b64decode(rec.get("signature") or "")
        if rec.get("files") == code and official._verify(official._canonical(rec), sig):
            return rec
    except (OSError, ValueError, AttributeError, TypeError):
        pass
    return None


def build(out: str | None = None, host_only: bool = False, thumbs: bool = False, ready: str | None = None,
          progress=None, release: str | None = None) -> dict:
    """Make the zip. out: where (default dist/<file name>). ready: a system (offline.TARGETS) to make it
    ready to run on - its own Python and libraries go in (downloaded the first time for that system).
    progress(text): plain-words progress for the slow parts. Answers {"ok": True, "path", "name", "size",
    "files", "version", "instructions"} or {"ok": False, "error": plain words}. The zip is written next to
    `out` under another name first, so a stopped build never leaves a half file or replaces a good one."""
    progress = progress or (lambda _t: None)
    files = file_list(host_only, thumbs)
    missing = [f for f in files if not os.path.isfile(os.path.join(APP, f))]
    if missing:
        return {"ok": False, "missing": missing,
                "error": "These files are missing from this copy, so no install file was made: " + ", ".join(missing)}
    ver = version(host_only)
    runtime = None
    if ready:
        try:
            import offline
            runtime = offline.prepare(ready, packages=not host_only, progress=progress)
        except (ImportError, KeyError):
            return {"ok": False, "error": "This copy can't make ready-to-run files (offline.py is missing)."}
        except RuntimeError as e:
            return {"ok": False, "error": str(e)}
    if not out:
        os.makedirs(os.path.join(APP, "dist"), exist_ok=True)
        out = os.path.join(APP, "dist", file_name(host_only, ver, ready))
    out = os.path.abspath(out)
    name = os.path.basename(out)
    how = instructions(name, host_only, ready)
    progress("Packing the app")
    part = out + ".part"
    secrets = private_strings()
    hits = []
    code = {}                                     # program file -> sha256, for OFFICIAL.json (official.py)
    other = {}                                    # every other file of the zip -> sha256 (signed too: the updater
                                                  # writes only signed files)
    try:
        with zipfile.ZipFile(part, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as z:
            z.comment = (how + f"\nVersion {ver['label']}.").encode("utf-8")[:60000]
            for rel in files:
                path = os.path.join(APP, rel)
                data = open(path, "rb").read()
                if os.path.splitext(rel)[1].lower() in TEXT_EXT or rel.endswith(".bat"):
                    text = data.decode("utf-8", "replace").lower()
                    for label, s in secrets:
                        if _hit(text, s):
                            hits.append(f"{rel}  (holds {label})")
                            break
                arc = ROOT + "/" + rel.replace(os.sep, "/")
                info_ = zipfile.ZipInfo(arc, date_time=time.localtime(os.path.getmtime(path))[:6])
                info_.create_system = 3                   # (unix permissions, which macOS / Linux unzip honour)
                info_.external_attr = ((0o100755 if os.path.basename(rel) in EXECUTABLE else 0o100644) & 0xFFFF) << 16
                info_.compress_type = zipfile.ZIP_DEFLATED
                z.writestr(info_, data)
                (code if official.is_code(rel) else other)[rel.replace(os.sep, "/")] = hashlib.sha256(data).hexdigest()
            vinfo = zipfile.ZipInfo(ROOT + "/" + VERSION_FILE, date_time=time.localtime()[:6])
            vinfo.create_system, vinfo.external_attr = 3, (0o100644 & 0xFFFF) << 16
            vtext = f"{ver['date']} {ver['code']}\n"
            z.writestr(vinfo, vtext, compress_type=zipfile.ZIP_DEFLATED)
            other[VERSION_FILE] = hashlib.sha256(vtext.encode()).hexdigest()
            # Is it the original? Signed here when this computer holds the original author's release key;
            # an official copy handed on unchanged keeps its own signed record; anything else gets none
            # (and asks its user to agree that it isn't the original, LICENSE section 2).
            rec = official.make_record(code, ver["label"], release=release, data=other) or _kept_record(code)
            if rec is not None:
                oinfo = zipfile.ZipInfo(ROOT + "/" + official.MANIFEST, date_time=time.localtime()[:6])
                oinfo.create_system, oinfo.external_attr = 3, (0o100644 & 0xFFFF) << 16
                z.writestr(oinfo, json.dumps(rec, indent=1), compress_type=zipfile.ZIP_DEFLATED)
            if runtime and not hits:
                import offline
                offline.add_to_zip(z, runtime, ROOT, progress)
        if hits:
            os.remove(part)
            return {"ok": False, "hits": hits,
                    "error": ("Stopped: these files hold one of this computer's private details (from .env, "
                              "nodes.json, the owner key, or the user / machine name), so no install file was "
                              "made: " + "; ".join(hits))}
        os.replace(part, out)
    except OSError as e:
        try:
            os.remove(part)
        except OSError:
            pass
        return {"ok": False, "error": f"Couldn't write the install file there: {e.strerror or e}"}
    return {"ok": True, "path": out, "name": name, "folder": os.path.dirname(out), "size": os.path.getsize(out),
            "files": len(files), "version": ver["label"], "instructions": how}


def main(argv: list) -> int:
    ready = None
    if "--ready" in argv:
        import offline
        i = argv.index("--ready")
        nxt = argv[i + 1] if i + 1 < len(argv) else ""
        ready = nxt if nxt in offline.TARGETS else offline.this_target()
        if not ready:
            print("Say which system: --ready " + " | ".join(offline.TARGETS))
            return 2
    r = build(host_only="--host-only" in argv, thumbs="--with-thumbs" in argv, ready=ready,
              progress=(lambda t: print("  " + t, flush=True)) if ready else None)
    if not r["ok"]:
        print(r["error"].replace(": ", ":\n  ", 1).replace("; ", "\n  "))
        return 1
    print(f"Made {r['path']}  ({r['size'] / 1e6:.1f} MB, {r['files']} files, version {r['version']}, "
          f"scanned for private details: none)")
    print("Give that one file. They unzip it and read \"START HERE.txt\".\n")
    print(r["instructions"])
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
