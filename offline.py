"""Ready-to-run install files: AI Suite with its own Python and every library it needs, for a computer
that has neither Python nor internet.

Whoever makes one (the hub's "Give AI Suite to someone…", or make_package.py --ready <system>) needs
internet once per system. This computer then keeps, in its app-data folder (runtimes/):
  - a portable Python for that system (python-build-standalone, the same builds uv uses), and
  - the app's libraries for that system, installed by uv. uv can fetch another system's libraries
    (a Mac's, on this PC), which pip can't do reliably; it is downloaded here once too.
The next file for the same system is then made without downloading anything. A copy that was itself
installed from a ready-to-run file makes one for its own system with no internet at all: it hands on
its own Python.

In the zip, that Python sits where the app already looks for its own, .venv - Windows:
.venv\\Scripts\\python.exe with the standard library in .venv\\Lib; macOS / Linux: .venv/bin/python with
.venv/lib/python3.12 - so every launcher and every lookup works unchanged. It isn't a virtual
environment (there's no pyvenv.cfg): Python finds its library by looking up from where it runs.
Two files mark it: .venv/ai-suite-runtime.json (what it is) and .venv/first-run (the launcher runs
setup.py once with it - nothing to download, then the shortcut and the network notes - which deletes
the file).
"""
from __future__ import annotations

import hashlib
import json
import os
import platform
import shutil
import stat
import subprocess
import sys
import tarfile
import time
import urllib.request
import zipfile

APP = os.path.dirname(os.path.abspath(__file__))
PY_TAG, PY_VERSION, PY_MINOR = "20261110", "3.12.16", "3.12"      # python-build-standalone release
PY_URL = ("https://github.com/astral-sh/python-build-standalone/releases/download/{tag}/"
          "cpython-{ver}+{tag}-{triple}-install_only_stripped.tar.gz")
UV_URL = "https://github.com/astral-sh/uv/releases/latest/download/{asset}"
MARKER = "ai-suite-runtime.json"
FIRST_RUN = "first-run"

# mb / host_mb: about how big the file is (measured 2026-11-23: the whole app / only lending cards).
TARGETS = {
    "windows-x64": {"label": "Windows", "file": "Windows", "triple": "x86_64-pc-windows-msvc", "os": "windows",
                    "mb": 51, "host_mb": 15},
    "mac-arm64": {"label": "Mac with an Apple chip (M1 or newer)", "file": "Mac-Apple-chip",
                  "triple": "aarch64-apple-darwin", "os": "mac", "mb": 66, "host_mb": 23},
    "mac-x64": {"label": "Mac with an Intel chip", "file": "Mac-Intel", "triple": "x86_64-apple-darwin", "os": "mac",
                "mb": 66, "host_mb": 23},
    "linux-x64": {"label": "Linux (64-bit PC)", "file": "Linux", "triple": "x86_64-unknown-linux-gnu", "os": "linux",
                  "mb": 280, "host_mb": 31},
}

# Parts of Python an app never runs: headers and build files, the Tk toolkit, IDLE, the test suite.
_SKIP_DIRS = {"include", "libs", "share", "Scripts", "tcl", "test", "tests", "idlelib", "turtledemo",
              "tkinter", "__pycache__", "pkgconfig"}
_SKIP_SITE = {"bin", "__pycache__", "PyObjCTest"}      # (scripts made for another system; pyobjc's own tests)
# Only ready-made packages (wheels): building one here would need that system's compiler, and uv then picks
# the newest version that has a wheel for it (cryptography for Intel Macs, for one). These few are plain
# Python with no wheel at all, so they're built - which works on any system.
_UV_FLAGS = ["--only-binary", ":all:", "--no-binary", "proxy-tools"]


def _noop(_text: str) -> None:
    pass


def this_target() -> str | None:
    """This computer's system, as a TARGETS key (None: one there's no ready-to-run file for)."""
    m = platform.machine().lower()
    arm = m in ("arm64", "aarch64")
    if sys.platform == "win32":
        return None if arm else "windows-x64"
    if sys.platform == "darwin":
        return "mac-arm64" if arm else "mac-x64"
    if sys.platform.startswith("linux") and m in ("x86_64", "amd64"):
        return "linux-x64"
    return None


def cache_dir() -> str:
    try:
        import osbits
        base = osbits.app_data_dir()
    except Exception:  # noqa: BLE001 - make_package.py run on its own
        base = os.path.join(os.path.expanduser("~"), ".ai-suite")
    d = os.path.join(base, "runtimes")
    os.makedirs(d, exist_ok=True)
    return d


