#!/usr/bin/env python3
"""Update this copy of the AI Suite from its official GitHub Releases.

  python updater.py            check, and update when a newer official version is there (asks first)
  python updater.py --check    only say whether there is one

The hub calls check() at start (at most once a day, CHECK_EVERY) and shows "Update available" in its
footer; its Update button calls apply(). Where updates come from and why they can be trusted:

  - The newest Release of the original repo (official.OFFICIAL_URL): its zip for this edition (the
    full app, or the host-only one). Never raw files from a branch: a release is what the author
    signed.
  - The zip's OFFICIAL.json must be signed by the original author's release key (the public half is
    built into official.py) and every file in the zip must match it, before anything here changes.
    A tampered download, or something pretending to be GitHub, can't get a single file in.
  - Only files that changed are written; each one it replaces is kept in .update/backup-<tag>/ first,
    and everything is put back if any step fails. Program files the new version no longer has are
    removed (kept in the same backup). Settings, keys, chats and other user data are never in a
    release zip, so they're never touched.
  - When requirements.txt changed, the app's Python packages are installed again (pip, into .venv).
  - A git working copy (the author's) is never updated this way: git does that.

While the repo is private, the release can only be read with a GitHub sign-in: the GitHub CLI's
(gh auth token), when it's installed and signed in. Standard library only.
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile

APP_DIR = os.path.dirname(os.path.abspath(__file__))
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)
import official  # noqa: E402

REPO = urllib.parse.urlsplit(official.OFFICIAL_URL).path.strip("/")      # "Yeldor/ai-suite"
API = os.environ.get("AI_SUITE_UPDATE_API", "https://api.github.com")   # (tests point this elsewhere)
ZIP_ROOT = "AI Suite"
CHECK_EVERY = 24 * 3600
MAX_ZIP = 300 * 1024 * 1024
STAGE = os.path.join(APP_DIR, ".update")
CODES_RE = re.compile(r"<!--\s*ai-suite-codes:\s*full=([0-9a-f]{6,64})\s+host=([0-9a-f]{6,64})\s*-->")
_DIRECT = urllib.request.build_opener(urllib.request.ProxyHandler({}))


class UpdateError(Exception):
    pass


# ------------------------------------------------------------------ this copy
def edition(root: str = APP_DIR) -> str:
    return "full" if os.path.isfile(os.path.join(root, "suite.py")) else "host"


def is_git(root: str = APP_DIR) -> bool:
    return os.path.exists(os.path.join(root, ".git"))


def local_code(root: str = APP_DIR):
    """The version code of the release this copy came from (its OFFICIAL.json), or None."""
    try:
        with open(os.path.join(root, official.MANIFEST), encoding="utf-8") as f:
            rec = json.load(f)
        m = re.search(r"\(([0-9a-f]{6,64})\)", str(rec.get("version") or ""))
        return m.group(1) if m else None
    except (OSError, ValueError, AttributeError):
        return None


def _state_path() -> str:
    try:
        import osbits
        return os.path.join(osbits.app_data_dir(create=True), "update_check.json")
    except Exception:  # noqa: BLE001
        return os.path.join(STAGE, "update_check.json")


# ------------------------------------------------------------------ GitHub
def _token():
    """The GitHub CLI's sign-in, when there is one (only needed while the repo is private). Never logged."""
    for exe in ("gh", r"C:\Program Files\GitHub CLI\gh.exe", "/opt/homebrew/bin/gh", "/usr/local/bin/gh"):
        try:
            r = subprocess.run([exe, "auth", "token"], capture_output=True, text=True, timeout=10)
        except (OSError, subprocess.SubprocessError):
            continue
        tok = r.stdout.strip()
        if r.returncode == 0 and re.fullmatch(r"[A-Za-z0-9_]{20,255}", tok):
            return tok
    return None


def _get(url: str, token=None, accept="application/vnd.github+json", timeout: float = 20.0):
    h = {"Accept": accept, "User-Agent": "ai-suite-updater", "X-GitHub-Api-Version": "2022-11-28"}
    if token:
        h["Authorization"] = "Bearer " + token
    return _DIRECT.open(urllib.request.Request(url, headers=h), timeout=timeout)


def latest() -> dict:
    """The newest release: {tag, name, notes, codes: {full, host}, assets: {name: (id, url)}, token}."""
    url = f"{API}/repos/{REPO}/releases/latest"
    token = None
    try:
        r = _get(url)
    except urllib.error.HTTPError as e:
        if e.code not in (401, 403, 404):
            raise UpdateError(f"GitHub answered {e.code} when asked for the newest version.") from None
        token = _token()                              # a private repo: only with a GitHub sign-in
        if not token:
            raise UpdateError(f"The official repo ({official.OFFICIAL_URL}) can't be read from here: it isn't "
                              "public yet, and this computer isn't signed in to GitHub (GitHub CLI).") from None
        try:
            r = _get(url, token)
        except urllib.error.HTTPError as e2:
            raise UpdateError(f"GitHub answered {e2.code} when asked for the newest version.") from None
    except (urllib.error.URLError, OSError) as e:
        raise UpdateError(f"GitHub can't be reached right now ({getattr(e, 'reason', e)}).") from None
    with r:
        rel = json.loads(r.read().decode("utf-8"))
    body = str(rel.get("body") or "")
    m = CODES_RE.search(body)
    notes = CODES_RE.sub("", body).strip()
    return {"tag": rel.get("tag_name"), "name": rel.get("name") or rel.get("tag_name"), "notes": notes,
            "codes": {"full": m.group(1), "host": m.group(2)} if m else {},
            "assets": {a.get("name"): (a.get("id"), a.get("browser_download_url")) for a in rel.get("assets") or []},
            "token": token}


def _asset_for(rel: dict, ed: str):
    pat = re.compile(r"^AI-Suite-host-.*\.zip$" if ed == "host" else r"^AI-Suite-\d{4}-\d{2}-\d{2}\.zip$")
    for name, (aid, url) in rel["assets"].items():
        if name and pat.match(name):
            return name, aid, url
    return None


def _download(rel: dict, name: str, aid, url) -> bytes:
    """The asset's bytes. A private repo's asset is asked for through the API with the sign-in; GitHub
    then sends us to its file store, which must NOT get the sign-in (so that hop is made without it)."""
    try:
        if rel.get("token"):
            class _Stop(urllib.request.HTTPRedirectHandler):
                def redirect_request(self, *a, **k):
                    return None
            op = urllib.request.build_opener(urllib.request.ProxyHandler({}), _Stop)
            req = urllib.request.Request(f"{API}/repos/{REPO}/releases/assets/{aid}", headers={
                "Accept": "application/octet-stream", "User-Agent": "ai-suite-updater",
                "Authorization": "Bearer " + rel["token"]})
            try:
                resp = op.open(req, timeout=60)
            except urllib.error.HTTPError as e:
                if e.code not in (301, 302, 303, 307, 308):
                    raise
                resp = _DIRECT.open(urllib.request.Request(e.headers["Location"],
                                                           headers={"User-Agent": "ai-suite-updater"}), timeout=120)
        else:
            resp = _DIRECT.open(urllib.request.Request(url, headers={"User-Agent": "ai-suite-updater"}), timeout=120)
        with resp:
            data = resp.read(MAX_ZIP + 1)
    except (urllib.error.URLError, OSError) as e:
        raise UpdateError(f"Downloading {name} failed ({getattr(e, 'reason', e)}).") from None
    if len(data) > MAX_ZIP:
        raise UpdateError(f"{name} is bigger than an AI Suite release can be.")
    return data


# ------------------------------------------------------------------ checking
def check(force: bool = False) -> dict:
    """{"state": up_to_date | available | managed_by_git | unknown, "current", "latest", "notes", "why",
    "modified"} (remembered for CHECK_EVERY unless force)."""
    st = official.status()
    base = {"current": st.get("version"), "kind": st["kind"], "modified": st["kind"] == "modified",
            "url": official.OFFICIAL_URL + "/releases"}
    if is_git():
        return dict(base, state="managed_by_git", why="This copy is a git working copy: update it with git.")
    path = _state_path()
    if not force:
        try:
            with open(path, encoding="utf-8") as f:
                saved = json.load(f)
            if time.time() - float(saved.get("at") or 0) < CHECK_EVERY and saved.get("code") == local_code():
                return dict(base, **saved["result"])
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            pass
    try:
        rel = latest()
    except UpdateError as e:
        return dict(base, state="unknown", why=str(e))
    want = rel["codes"].get(edition())
    have = local_code()
    if have and want and have == want and st["kind"] == "official":
        res = {"state": "up_to_date", "latest": rel["tag"], "notes": "", "why": ""}
    elif _asset_for(rel, edition()) is None:
        res = {"state": "unknown", "latest": rel["tag"], "notes": "", "why": "The newest release has no zip for this edition."}
    else:
        res = {"state": "available", "latest": rel["tag"], "notes": rel["notes"][:4000], "why": ""}
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"at": time.time(), "code": have, "result": res}, f)
    except OSError:
        pass
    return dict(base, **res)