def requirements(target: str) -> list:
    """requirements.txt for that system (without the build tool; Linux draws its window with Qt)."""
    out = []
    with open(os.path.join(APP, "requirements.txt"), encoding="utf-8") as f:
        for line in f:
            line = line.split("#", 1)[0].strip()
            if not line or line.lower().startswith("pyinstaller"):
                continue
            if TARGETS[target]["os"] == "linux" and line.lower().startswith("pywebview"):
                line = "pywebview[qt]" + line[len("pywebview"):]
            out.append(line)
    return out


def own_runtime() -> dict | None:
    """This copy's own bundled Python (it was installed from a ready-to-run file), or None."""
    try:
        with open(os.path.join(APP, ".venv", MARKER), encoding="utf-8") as f:
            m = json.load(f)
        return m if isinstance(m, dict) and m.get("target") in TARGETS else None
    except (OSError, ValueError):
        return None


def _key(target: str) -> str:
    return hashlib.sha256(json.dumps([target, PY_TAG, PY_VERSION, requirements(target), _UV_FLAGS]).encode()
                          ).hexdigest()[:12]


def status(target: str) -> dict:
    """Is everything for that system already here? {"ready": bool, "own": bool}"""
    own = own_runtime()
    if own and own.get("target") == target and own.get("packages"):
        return {"ready": True, "own": True}
    d = cache_dir()
    tar = os.path.join(d, "downloads", os.path.basename(PY_URL.format(tag=PY_TAG, ver=PY_VERSION,
                                                                       triple=TARGETS[target]["triple"])))
    return {"ready": os.path.isfile(tar) and os.path.isfile(os.path.join(d, f"{target}-{_key(target)}", "ok.json")),
            "own": False}


def _download(url: str, dest: str, what: str, progress) -> str:
    if os.path.isfile(dest):
        return dest
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    part = dest + ".part"
    req = urllib.request.Request(url, headers={"User-Agent": "AI-Suite"})
    with urllib.request.urlopen(req, timeout=60) as r, open(part, "wb") as f:   # noqa: S310 - fixed https URLs
        total = int(r.headers.get("Content-Length") or 0)
        got, last = 0, 0.0
        while True:
            chunk = r.read(1 << 20)
            if not chunk:
                break
            f.write(chunk)
            got += len(chunk)
            if time.time() - last > 0.4:
                last = time.time()
                progress(f"Downloading {what}: {got / 1e6:.0f} of {total / 1e6:.0f} MB" if total
                         else f"Downloading {what}: {got / 1e6:.0f} MB")
    os.replace(part, dest)
    return dest


def _uv(progress) -> str:
    """uv for THIS computer (kept in runtimes/uv)."""
    m = platform.machine().lower()
    arch = "aarch64" if m in ("arm64", "aarch64") else "x86_64"
    if sys.platform == "win32":
        asset, exe = f"uv-{arch}-pc-windows-msvc.zip", "uv.exe"
    elif sys.platform == "darwin":
        asset, exe = f"uv-{arch}-apple-darwin.tar.gz", "uv"
    else:
        asset, exe = f"uv-{arch}-unknown-linux-gnu.tar.gz", "uv"
    d = os.path.join(cache_dir(), "uv")
    path = os.path.join(d, exe)
    if os.path.isfile(path):
        return path
    arc = _download(UV_URL.format(asset=asset), os.path.join(cache_dir(), "downloads", asset), "the installer (uv)",
                    progress)
    os.makedirs(d, exist_ok=True)
    if asset.endswith(".zip"):
        with zipfile.ZipFile(arc) as z:
            name = next(n for n in z.namelist() if os.path.basename(n) == exe)
            with z.open(name) as src, open(path, "wb") as dst:
                shutil.copyfileobj(src, dst)
    else:
        with tarfile.open(arc) as t:
            mem = next(x for x in t.getmembers() if os.path.basename(x.name) == exe and x.isfile())
            with t.extractfile(mem) as src, open(path, "wb") as dst:
                shutil.copyfileobj(src, dst)
        os.chmod(path, 0o755)
    return path


def _rmtree(path: str) -> None:
    def onerr(func, p, _exc):
        try:
            os.chmod(p, stat.S_IWRITE)
            func(p)
        except OSError:
            pass
    if os.path.isdir(path):
        shutil.rmtree(path, onerror=onerr)


def _dir_bytes(path: str) -> int:
    return sum(os.path.getsize(os.path.join(d, f)) for d, _, fs in os.walk(path) for f in fs)