# ------------------------------------------------------------------ applying
def _verify_zip(data: bytes, ed: str) -> dict:
    """{rel path: bytes} of the release, after checking its signature and every file against it."""
    try:
        z = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        raise UpdateError("The download isn't a zip file.") from None
    files = {}
    for info in z.infolist():
        name = info.filename
        if info.is_dir():
            continue
        if not name.startswith(ZIP_ROOT + "/"):
            raise UpdateError("The download isn't an AI Suite release (unexpected files in it).")
        rel = name[len(ZIP_ROOT) + 1:]
        parts = rel.split("/")
        if not rel or rel.startswith("/") or ".." in parts or ":" in rel or "\\" in rel:
            raise UpdateError("The download has a file outside its own folder; it wasn't installed.")
        files[rel] = z.read(info)
    raw = files.get(official.MANIFEST)
    if raw is None:
        raise UpdateError("The download has no signed release record, so it wasn't installed.")
    try:
        rec = json.loads(raw.decode("utf-8"))
        import base64
        sig = base64.b64decode(rec.get("signature") or "")
    except (ValueError, AttributeError):
        raise UpdateError("The download's release record can't be read, so it wasn't installed.") from None
    if not official._verify(official._canonical(rec), sig):
        raise UpdateError("The download isn't signed by the original author, so it wasn't installed.")
    signed = dict(rec.get("files") or {})
    signed.update(rec.get("data") or {})
    for rel, digest in signed.items():
        if rel not in files or hashlib.sha256(files[rel]).hexdigest() != digest:
            raise UpdateError(f"{rel} in the download doesn't match its signed record, so nothing was installed.")
    if ("suite.py" in rec.get("files", {})) != (ed == "full"):
        raise UpdateError("The download is for the other edition (full app vs host only).")
    # Only what the signature covers is ever written (plus the record itself).
    return {rel: data for rel, data in files.items() if rel in signed or rel == official.MANIFEST}


def _mode_for(rel: str) -> int:
    return 0o755 if os.path.basename(rel) in ("AI Suite.command", "Start host.command", "ai-suite.sh",
                                              "start-host.sh", "setup.py", "start_host.py") else 0o644


def apply(progress=None, run_pip: bool = True, root: str = APP_DIR) -> dict:
    """Download, check and install the newest official version for this edition.
    {"ok": True, "version", "changed", "removed", "pip"} or {"ok": False, "error"}."""
    say = progress or (lambda _t: None)
    if is_git(root):
        return {"ok": False, "error": "This copy is a git working copy: update it with git."}
    ed = edition(root)
    try:
        say("Asking GitHub for the newest version…")
        rel = latest()
        asset = _asset_for(rel, ed)
        if asset is None:
            raise UpdateError("The newest release has no zip for this edition.")
        name, aid, url = asset
        say(f"Downloading {name}…")
        files = _verify_zip(_download(rel, name, aid, url), ed)
    except UpdateError as e:
        return {"ok": False, "error": str(e)}
    tag = re.sub(r"[^0-9A-Za-z._-]", "_", str(rel["tag"] or "new"))
    backup = os.path.join(root, ".update", f"backup-{tag}-{int(time.time())}")
    written, created, removed = [], [], []
    old_req = None
    try:
        with open(os.path.join(root, "requirements.txt"), "rb") as f:
            old_req = f.read()
    except OSError:
        pass
    say("Installing…")
    tmp = None
    try:
        for rel_path, data in sorted(files.items()):
            target = os.path.join(root, *rel_path.split("/"))
            try:
                with open(target, "rb") as f:
                    if f.read() == data:
                        continue
                exists = True
            except FileNotFoundError:
                exists = False
            if exists:
                b = os.path.join(backup, *rel_path.split("/"))
                os.makedirs(os.path.dirname(b), exist_ok=True)
                shutil.copy2(target, b)
            os.makedirs(os.path.dirname(target) or root, exist_ok=True)
            tmp = target + ".updating"
            with open(tmp, "wb") as f:
                f.write(data)
            if os.name != "nt":
                os.chmod(tmp, _mode_for(rel_path))
            os.replace(tmp, target)
            tmp = None
            (written if exists else created).append(rel_path)
        # program files the new version no longer has (kept in the backup)
        for rel_path in official.code_files(root):
            if rel_path not in files:
                src = os.path.join(root, *rel_path.split("/"))
                b = os.path.join(backup, *rel_path.split("/"))
                os.makedirs(os.path.dirname(b), exist_ok=True)
                shutil.move(src, b)
                removed.append(rel_path)
    except OSError as e:
        if tmp:                                            # the file that was being written
            try:
                os.remove(tmp)
            except OSError:
                pass
        for rel_path in written + removed:                 # put everything back
            b = os.path.join(backup, *rel_path.split("/"))
            try:
                shutil.copy2(b, os.path.join(root, *rel_path.split("/")))
            except OSError:
                pass
        for rel_path in created:
            try:
                os.remove(os.path.join(root, *rel_path.split("/")))
            except OSError:
                pass
        return {"ok": False, "error": f"Updating stopped and everything was put back as it was ({e.strerror or e})."}
    pip = None
    if run_pip and files.get("requirements.txt") is not None and files["requirements.txt"] != old_req:
        say("Installing the new Python packages…")
        pip = _pip(root)
    try:
        os.remove(_state_path())                           # check again next time
    except OSError:
        pass
    return {"ok": True, "version": rel["tag"], "changed": len(written) + len(created), "removed": len(removed),
            "pip": pip, "backup": backup if (written or removed) else None}