def prepare(target: str, packages: bool = True, progress=None) -> dict:
    """Everything the zip needs for that system: {"kind": "own", "root"} (this copy's own Python) or
    {"kind": "download", "tar", "site"}. Downloads (and installs the libraries) only what isn't here
    yet. Raises RuntimeError with plain words when it can't."""
    progress = progress or _noop
    if target not in TARGETS:
        raise RuntimeError("There's no ready-to-run file for that system.")
    t = TARGETS[target]
    own = own_runtime()
    if own and own.get("target") == target and (own.get("packages") or not packages):
        progress("Using this copy's own Python - nothing to download")
        return {"kind": "own", "root": os.path.join(APP, ".venv"), "target": target,
                "python": own.get("python") or PY_VERSION, "packages": packages}
    url = PY_URL.format(tag=PY_TAG, ver=PY_VERSION, triple=t["triple"])
    try:
        tar = _download(url, os.path.join(cache_dir(), "downloads", os.path.basename(url)),
                        f"Python for {t['label']}", progress)
    except OSError as e:
        raise RuntimeError(f"Couldn't download Python for {t['label']} (this computer needs internet the first "
                           f"time for each system): {getattr(e, 'reason', None) or e}") from e
    site = None
    if packages:
        home = os.path.join(cache_dir(), f"{target}-{_key(target)}")
        site = os.path.join(home, "site-packages")
        if not os.path.isfile(os.path.join(home, "ok.json")):
            try:
                uv = _uv(progress)
            except (OSError, StopIteration) as e:
                raise RuntimeError(f"Couldn't download the installer (uv): {getattr(e, 'reason', None) or e}") from e
            progress(f"Getting the app's libraries for {t['label']} (a minute or two the first time)")
            part = site + ".part"
            _rmtree(part)
            os.makedirs(home, exist_ok=True)
            env = dict(os.environ, UV_CACHE_DIR=os.path.join(cache_dir(), "uv-cache"), UV_NO_PROGRESS="1")
            cmd = [uv, "pip", "install", "--no-config", "--target", part, "--python-platform", t["triple"],
                   "--python-version", PY_MINOR] + _UV_FLAGS + requirements(target)
            p = subprocess.run(cmd, env=env, capture_output=True, text=True, encoding="utf-8", errors="replace",
                               timeout=1800, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            if p.returncode != 0:
                tail = " ".join((p.stderr or p.stdout or "").strip().splitlines()[-4:])
                raise RuntimeError(f"Couldn't get the app's libraries for {t['label']}: {tail[:600]}")
            for name in _SKIP_SITE:
                _rmtree(os.path.join(part, name))
            _rmtree(site)
            os.replace(part, site)
            with open(os.path.join(home, "ok.json"), "w", encoding="utf-8") as f:
                json.dump({"target": target, "python": PY_VERSION, "requirements": requirements(target),
                           "bytes": _dir_bytes(site), "made": time.strftime("%Y-%m-%d %H:%M")}, f, indent=1)
    return {"kind": "download", "tar": tar, "site": site, "target": target, "python": PY_VERSION,
            "packages": packages}


# --------------------------------------------------------------------------- writing it into the zip
def _skip(rel: str) -> bool:
    parts = rel.split("/")
    if any(p in _SKIP_DIRS for p in parts[:-1]) or rel.endswith((".pyc", ".pdb")):
        return True
    name = parts[-1]
    if name.endswith(".a"):                                   # static libraries (for building, not running)
        return True
    if parts[0] == "bin" and not name.startswith("python"):   # idle3, pydoc3, pip3, 2to3 ...
        return True
    if parts[0] == "lib" and len(parts) > 1 and parts[1].startswith(("libtcl", "libtk", "tcl", "tk", "itcl",
                                                                       "thread", "tdbc", "Tix")):
        return True                                           # (Tk's own files: lib/tcl8.6, libtk8.6.dylib ...)
    return name.startswith(("_tkinter", "tcl8", "tk8")) or (parts[0] in ("DLLs",) and name.startswith(("tcl", "tk")))


def _info(arc: str, mode: int, mtime: float, link: bool = False) -> zipfile.ZipInfo:
    zi = zipfile.ZipInfo(arc, date_time=time.localtime(max(mtime, 315532800 + 86400))[:6])
    zi.create_system = 3
    kind = stat.S_IFLNK if link else stat.S_IFREG
    zi.external_attr = ((kind | (mode & 0o777)) & 0xFFFF) << 16
    zi.compress_type = zipfile.ZIP_STORED if link else zipfile.ZIP_DEFLATED
    return zi


def _put(z: zipfile.ZipFile, info: zipfile.ZipInfo, data) -> None:
    z.writestr(info, data, compresslevel=6)          # (level 9 takes far longer on 100+ MB for little gain)


def add_to_zip(z: zipfile.ZipFile, rt: dict, root: str, progress=None) -> int:
    """Write the runtime into the zip under <root>/.venv. Returns the bytes put in."""
    progress = progress or _noop
    target = rt["target"]
    win = TARGETS[target]["os"] == "windows"
    venv = root + "/.venv/"
    site_arc = venv + ("Lib/site-packages/" if win else f"lib/python{PY_MINOR}/site-packages/")
    total, n, last = 0, 0, 0.0

    def tick():
        nonlocal last
        if time.time() - last > 0.5:
            last = time.time()
            progress(f"Packing Python and its libraries: {total / 1e6:.0f} MB")

    if rt["kind"] == "own":
        base = rt["root"]
        for d, dirs, files in os.walk(base):
            rel_d = os.path.relpath(d, base).replace(os.sep, "/")
            rel_d = "" if rel_d == "." else rel_d + "/"
            if not rt["packages"] and rel_d.lower().startswith(("lib/site-packages", f"lib/python{PY_MINOR}/site-packages")):
                dirs[:] = []
                continue
            dirs[:] = [x for x in dirs if x != "__pycache__"]
            for x in list(dirs):                       # (a folder that is a link: kept as the link)
                p = os.path.join(d, x)
                if os.path.islink(p):
                    _put(z, _info(venv + rel_d + x, 0o777, os.lstat(p).st_mtime, link=True), os.readlink(p))
                    dirs.remove(x)
            for f in files:
                rel = rel_d + f
                if rel in (MARKER, FIRST_RUN) or f.endswith(".pyc"):
                    continue
                p = os.path.join(d, f)
                st = os.lstat(p)
                if stat.S_ISLNK(st.st_mode):
                    _put(z, _info(venv + rel, 0o777, st.st_mtime, link=True), os.readlink(p))
                    continue
                with open(p, "rb") as fh:
                    data = fh.read()
                _put(z, _info(venv + rel, st.st_mode if not win else 0o644, st.st_mtime), data)
                total += len(data)
                n += 1
                tick()
    else:
        seen = set()
        with tarfile.open(rt["tar"]) as t:
            for m in t:
                if not m.name.startswith("python/") or m.isdir():
                    continue
                rel = m.name[len("python/"):]
                if not rel or _skip(rel):
                    continue
                if win and "/" not in rel:
                    rel = "Scripts/" + rel           # python.exe and its DLLs: where the launchers look
                arc = venv + rel
                if m.issym():
                    _put(z, _info(arc, 0o777, m.mtime, link=True), m.linkname)
                    seen.add(rel)
                    continue
                src = t.extractfile(m)
                if src is None:
                    continue
                data = src.read()
                _put(z, _info(arc, m.mode, m.mtime), data)
                seen.add(rel)
                total += len(data)
                n += 1
                tick()
        if not win and "bin/python" not in seen:
            _put(z, _info(venv + "bin/python", 0o777, time.time(), link=True), f"python{PY_MINOR}")
        if rt.get("site"):
            base = rt["site"]
            for d, dirs, files in os.walk(base):
                dirs[:] = [x for x in dirs if x not in _SKIP_SITE]
                rel_d = os.path.relpath(d, base).replace(os.sep, "/")
                rel_d = "" if rel_d == "." else rel_d + "/"
                for f in files:
                    if f.endswith(".pyc"):
                        continue
                    p = os.path.join(d, f)
                    with open(p, "rb") as fh:
                        data = fh.read()
                    _put(z, _info(site_arc + rel_d + f, 0o644, os.path.getmtime(p)), data)
                    total += len(data)
                    n += 1
                    tick()
    if rt["kind"] != "own":
        # Libraries the person installed for their own Python 3.12 ("user site") must not shadow these:
        # site adds that folder before this one, so a .pth here (run at start) takes it off the path.
        _put(z, _info(site_arc + "ai_suite_own_libraries.pth", 0o644, time.time()),
             "import sys, site; sys.path[:] = [p for p in sys.path if not (site.USER_SITE and "
             "p.startswith(site.USER_SITE))]\n")
    marker = {"target": target, "python": rt.get("python") or PY_VERSION, "packages": bool(rt["packages"]),
              "made": time.strftime("%Y-%m-%d")}
    _put(z, _info(venv + MARKER, 0o644, time.time()), json.dumps(marker, indent=1) + "\n")
    _put(z, _info(venv + FIRST_RUN, 0o644, time.time()),
               "AI Suite's launcher runs setup.py once with this Python, then this file goes.\n")
    progress(f"Packed Python and its libraries: {total / 1e6:.0f} MB in {n} files")
    return total