def _pip(root: str) -> dict:
    py = os.path.join(root, ".venv", "Scripts" if os.name == "nt" else "bin", "python.exe" if os.name == "nt" else "python")
    if not os.path.isfile(py):
        return {"ok": False, "why": "no .venv here (a ready-to-run copy brings its packages with it)"}
    try:
        r = subprocess.run([py, "-m", "pip", "install", "-q", "--disable-pip-version-check", "-r",
                            os.path.join(root, "requirements.txt")], capture_output=True, text=True, timeout=1800)
        return {"ok": r.returncode == 0, "why": (r.stderr or r.stdout)[-400:] if r.returncode else ""}
    except (OSError, subprocess.SubprocessError) as e:
        return {"ok": False, "why": str(e)}


# ------------------------------------------------------------------ restarting the hub
_WAIT_THEN_RUN = r'''
import os, subprocess, sys, time
pid = int(sys.argv[1])
end = time.time() + 120
if os.name == "nt":
    import ctypes
    h = ctypes.windll.kernel32.OpenProcess(0x00100000, False, pid)   # SYNCHRONIZE
    if h:
        ctypes.windll.kernel32.WaitForSingleObject(h, 120000)
        ctypes.windll.kernel32.CloseHandle(h)
else:
    while time.time() < end:
        try:
            os.kill(pid, 0)
        except OSError:
            break
        time.sleep(0.3)
time.sleep(1.0)
script = next((a for a in sys.argv[3:] if a.endswith(".py") and os.path.isfile(a)), None)
subprocess.Popen(sys.argv[2:], cwd=os.path.dirname(os.path.abspath(script)) if script else None)
'''


def restart_after_exit(argv: list | None = None) -> None:
    """Start this program again once this process has ended (the hub closes itself right after)."""
    argv = argv or [sys.executable] + [os.path.abspath(a) if a.endswith(".py") else a for a in sys.argv]
    kw = {}
    if os.name == "nt":
        kw["creationflags"] = 0x00000008 | 0x00000200          # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
    else:
        kw["start_new_session"] = True
    subprocess.Popen([sys.executable, "-c", _WAIT_THEN_RUN, str(os.getpid())] + argv,
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **kw)


# ------------------------------------------------------------------ console
def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    res = check(force=True)
    print(f"This copy: {official.label()}")
    if res["state"] == "managed_by_git":
        print(res["why"])
        return 0
    if res["state"] == "unknown":
        print("Couldn't check for a newer version: " + res["why"])
        return 1
    if res["state"] == "up_to_date":
        print(f"Up to date ({res.get('latest')}).")
        return 0
    print(f"A newer official version is available: {res.get('latest')}")
    if res.get("notes"):
        print(res["notes"])
    if "--check" in argv:
        return 0
    if res.get("modified"):
        print("This copy isn't the original: updating replaces its changed files with the official ones.")
    if not sys.stdin or not sys.stdin.isatty():
        print("Run it in a console to update (it asks first).")
        return 1
    if input("Update now? Type yes: ").strip().lower() not in ("yes", "y"):
        print("Not updated.")
        return 0
    r = apply(progress=print)
    if not r["ok"]:
        print(r["error"])
        return 1
    print(f"Updated to {r['version']} ({r['changed']} files changed, {r['removed']} removed). Start it again to use it.")
    if r.get("pip") and not r["pip"].get("ok"):
        print("Installing the new Python packages didn't work: run setup.py again. " + r["pip"].get("why", ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
