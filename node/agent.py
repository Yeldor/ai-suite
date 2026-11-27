#!/usr/bin/env python3
"""Host agent: runs ON a host (this PC, the Mac Studio, any machine with ComfyUI) with ComfyUI's
own Python. Standard library only (+ curl for downloads), Python 3.9+, Windows / macOS / Linux.

  python agent.py [--home DIR] <command> [args]

Every command prints exactly ONE JSON object as the last stdout line and exits 0. Failures are
{"error": "<plain-English message>"}; tracebacks go to <home>/agent.log, never to stdout.
The commands are also callable in-process: Host(home).<method>(...) returns a dict, and
run(argv) does the whole dispatch (the stage-2 LAN host server imports this module).

  info                                   versions, folders, free disk space
  gpus [--refresh]                       devices + which ones this ComfyUI (and Ollama) can drive (gpus.py)
  config | config-set KEY JSON           the host's own settings (<home>/node.json)
  engine-start [--kind comfy|ollama] [--device ID] [--port N] [--owner-pid PID]
               [--lease-pid PID | --lease-name NAME [--lease-ttl SECONDS]]
               [--lease-role owner|host] [--lease-by WHO] [--lease-label TEXT]
                                         (answer: as before + "lease" (id or null) and "users"
                                         [{role, by, label}]; + "sharing" when a host server here
                                         was told about a new lease; --owner-pid is a proc lease)
  engine-release (--lease ID | --lease-name NAME --all) [--keep-warm SECONDS]
                                         {ok, released, count, stopped, still_used_by, warm_until,
                                          engines}; "message" only when a stop failed
  engine-sweep [--port N] [--kind comfy|ollama|all]   stop our engines nobody holds a lease on
  engine-stop [--kind comfy|ollama|all] (--device ID | --port N | --all)    (a forced stop)
                                         (release, sweep and stop end an adopted ComfyUI - the Mac's
                                         start.sh one - like ours, never the Mac's Ollama app; stop
                                         pokes the local host server with "stopped", sweep with "swept",
                                         each with the stopped engine's "pid")
  engines                                engines this agent started or adopted (ComfyUI and Ollama),
                                         each with users [{role, by, label, live}] and warm_until
  store-get NAME | store-set NAME --b64 BASE64|- [--if-missing | --if-version VERSION]
                                         axioms / dogmas / prefs / theme texts (<home>/store/NAME.txt);
                                         VERSION is store-get's "version" (sha256 of the text, or none);
                                         a changed text answers {ok: false, conflict: true, version, text}
  catalog [--refresh] | status           the template library and what each template still needs
  install NAME [NAME..]                  background job downloading what's missing
  add URL FOLDER|auto [FILE]             background job downloading one model file
  jobs | job ID | cancel ID
  models | delete FOLDER/FILE | disk

Engines: kind "comfy" is one ComfyUI per device (ports from base_port, 8188). Kind "ollama" is
one private `ollama serve` per device, bound to it alone, on 127.0.0.1 (ports from 11500); on
macOS an Ollama already answering on 11434 (the Ollama app) is adopted instead and is never
stopped. Ollama's models folder is its default one (shared with the Ollama app).

Host state lives in <home> (default ~/ai-host): node.json, engines.json, jobs/, store/, caches, logs.
Downloads go to "<file>.part" and are renamed only when complete and the right size, so a
half-downloaded model is never mistaken for an installed one; a cancelled download keeps its
.part so the next try resumes.
"""
from __future__ import annotations

import base64
import binascii
import glob
import hashlib
import ipaddress
import json
import os
import platform
import re
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor

AGENT_DIR = os.path.dirname(os.path.abspath(__file__))
if AGENT_DIR not in sys.path:
    # Embedded Pythons (ComfyUI portable's ._pth file) don't put the script's folder on sys.path.
    sys.path.insert(0, AGENT_DIR)

import gpus as gpumod  # noqa: E402
from vb_common import FOLDERS, HF_RE, MODEL_EXTS, guess_folder, is_model_url, target_name  # noqa: E402

AGENT_VERSION = 2
APPSPECS = os.path.join(AGENT_DIR, "appspecs.json")
DEFAULT_HOME = os.path.join(os.path.expanduser("~"), "ai-host")
LEGACY_HOME = os.path.join(os.path.expanduser("~"), "visual-builder")
IS_WIN = os.name == "nt"
UA = "ai-host-agent"

ENGINE_WAIT = 150                 # seconds to wait for a ComfyUI engine to answer /system_stats
RESERVE_MARGIN = 20e9             # a new download must leave this much free after everything queued
WORKER_MIN_FREE = 10e9            # a running download stops when free space would drop below this
CATALOG_RETRY_AGE = 600           # rebuild a catalog that has Hugging Face errors once it's this old
JOB_STALE = 180                   # a queued/running job with no heartbeat for this long is dead

# Windows process-creation flags.
CREATE_NEW_PROCESS_GROUP = 0x00000200
CREATE_NO_WINDOW = 0x08000000
CREATE_BREAKAWAY_FROM_JOB = 0x01000000

# Comfy-Org re-hosts many models whose original repos need a login (license click-through).
# Their file lists are searched for a no-login copy of the same file; repos that don't exist
# are simply ignored.
MIRROR_REPOS = ["Comfy-Org/flux1-dev", "Comfy-Org/flux1-schnell", "Comfy-Org/flux1-kontext-dev_ComfyUI",
                "Comfy-Org/FLUX.1-Krea-dev_ComfyUI", "Comfy-Org/OmniGen2_ComfyUI",
                "Comfy-Org/Chroma1-HD_repackaged", "Comfy-Org/flux2-dev", "Comfy-Org/flux2-klein",
                "Comfy-Org/sigclip_vision_384", "Comfy-Org/Lumina_Image_2.0_Repackaged"]
# Friendly section names for ComfyUI's template categories.
SECTIONS = {"Image": "Make images", "Image Tools": "Fix & edit images", "Video": "Make videos",
            "Video Tools": "Video tools", "Audio": "Music & audio", "3D Model": "3D models",
            "LLM": "Text AI", "Node Basics": "Basics", "Character & Fashion": "Characters & fashion",
            "Product & Ads": "Product & ads", "Brand & Design": "Brand & design", "Vector": "Vector art"}
CONFIG_KEYS = ("assign", "base_port", "listen", "extra_args", "comfy_root", "comfy_python", "name", "ollama_bin",
               "ollama_env", "output_dir", "models_folder")
# node.json "models_folder": one folder for all of this host's models (Host settings > Settings), laid out as
# <folder>/ComfyUI (image models: ComfyUI's models/ sub-folders) and <folder>/Ollama (chat models: Ollama's
# manifests/ and blobs/). Unset: ComfyUI's own <comfy_root>/models and Ollama's own folder.
MODELS_IMAGE_SUB = "ComfyUI"
MODELS_CHAT_SUB = "Ollama"
# ComfyUI's model folder names, each with the sub-folders it reads (older names first: ComfyUI puts the last
# one it is given first, and that first one is where new files go). Folders found on disk are added too.
COMFY_MODEL_FOLDERS = {"diffusion_models": ("unet", "diffusion_models"), "text_encoders": ("clip", "text_encoders"),
                       "controlnet": ("t2i_adapter", "controlnet")}
COMFY_MODEL_FOLDERS.update({f: (f,) for f in (
    "checkpoints", "configs", "loras", "vae", "clip_vision", "style_models", "embeddings", "diffusers", "vae_approx",
    "gligen", "upscale_models", "latent_upscale_models", "hypernetworks", "photomaker", "classifiers",
    "model_patches", "audio_encoders", "background_removal", "frame_interpolation", "geometry_estimation",
    "optical_flow", "detection")})
MOVE_CHUNK = 8 * 1024 * 1024      # bytes per read/write when a move has to copy (another drive)
MOVE_SPARE = 2e9                  # a move to another drive must leave this much free there
SERVICES = ("image", "llm")
ENGINE_KINDS = ("comfy", "ollama")
OLLAMA_BASE_PORT = 11500          # private `ollama serve` engines get ports from here up
OLLAMA_APP_PORT = 11434           # the Ollama app's own port: adopted on macOS, never used otherwise
OLLAMA_WAIT = 60                  # seconds to wait for an Ollama engine to answer /api/version
# Linux: the official installer runs Ollama as the "ollama" service account, with its models in
# <this>/.ollama/models; a private `ollama serve` run as the desktop user looks in ~/.ollama instead.
OLLAMA_LINUX_SERVICE_HOME = "/usr/share/ollama"
# Where the Ollama installers put the program (node.json "ollama_bin" wins; PATH is tried last).
OLLAMA_PLACES = ([os.path.join(os.environ.get("LOCALAPPDATA") or os.path.join(os.path.expanduser("~"), "AppData", "Local"),
                               "Programs", "Ollama", "ollama.exe"),
                  os.path.join(os.environ.get("ProgramFiles") or r"C:\Program Files", "Ollama", "ollama.exe")]
                 if os.name == "nt" else
                 ["/usr/local/bin/ollama", "/opt/homebrew/bin/ollama", "/Applications/Ollama.app/Contents/Resources/ollama",
                  os.path.join(os.path.expanduser("~"), "Applications", "Ollama.app", "Contents", "Resources", "ollama"),
                  "/usr/bin/ollama"])
# Variables that pick which GPUs a process sees: only an engine's binding sets them.
BIND_VARS = ("CUDA_VISIBLE_DEVICES", "HIP_VISIBLE_DEVICES", "ROCR_VISIBLE_DEVICES", "ONEAPI_DEVICE_SELECTOR",
             "GGML_VK_VISIBLE_DEVICES", "CUDA_DEVICE_ORDER", "OLLAMA_VULKAN")
# node.json "ollama_env": the owner's extra settings for the private `ollama serve` engines (e.g.
# OLLAMA_NUM_PARALLEL). Only OLLAMA_* names; never the address or the card binding.
OLLAMA_ENV_RE = re.compile(r"^OLLAMA_[A-Z0-9_]{1,60}$")
OLLAMA_ENV_DENY = ("OLLAMA_HOST",) + BIND_VARS
OLLAMA_ENV_MAX = 32               # settings at most
# A card with less memory than this (one sold as under 12 GB) holds one chat model at a time
# (OLLAMA_MAX_LOADED_MODELS=1) unless ollama_env says otherwise.
OLLAMA_SMALL_CARD = int(11.5 * 1024 ** 3)
# Leases (engines.json running[port]["leases"]): who needs an engine. An engine with leases stops
# when the last live one is released (engine-release) or swept (engine-sweep); one started without
# any lease (older callers) keeps the old rule: only engine-stop stops it - once its start has
# answered: until then only the callers waiting for it hold it ("waiting", see Host._add_lease).
LEASE_ID_RE = re.compile(r"^L-[0-9a-f]{4,16}$")
LEASE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9@._:-]{0,79}$")
LEASE_BY_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,31}$")
LEASE_ROLES = ("owner", "host")
LEASE_TTL_DEFAULT = 12 * 3600     # a named lease (e.g. the PC Suite on an ssh host) lasts this long unless renewed
LEASE_TTL_MAX = 7 * 24 * 3600
KEEP_WARM_MAX = 24 * 3600
STOP_WAIT = 90                    # an engine marked "stopping" longer ago than this is not being stopped any more
POKE_TIMEOUT = 1.5                # the best-effort note to the local host server after a lease change
STORE_NAMES = ("axioms", "dogmas", "prefs", "theme")      # the texts host.py serves at /v1/store/<name>
STORE_MAX = 64 * 1024                                       # bytes per stored text (as host.py)
DEVICE_ID_RE = re.compile(r"^(nvidia:GPU-[0-9A-Fa-f-]{8,}|nvidia:pnp-[0-9a-f]+|amd:\d+|intel:\d+|mps|cpu)$")
# ComfyUI options the agent sets itself; putting them in extra_args would break device binding.
RESERVED_ARGS = ("--listen", "--port", "--cuda-device", "--directml", "--cpu", "--oneapi-device-selector",
                 "--database-url", "--temp-directory", "--default-device", "--output-directory")
JOB_ID_RE = re.compile(r"^\d{8}-\d{6}-\d+(?:-\d+)?$")


class AgentError(Exception):
    """A failure with a message meant for the user (shown as-is, no traceback)."""


# ============================================================================ small helpers
def _load(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def _save(path, obj) -> None:
    """Atomic JSON write (a reader never sees half a file)."""
    tmp = f"{path}.{os.getpid()}-{threading.get_ident()}.tmp"     # unique per process and thread
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f)
    for attempt in range(5):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:          # Windows: a reader has the file open for a moment
            if attempt == 4:
                raise
            time.sleep(0.1)


def _now() -> float:
    """The wall clock for lease expiry (a separate name so tests can move it)."""
    return time.time()


def store_version(data) -> str:
    """The version of a stored text: sha256 hex of its bytes, or "none" when nothing is stored."""
    return "none" if data is None else hashlib.sha256(data).hexdigest()


def ollama_env_item(key, value) -> tuple:
    """(True, (NAME, text)) or (False, plain-English problem) for one node.json ollama_env entry."""
    k = str(key or "").strip().upper()
    if not OLLAMA_ENV_RE.match(k):
        return False, f"ollama_env: '{str(key)[:60]}' isn't an Ollama setting (they look like OLLAMA_NUM_PARALLEL)."
    if k in OLLAMA_ENV_DENY:
        return False, f"ollama_env: {k} is set by the agent itself (it picks the chat engine's address and card)."
    if isinstance(value, bool):
        value = "1" if value else "0"
    elif isinstance(value, (int, float)):
        value = str(value)
    if not isinstance(value, str) or len(value) > 300 or re.search(r"[\x00-\x1f\x7f]", value):
        return False, f"ollama_env: the value for {k} must be a short text or number."
    return True, (k, value.strip())


def _gb(n) -> str:
    n = n or 0
    if n < 1e6:
        return f"{n / 1e3:.0f} KB"
    if n < 1e9:
        return f"{n / 1e6:.0f} MB"
    return f"{n / 1e9:.1f} GB" if n < 10e9 else f"{n / 1e9:.0f} GB"


def _mtime(path):
    try:
        return os.path.getmtime(path)
    except OSError:
        return None


def _tail(path, n=20) -> str:
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - 64 * 1024))
            lines = f.read().decode("utf-8", "replace").splitlines()
        return "\n".join(lines[-n:])
    except OSError:
        return ""


def _has_ollama_models(models_dir: str) -> bool:
    """Does this Ollama models folder hold at least one model (a file under manifests/)?"""
    for _root, _dirs, files in os.walk(os.path.join(models_dir, "manifests")):
        if files:
            return True
    return False


def _same_place(a, b) -> bool:
    """Are two folders the same place on disk (following links: a junction to E:\\X is E:\\X)?"""
    if not a or not b:
        return False
    return os.path.normcase(os.path.realpath(a)) == os.path.normcase(os.path.realpath(b))


def _inside(child, parent) -> bool:
    """Is folder `child` inside folder `parent` (or the same), following links?"""
    c, p = (os.path.normcase(os.path.realpath(x)) for x in (child, parent))
    return c == p or c.startswith(p.rstrip(os.sep) + os.sep)


def _volume(path):
    """An id of the drive a path is on (its nearest existing folder's), or None."""
    p = os.path.realpath(path)
    while p and not os.path.exists(p):
        parent = os.path.dirname(p)
        if parent == p:
            return None
        p = parent
    try:
        return os.stat(p).st_dev
    except OSError:
        return None


def _free_at(path) -> int:
    """Free bytes on the drive of a path (its nearest existing folder), 0 when unknown."""
    p = os.path.realpath(path)
    while p and not os.path.exists(p):
        parent = os.path.dirname(p)
        if parent == p:
            return 0
        p = parent
    try:
        return shutil.disk_usage(p).free
    except OSError:
        return 0


def _tree_files(root: str, chat: bool = False) -> list:
    """[(relative path, size)] of every file under a folder. For an Ollama folder (chat) the blobs come
    before the manifests, so a model shows up in its new place only once all its parts are there."""
    out = []
    for base, dirs, files in os.walk(root):
        dirs.sort()
        for fn in sorted(files):
            full = os.path.join(base, fn)
            try:
                out.append((os.path.relpath(full, root), os.path.getsize(full)))
            except OSError:
                pass
    if chat:
        out.sort(key=lambda r: (0 if r[0].replace("\\", "/").startswith("blobs/") else 1, r[0]))
    return out


def _is_link(path: str) -> bool:
    """Is this a symbolic link or (Windows) a junction?"""
    if os.path.islink(path):
        return True
    if IS_WIN:
        try:
            return bool(os.lstat(path).st_file_attributes & 0x400)   # FILE_ATTRIBUTE_REPARSE_POINT
        except (OSError, AttributeError):
            return False
    return False


def _prune_empty(root: str) -> None:
    """Remove the empty folders under `root`, and `root` itself when it ends up empty (never a link)."""
    if not os.path.isdir(root):
        return
    for base, _dirs, _files in os.walk(root, topdown=False):
        if base == root and _is_link(root):
            continue                              # (removing a junction would only cut it off, not empty it)
        try:
            os.rmdir(base)                        # only ever succeeds on an empty folder
        except OSError:
            pass


def _copy_with_progress(src: str, dst: str, progress) -> None:
    """Copy a file's bytes (and its times), calling progress(bytes so far) as it goes."""
    n = 0
    with open(src, "rb") as fi, open(dst, "wb") as fo:
        while True:
            b = fi.read(MOVE_CHUNK)
            if not b:
                break
            fo.write(b)
            n += len(b)
            progress(n)
    try:
        shutil.copystat(src, dst)
    except OSError:
        pass


def _make_link(link: str, target: str) -> bool:
    """Leave a folder link at `link` pointing to `target` (a junction on Windows: no admin rights needed;
    a symbolic link elsewhere). True when it was made."""
    try:
        if IS_WIN:
            try:
                import _winapi
                _winapi.CreateJunction(os.path.abspath(target), os.path.abspath(link))
                return True
            except (ImportError, AttributeError, OSError):
                r = subprocess.run(["cmd", "/c", "mklink", "/J", os.path.abspath(link), os.path.abspath(target)],
                                   capture_output=True, creationflags=gpumod.NO_WINDOW)
                return r.returncode == 0 and os.path.isdir(link)
        os.symlink(os.path.abspath(target), link, target_is_directory=True)
        return True
    except OSError:
        return False


def linux_models_env(user_models: str, service_home: str) -> tuple:
    """Linux: (extra environment, plain note or None) for a private `ollama serve`, so it sees
    the models of the Ollama service the official installer sets up (account "ollama", models in
    <service_home>/.ollama/models) instead of an empty ~/.ollama. Only when this account has no
    models of its own; nothing is ever written there at start-up (OLLAMA_NOPRUNE)."""
    if _has_ollama_models(user_models) or not os.path.isdir(service_home):
        return {}, None                          # this account's own models, or no Ollama service here
    svc = os.path.join(service_home, ".ollama", "models")
    rx = os.R_OK | os.X_OK
    unreadable = (f"Ollama on this computer keeps its chat models in {service_home} (the Ollama service's "
                  "folder), and this account can't read it, so the chat engine here starts with no models. "
                  "Add this account to the 'ollama' group (sudo usermod -aG ollama $USER) and log in again, "
                  "or set OLLAMA_MODELS to a models folder this account can read.")
    if not os.access(service_home, rx):
        return {}, unreadable
    if not os.path.isdir(svc):
        return {}, None                          # the service has no models folder: the default one
    man, blobs = os.path.join(svc, "manifests"), os.path.join(svc, "blobs")
    if not os.access(svc, rx) or any(os.path.isdir(p) and not os.access(p, rx) for p in (man, blobs)):
        return {}, unreadable
    if not _has_ollama_models(svc):
        return {}, None                          # the service has no models yet either: the default folder
    note = None
    if not os.access(man, os.W_OK):
        note = (f"The chat models here are the Ollama service's (in {service_home}). This chat engine can use "
                "them but can't add or remove models there: download new ones with `ollama pull` in a terminal.")
    return {"OLLAMA_MODELS": svc, "OLLAMA_NOPRUNE": "1"}, note


_LOCAL = urllib.request.build_opener(urllib.request.ProxyHandler({}))   # localhost: never via a proxy


def _local_json(url: str, timeout: float = 2.0):
    try:
        with _LOCAL.open(url, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8", "replace"))
    except Exception:  # noqa: BLE001 - "not answering" is the answer
        return None


# ========================================================================= process helpers
def pid_alive(pid, zombie_check: bool = True) -> bool:
    """Is that process running? (Windows: OpenProcess/GetExitCodeProcess — never os.kill(pid, 0),
    which sends CTRL_C there.) An exited process its parent hasn't collected yet (a zombie) counts
    as gone; on macOS / BSD that takes a `ps` run, so zombie_check=False skips it there (a zombie
    then counts as running) - for a check that repeats, such as host.py watching its parent, whose
    own parent collects it almost at once."""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    if IS_WIN:
        import ctypes
        from ctypes import wintypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.restype = wintypes.HANDLE
        k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        h = k32.OpenProcess(0x1000, False, pid)            # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return ctypes.get_last_error() == 5             # access denied: it exists
        try:
            code = wintypes.DWORD()
            return bool(k32.GetExitCodeProcess(h, ctypes.byref(code))) and code.value == 259  # STILL_ACTIVE
        finally:
            k32.CloseHandle(h)
    try:
        os.waitpid(pid, os.WNOHANG)                         # reap it if it is our own dead child
    except (ChildProcessError, OSError):
        pass
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    try:                                                    # Linux: a zombie is not running
        with open(f"/proc/{pid}/stat", encoding="utf-8") as f:
            return f.read().split(")")[-1].split()[0] != "Z"
    except (OSError, IndexError):
        pass
    # macOS / BSD (no /proc): an exited process its parent hasn't collected yet (a zombie, "Z" -
    # a host server the Mac's own Suite started, say) still answers os.kill; ps tells.
    if not zombie_check:
        return True
    code, out, _ = gpumod.run_cmd(["ps", "-o", "stat=", "-p", str(pid)], 10)
    return not (code == 0 and out.strip().startswith("Z"))


def proc_cmdline(pid):
    """The process's command line, or None if it can't be read."""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return None
    if IS_WIN:
        code, out, _ = gpumod.run_cmd(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command",
             "[Console]::OutputEncoding=[Text.Encoding]::UTF8; "
             f"(Get-CimInstance Win32_Process -Filter 'ProcessId={pid}').CommandLine"], 30)
    else:
        code, out, _ = gpumod.run_cmd(["ps", "-ww", "-o", "command=", "-p", str(pid)], 10)
    return (out.strip() or None) if code == 0 else None


def proc_start(pid):
    """When that process started, as text that reads the same every time for one process and
    differs for a later process that got the same pid (pids are reused, e.g. after a reboot).
    None if it can't be read."""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return None
    if pid <= 0:
        return None
    try:
        if IS_WIN:
            import ctypes
            from ctypes import wintypes
            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            k32.OpenProcess.restype = wintypes.HANDLE
            k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            k32.GetProcessTimes.restype = wintypes.BOOL
            k32.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
            k32.CloseHandle.argtypes = [wintypes.HANDLE]
            h = k32.OpenProcess(0x1000, False, pid)            # PROCESS_QUERY_LIMITED_INFORMATION
            if not h:
                return None
            try:
                t = [wintypes.FILETIME() for _ in range(4)]     # creation, exit, kernel, user
                if not k32.GetProcessTimes(h, *[ctypes.byref(x) for x in t]):
                    return None
                return "win:%d" % ((t[0].dwHighDateTime << 32) | t[0].dwLowDateTime)
            finally:
                k32.CloseHandle(h)
        if os.path.isfile(f"/proc/{pid}/stat"):                 # Linux: ticks since boot + boot id
            with open(f"/proc/{pid}/stat", encoding="utf-8", errors="replace") as f:
                ticks = f.read().rsplit(")", 1)[1].split()[19]
            with open("/proc/sys/kernel/random/boot_id", encoding="utf-8") as f:
                return f"linux:{f.read().strip()}:{ticks}"
        # macOS / BSD: the start time the kernel recorded (fixed for the process; UTC so a
        # time-zone or daylight-saving change doesn't alter it).
        code, out, _ = gpumod.run_cmd(["ps", "-o", "lstart=", "-p", str(pid)], 10,
                                      env=dict(os.environ, LC_ALL="C", TZ="UTC"))
        return ("ps:" + " ".join(out.split())) if code == 0 and out.strip() else None
    except Exception:  # noqa: BLE001 - unknown is an answer
        return None


def same_process(pid, started) -> bool | None:
    """Is `pid` still the very process whose proc_start() was `started`? False when it is gone or
    is a later process that reused the pid; None when that can't be told (nothing recorded, or
    unreadable right now)."""
    if not pid_alive(pid):
        return False
    if not started:
        return None
    now = proc_start(pid)
    if now is None:
        return None
    return now == started


def new_waiter() -> dict:
    """This caller as one of the callers without lease options waiting for an engine's start to
    answer (see Host._add_lease): an id only it knows, its process, and that process's start time
    (so a pid reused later by another program doesn't count as it)."""
    pid = os.getpid()
    return {"id": "W-" + secrets.token_hex(6), "pid": pid, "start": proc_start(pid)}


def waiting_live(waiting) -> bool:
    """Is any of these callers waiting for an engine's start still running? (One that was ended
    without a word - a closed window, a killed process - doesn't count.)"""
    return isinstance(waiting, list) and any(
        isinstance(x, dict) and same_process(x.get("pid"), x.get("start")) is not False for x in waiting)


def lease_live(lease, now: float | None = None) -> bool:
    """Is this engines.json lease still held? proc: while its process runs (a pid reused by a
    later process doesn't count; one that can't be checked right now does); named / warm: until it
    expires; unknown (callers that gave no lease options, or an engine started without a lease that
    a leased caller then shared): always, so only engine-stop ends it - except while it still
    lists the lease-less callers waiting for the engine's start ("waiting"): held then only while
    one of them runs."""
    if not isinstance(lease, dict):
        return False
    holder = lease.get("holder")
    if holder == "proc":
        return same_process(lease.get("pid"), lease.get("pid_start")) is not False
    if holder in ("named", "warm"):
        try:
            return float(lease.get("expires") or 0) > (_now() if now is None else now)
        except (TypeError, ValueError):
            return False
    if holder == "unknown":
        w = lease.get("waiting")
        return waiting_live(w) if isinstance(w, list) else True
    return False


def comfy_cmdline(cl, mains: list, port: int, loose: bool = False) -> bool:
    """Is this command line ComfyUI serving `port`? Its script must be one of `mains` (absolute
    paths such as <comfy_root>/main.py), not just any "main.py"; with loose=True a relative
    main.py counts too (only for a process otherwise known to be ComfyUI, e.g. one that answers
    ComfyUI's API on that very port). The --port must match (ComfyUI's default is 8188)."""
    if not cl:
        return False

    def norm(s):
        s = str(s).replace("\\", "/")
        return s.lower() if IS_WIN else s

    text, end = norm(cl), r"(?=[\"'\s]|$)"
    hit = any(re.search(r"(?:^|[\"'\s])" + re.escape(norm(m)) + end, text) for m in mains if m)
    if not hit and loose:
        hit = re.search(r"(?:^|[\"'\s/])main\.py" + end, text) is not None
    if not hit:
        return False
    ports = re.findall(r"--port(?:=|\s+)[\"']?(\d+)", text)
    return int(ports[-1]) == int(port) if ports else int(port) == 8188


def kill_tree(pid, grace: float = 10.0) -> bool:
    """Stop a process and everything it started. True when it is gone.
    Callers must have checked that the pid really is ours (start time or command line) first."""
    pid = int(pid)
    if not pid_alive(pid):
        return True
    if IS_WIN:
        gpumod.run_cmd(["taskkill", "/PID", str(pid), "/T", "/F"], 30)
    else:
        try:
            pgid = os.getpgid(pid)
        except ProcessLookupError:
            return True
        own_group = pgid == pid          # we started it as a session leader: the whole group is it
        try:
            if own_group:
                os.killpg(pgid, signal.SIGTERM)
            else:
                os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            return True
        deadline = time.time() + grace
        while time.time() < deadline and pid_alive(pid):
            time.sleep(0.25)
        if pid_alive(pid):
            try:
                if own_group:
                    os.killpg(pgid, signal.SIGKILL)
                else:
                    os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
    deadline = time.time() + 10
    while time.time() < deadline and pid_alive(pid):
        time.sleep(0.25)
    return not pid_alive(pid)


def listener_pid(port: int):
    """pid of the process listening on that TCP port, or None."""
    if IS_WIN:
        code, out, _ = gpumod.run_cmd(["netstat", "-ano"], 30)
        for line in out.splitlines():
            p = line.split()
            # Listening sockets have no remote end ("0.0.0.0:0" / "[::]:0"); works in any language.
            if (len(p) >= 5 and p[0].upper().startswith("TCP") and p[1].rsplit(":", 1)[-1] == str(port)
                    and p[2] in ("0.0.0.0:0", "[::]:0") and p[-1].isdigit()):
                return int(p[-1])
        return None
    code, out, _ = gpumod.run_cmd(["lsof", "-nP", f"-iTCP:{port}", "-sTCP:LISTEN", "-t"], 15)
    if code == 0 and out.split():
        return int(out.split()[0])
    code, out, _ = gpumod.run_cmd(["ss", "-ltnpH", f"sport = :{port}"], 15)
    m = re.search(r"pid=(\d+)", out)
    return int(m.group(1)) if m else None


def popen_detached(args: list, **kw) -> subprocess.Popen:
    """Start a process that outlives this agent (and the ssh session that ran it), with no
    console window on Windows."""
    kw.setdefault("stdin", subprocess.DEVNULL)
    kw.setdefault("close_fds", True)
    if not IS_WIN:
        return subprocess.Popen(args, start_new_session=True, **kw)
    # No DETACHED_PROCESS: it would cancel CREATE_NO_WINDOW and let console programs the child
    # starts later pop up their own windows. CREATE_NO_WINDOW alone gives the child its own
    # hidden console, independent of ours.
    base = CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW
    try:
        return subprocess.Popen(args, creationflags=base | CREATE_BREAKAWAY_FROM_JOB, **kw)
    except OSError:                       # our job object doesn't allow breakaway
        return subprocess.Popen(args, creationflags=base, **kw)


def port_free(port: int, host: str = "127.0.0.1") -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.5)
        if s.connect_ex(("127.0.0.1", port)) == 0:
            return False                  # something is listening there
    bind_host = host if host and ":" not in host and host != "localhost" else "127.0.0.1"
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind((bind_host, port))
        return True
    except OSError:                       # taken, or reserved by Windows (Hyper-V port ranges)
        return False


class FileLock:
    """Cross-process lock: a file created with O_CREAT|O_EXCL holding {pid, owner}.
    A lock whose pid is gone (or that `stale()` says is dead) is taken over."""

    def __init__(self, path: str, owner: str = "", timeout: float = 30.0, max_age: float | None = None,
                 stale=None):
        self.path, self.owner, self.timeout, self.max_age, self._stale_fn = path, owner, timeout, max_age, stale
        self.held = False

    def info(self):
        return _load(self.path, None)

    def is_stale(self) -> bool:
        info = self.info()
        if not isinstance(info, dict):
            age = time.time() - (_mtime(self.path) or 0)
            return age > 5                # unreadable: half-written by a process that died
        if not pid_alive(info.get("pid")):
            return True
        if self.max_age and time.time() - float(info.get("at") or 0) > self.max_age:
            return True
        return bool(self._stale_fn and self._stale_fn(info))

    def acquire(self, wait: bool = True) -> bool:
        deadline = time.time() + self.timeout
        while True:
            try:
                fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    json.dump({"pid": os.getpid(), "owner": self.owner, "at": time.time()}, f)
                self.held = True
                return True
            except FileExistsError:
                if self.is_stale():
                    try:
                        os.remove(self.path)
                    except OSError:
                        pass
                    continue
                if not wait or time.time() > deadline:
                    return False
                time.sleep(0.2)
            except PermissionError:
                # Windows: the previous holder's lock file is being deleted this very moment (a file
                # pending deletion can't be created again until the last handle on it closes).
                if not IS_WIN:
                    raise
                if not wait or time.time() > deadline:
                    return False
                time.sleep(0.05)

    def release(self) -> None:
        if self.held:
            self.held = False
            for _ in range(40):
                try:
                    os.remove(self.path)
                    return
                except PermissionError:
                    # Windows: another process is reading the lock file this moment; left behind,
                    # it would hold everyone off (our pid is alive) until max_age.
                    if not IS_WIN:
                        return
                    time.sleep(0.05)
                except OSError:
                    return

    def __enter__(self):
        if not self.acquire():
            # (Never "busy" or "try again in a moment": Visual Builder retries such answers for 3 minutes.)
            raise AgentError("This computer is still finishing another request. Give it a minute, then try again.")
        return self

    def __exit__(self, *exc):
        self.release()


# ============================================================================ discovery
def _discover_root() -> str:
    env = os.environ.get("VB_COMFY_ROOT")
    if env:
        return os.path.abspath(os.path.expanduser(env))
    for exe in (os.path.abspath(sys.executable), os.path.realpath(sys.executable)):
        d = os.path.dirname(exe)
        if os.path.basename(d).lower() in ("python_embeded", "python_embedded"):
            return os.path.join(os.path.dirname(d), "ComfyUI")          # ComfyUI portable (Windows)
        p = d
        for _ in range(3):                                               # <root>/.venv/bin/python
            # (only a ComfyUI's own venv: run with the AI Suite's .venv - a computer without ComfyUI -
            # its folder isn't ComfyUI's)
            if os.path.basename(p).lower() in (".venv", "venv") \
                    and os.path.isfile(os.path.join(os.path.dirname(p), "main.py")):
                return os.path.dirname(p)
            p = os.path.dirname(p)
    return os.path.join(os.path.expanduser("~"), "ComfyUI")


def _os_name() -> str:
    if IS_WIN:
        build = sys.getwindowsversion().build
        return f"Windows {'11' if build >= 22000 else platform.release()} (build {build})"
    if sys.platform == "darwin":
        return f"macOS {platform.mac_ver()[0]}"
    try:
        with open("/etc/os-release", encoding="utf-8") as f:
            for line in f:
                if line.startswith("PRETTY_NAME="):
                    return line.split("=", 1)[1].strip().strip('"')
    except OSError:
        pass
    return platform.system() or "Unknown"


def _walk_nodes(wf):
    for n in wf.get("nodes", []):
        yield n
    for sg in (wf.get("definitions") or {}).get("subgraphs", []):
        for n in sg.get("nodes", []):
            yield n


def _validate_app(spec, wf: dict, output_nodes: list):
    """Keep only the app inputs that work with THIS host's copy of the template: the node must
    exist at the top level and the widget must not be driven by a link. None if nothing is left
    (the page then builds the app itself)."""
    if not isinstance(spec, dict):
        return None
    top = {str(n.get("id")): n for n in wf.get("nodes", [])}
    subgraphs = {sg.get("id"): sg for sg in (wf.get("definitions") or {}).get("subgraphs", [])}
    inputs = []
    for i in spec.get("inputs") or []:
        if not isinstance(i, dict):
            continue
        n, w = top.get(str(i.get("node"))), i.get("widget")
        if n is None or not w:
            continue
        slots = [s for s in n.get("inputs") or [] if (s.get("widget") or {}).get("name") == w]
        if any(s.get("link") is not None for s in slots):
            continue                       # fed by another node: not a knob any more
        sg = subgraphs.get(n.get("type"))
        if sg is not None:
            # A subgraph node only has the widgets its definition promotes (its inputs), the ones
            # saved on the node, and proxied inner widgets.
            names = {d.get("name") for d in sg.get("inputs") or [] if isinstance(d, dict)}
            names |= {(s.get("widget") or {}).get("name") for s in n.get("inputs") or []}
            names |= {p[1] for p in (n.get("properties") or {}).get("proxyWidgets") or []
                      if isinstance(p, list) and len(p) > 1}
            names.discard(None)
            # Two proxied widgets with one name show up as "value" and "value_1".
            if names and w not in names and re.sub(r"_\d+$", "", w) not in names:
                continue
        inputs.append(i)
    if not inputs:
        return None
    outs = [o for o in spec.get("outputs") or [] if str(o) in top]
    if not outs:
        outs = [o for o in output_nodes if str(o) in top]
    if not outs:
        return None
    res = dict(spec)
    res.update(inputs=inputs, outputs=outs)
    return res


def _curl_problem(code: int) -> str:
    return {6: "couldn't find the server (is the internet connected?)",
            7: "couldn't connect to the server",
            28: "the connection stalled or timed out",
            18: "the connection dropped", 52: "the connection dropped", 55: "the connection dropped",
            56: "the connection dropped", 92: "the connection dropped", 16: "the connection dropped",
            35: "a secure-connection (SSL) problem", 60: "a secure-connection (SSL) problem",
            47: "too many redirects"}.get(code, f"curl error {code}")


# ================================================================================= host
class Host:
    """One host's state: its ComfyUI, models folder, engines and download jobs."""

    def __init__(self, home: str | None = None):
        self.home = os.path.abspath(os.path.expanduser(home or DEFAULT_HOME))
        os.makedirs(self.home, exist_ok=True)
        self.jobs_dir = os.path.join(self.home, "jobs")
        self.hf_cache = os.path.join(self.home, "hf_cache.json")
        self.catalog_path = os.path.join(self.home, "catalog.json")
        self.engines_path = os.path.join(self.home, "engines.json")
        self.node_json = os.path.join(self.home, "node.json")
        self.log_path = os.path.join(self.home, "agent.log")
        self.added_unknown = None                  # set by _add_lease (under the engines lock)
        self.joined_unknown = None                 # (likewise)
        # First run in the new home: reuse the old Visual Builder Hugging Face cache (saves HF calls).
        legacy = os.path.join(LEGACY_HOME, "hf_cache.json")
        if not os.path.exists(self.hf_cache) and os.path.isfile(legacy):
            try:
                shutil.copy2(legacy, self.hf_cache)
            except OSError:
                pass
        self._reload()

    def _reload(self) -> None:
        raw = self._raw()
        self.comfy_root = os.path.abspath(os.path.expanduser(raw.get("comfy_root") or _discover_root()))
        self.comfy_python = os.path.abspath(os.path.expanduser(raw.get("comfy_python") or sys.executable))
        self.models_default = os.path.join(self.comfy_root, "models")      # ComfyUI's own models folder
        root = self._models_root()
        self.models = os.path.join(root, MODELS_IMAGE_SUB) if root else self.models_default
        self._tdir = None

    # ---------------------------------------------------------------- the models folder
    def _models_root(self):
        """node.json "models_folder" (absolute), or None: ComfyUI's and Ollama's own folders. Unlike output_dir,
        a folder that's gone (an unplugged drive) still counts: models must never quietly land somewhere else."""
        v = self._raw().get("models_folder")
        if isinstance(v, str) and v.strip():
            return os.path.abspath(os.path.expanduser(v.strip()))
        return None

    def _models_missing(self):
        """A plain sentence when the models folder is set but isn't there (an unplugged drive), else None."""
        root = self._models_root()
        if root and not os.path.isdir(root):
            return (f"This host's models folder ({root}) isn't there. Plug its drive in, or choose another folder "
                    "in Host settings > Settings.")
        return None

    def _model_dirs(self) -> list:
        """The image-model folders ComfyUI reads here: the models folder first (new files go there), then
        ComfyUI's own when it is a different place (models not moved yet are still found)."""
        dirs = [self.models]
        if not _same_place(self.models, self.models_default) and os.path.isdir(self.models_default):
            dirs.append(self.models_default)
        return dirs

    def _chat_dir(self, root: str | None | bool = True) -> tuple:
        """(folder, kind): where this host's chat models are. kind: "owner" (OLLAMA_MODELS in the owner's
        ollama_env), "folder" (<models folder>/Ollama), "service" (Linux: the Ollama service's folder),
        "env" (OLLAMA_MODELS in this program's environment) or "default" (Ollama's own ~/.ollama/models).
        `root`: the models folder to assume (True: the one set now). On a Mac the Ollama app is the chat
        engine and keeps its own folder, so the models folder doesn't apply to chat there."""
        owner = self._ollama_env_setting().get("OLLAMA_MODELS")
        if owner:
            return os.path.abspath(os.path.expanduser(owner)), "owner"
        if root is True:
            root = self._models_root()
        if root and sys.platform != "darwin":
            return os.path.join(root, MODELS_CHAT_SUB), "folder"
        if os.environ.get("OLLAMA_MODELS"):
            return os.path.abspath(os.path.expanduser(os.environ["OLLAMA_MODELS"])), "env"
        user = os.path.join(os.path.expanduser("~"), ".ollama", "models")
        if sys.platform.startswith("linux"):
            env, _note = linux_models_env(user, OLLAMA_LINUX_SERVICE_HOME)
            if env.get("OLLAMA_MODELS"):
                return env["OLLAMA_MODELS"], "service"
        return user, "default"

    def _comfy_paths_file(self):
        """When the models folder isn't ComfyUI's own: <home>/extra_model_paths.yaml, (re)written to send
        ComfyUI there (`--extra-model-paths-config`; is_default, so new files land there too, while what is
        still in ComfyUI's own folder is found as well). None when ComfyUI's own folder is the one."""
        if _same_place(self.models, self.models_default):
            return None
        names = {k: list(v) for k, v in COMFY_MODEL_FOLDERS.items()}
        known = {s for subs in names.values() for s in subs}
        for d in (self.models, self.models_default):
            try:
                for e in os.scandir(d):
                    if e.is_dir() and e.name not in known and not e.name.startswith("."):
                        names[e.name] = [e.name]
                        known.add(e.name)
            except OSError:
                pass
        try:
            for subs in names.values():
                os.makedirs(os.path.join(self.models, subs[-1]), exist_ok=True)
        except OSError:
            pass                                  # (a drive that isn't there: ComfyUI just finds nothing in it)

        def q(s):                                 # a YAML single-quoted text
            return "'" + str(s).replace("'", "''") + "'"
        lines = ["# Written by the AI Suite host helper each time it starts a ComfyUI: this host's models folder",
                 "# (Host settings > Settings). Changes made here are replaced.",
                 "ai_suite_models_folder:",
                 "  base_path: " + q(self.models.replace("\\", "/")),
                 "  is_default: true"]
        for name in sorted(names):
            lines.append(f"  {q(name)}: |")
            lines.extend(f"    {sub}/" for sub in names[name])
        path = os.path.join(self.home, "extra_model_paths.yaml")
        tmp = f"{path}.{os.getpid()}-{threading.get_ident()}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
        os.replace(tmp, path)
        return path

    def _raw(self) -> dict:
        raw = _load(self.node_json, {})
        return raw if isinstance(raw, dict) else {}

    def log(self, text: str) -> None:
        try:
            if (_mtime(self.log_path) is not None) and os.path.getsize(self.log_path) > 1_000_000:
                keep = _tail(self.log_path, 2000)
                with open(self.log_path, "w", encoding="utf-8") as f:
                    f.write(keep + "\n")
            with open(self.log_path, "a", encoding="utf-8") as f:
                f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + text.rstrip() + "\n")
        except OSError:
            pass

    # ---------------------------------------------------------------- folders and versions
    def _free(self) -> int:
        p = self.models
        while p and not os.path.exists(p):
            parent = os.path.dirname(p)
            if parent == p:
                break
            p = parent
        try:
            return shutil.disk_usage(p).free
        except OSError:
            return 0

    def _need_comfy(self) -> None:
        if not os.path.isfile(os.path.join(self.comfy_root, "main.py")):
            raise AgentError(f"ComfyUI wasn't found at {self.comfy_root}. Set its folder in this host's "
                             "settings (comfy_root).")
        if not os.path.isfile(self.comfy_python):
            raise AgentError(f"ComfyUI's Python wasn't found at {self.comfy_python}. Set it in this host's "
                             "settings (comfy_python).")

    def templates_dir(self):
        """ComfyUI's template library (comfyui_workflow_templates_json/templates), or None."""
        if self._tdir is not None:
            return self._tdir or None
        pkg = "comfyui_workflow_templates_json"
        cands = []
        if os.path.normcase(self.comfy_python) == os.path.normcase(os.path.abspath(sys.executable)):
            try:
                import importlib.util
                spec = importlib.util.find_spec(pkg)        # locates it without importing it
                if spec is not None:
                    for loc in list(spec.submodule_search_locations or []) + (
                            [os.path.dirname(spec.origin)] if spec.origin else []):
                        cands.append(os.path.join(loc, "templates"))
            except Exception:  # noqa: BLE001
                pass
        for d in gpumod._site_dirs(self.comfy_python):
            cands.append(os.path.join(d, pkg, "templates"))
        r = self.comfy_root
        for pat in (os.path.join(r, ".venv", "lib", "python3*", "site-packages", pkg, "templates"),
                    os.path.join(r, ".venv", "Lib", "site-packages", pkg, "templates"),
                    os.path.join(r, "..", "python_embeded", "Lib", "site-packages", pkg, "templates")):
            cands.extend(glob.glob(pat))
        self._tdir = next((os.path.normpath(c) for c in cands
                           if os.path.isfile(os.path.join(c, "index.json"))), "")
        return self._tdir or None

    def _templates_required(self) -> str:
        t = self.templates_dir()
        if not t:
            raise AgentError("ComfyUI's template library wasn't found on this computer "
                             "(package comfyui_workflow_templates_json). Updating ComfyUI usually fixes this.")
        return t

    def _templates_version(self):
        t = self.templates_dir()
        if not t:
            return None
        site = os.path.dirname(os.path.dirname(t))
        for name in ("comfyui_workflow_templates", "comfyui_workflow_templates_json"):
            for di in sorted(glob.glob(os.path.join(site, name + "-[0-9]*.dist-info"))):
                m = re.match(re.escape(name) + r"-(.+)\.dist-info$", os.path.basename(di))
                if m:
                    return m.group(1)
        return None

    def _comfy_version(self):
        try:
            with open(os.path.join(self.comfy_root, "comfyui_version.py"), encoding="utf-8") as f:
                m = re.search(r"__version__\s*=\s*['\"]([^'\"]+)", f.read())
                return m.group(1) if m else None
        except OSError:
            return None

    # ---------------------------------------------------------------------------- info
    def info(self) -> dict:
        ok = os.path.isfile(os.path.join(self.comfy_root, "main.py")) and os.path.isfile(self.comfy_python)
        problem = None
        if not ok:
            try:
                self._need_comfy()
            except AgentError as e:
                problem = str(e)
        return {"agent_version": AGENT_VERSION, "host": socket.gethostname(),
                "name": self._raw().get("name") or socket.gethostname(), "os": _os_name(),
                "python": platform.python_version(), "comfy_root": self.comfy_root,
                "comfy_python": self.comfy_python, "comfy_version": self._comfy_version(),
                "templates_version": self._templates_version(), "models_dir": self.models,
                "disk_free": self._free(), "home": self.home, "comfy_ok": ok, "problem": problem}

    # ---------------------------------------------------------------------------- gpus
    def gpus(self, refresh: bool = False) -> dict:
        ans = gpumod.detect(self.home, self.comfy_python, refresh)
        for d in ans["gpus"]:
            # Chat runs on Ollama (its own runtimes), so it has its own "can use it" answer.
            sup = gpumod.llm_support(d)
            d["llm_usable"], d["llm_why"] = sup["usable"], sup["why"]
            d["llm_bind"] = {"env": sup["env"], "args": []}
        assign = self._assign(ans["gpus"])
        for d in ans["gpus"]:
            d["assigned"] = [svc for svc in SERVICES if d["id"] in assign.get(svc, [])]
        ans["assign"] = assign
        ans["assign_default"] = self._assign_default()
        return ans

    def _assign(self, devs: list | None = None) -> dict:
        """Which devices each service may use: node.json's "assign", else the default per
        service (image: every GPU this ComfyUI can drive, biggest first; llm: every device
        Ollama can use, biggest first; the CPU only when there is no such card)."""
        raw = self._raw().get("assign")
        res = {}
        for svc in SERVICES:
            if isinstance(raw, dict) and isinstance(raw.get(svc), list):
                res[svc] = [str(x) for x in raw[svc]]
        if any(svc not in res for svc in SERVICES):
            if devs is None:
                devs = gpumod.detect(self.home, self.comfy_python)["gpus"]
            if "image" not in res:
                res["image"] = gpumod.default_image_devices(devs)
            if "llm" not in res:
                res["llm"] = gpumod.default_llm_devices(devs)
        return res

    def _assign_default(self) -> list:
        """The services whose devices are the default (not set by the host's owner)."""
        raw = self._raw().get("assign")
        return [svc for svc in SERVICES if not (isinstance(raw, dict) and isinstance(raw.get(svc), list))]

    # -------------------------------------------------------------------------- config
    def config(self) -> dict:
        raw = self._raw()
        return {"name": raw.get("name") or socket.gethostname(), "comfy_root": self.comfy_root,
                "comfy_python": self.comfy_python, "base_port": int(raw.get("base_port") or 8188),
                "listen": raw.get("listen") or "127.0.0.1", "extra_args": list(raw.get("extra_args") or []),
                "assign": self._assign(), "assign_default": self._assign_default(),
                "ollama_bin": self._ollama_bin(required=False), "ollama_base_port": OLLAMA_BASE_PORT,
                "ollama_env": self._ollama_env_setting(),
                # (where ComfyUI saves what it makes, on every card: the owner's folder, else ComfyUI's own)
                "output_dir": self._output_dir() or os.path.join(self.comfy_root, "output"),
                "output_default": os.path.join(self.comfy_root, "output"),
                "output_custom": bool(self._output_dir()),
                # (where models are kept: the owner's one folder for all of them, Host settings > Settings)
                "models_folder": self._models_root(), "image_models": self.models,
                "image_models_default": self.models_default, "chat_models": self._chat_dir()[0],
                "chat_models_kind": self._chat_dir()[1], "models_missing": self._models_missing(),
                "custom": sorted(k for k in raw if k in CONFIG_KEYS)}

    def _output_dir(self):
        """node.json "output_dir": the folder ComfyUI saves into on this host (every card), or None for
        ComfyUI's own <comfy_root>/output. A folder that's gone (an unplugged drive) counts as unset."""
        v = self._raw().get("output_dir")
        if isinstance(v, str) and v.strip():
            p = os.path.abspath(os.path.expanduser(v.strip()))
            if os.path.isdir(p):
                return p
        return None

    def _ollama_env_setting(self) -> dict:
        """node.json "ollama_env", keeping only entries that pass the check (it may be hand-edited)."""
        raw = self._raw().get("ollama_env")
        res = {}
        for k, v in (raw.items() if isinstance(raw, dict) else ()):
            ok, item = ollama_env_item(k, v)
            if ok:
                res[item[0]] = item[1]
        return res

    def _ollama_env(self, dev: dict) -> dict:
        """The extra environment a private `ollama serve` for `dev` starts with: the owner's
        ollama_env, plus OLLAMA_MAX_LOADED_MODELS=1 on a card under 12 GB unless ollama_env sets it
        (several models side by side don't fit there; switching between them reloads anyway)."""
        env = self._ollama_env_setting()
        vram = dev.get("vram_bytes")
        if (dev.get("id") not in ("cpu", "mps") and not dev.get("shared") and isinstance(vram, (int, float))
                and not isinstance(vram, bool) and 0 < vram < OLLAMA_SMALL_CARD):
            env.setdefault("OLLAMA_MAX_LOADED_MODELS", "1")
        return env

    def _engine_cfg(self) -> dict:
        raw = self._raw()
        return {"base_port": int(raw.get("base_port") or 8188), "listen": raw.get("listen") or "127.0.0.1",
                "extra_args": [str(a) for a in raw.get("extra_args") or []]}

    def config_set(self, key: str, value) -> dict:
        """Set one host setting. `value` is JSON text (or a plain string for text settings);
        null removes the setting so the default applies again. For assign, only the services
        given change: a list sets that service's devices, null puts it back to the default, and
        a service left out keeps what it had."""
        if key not in CONFIG_KEYS:
            raise AgentError(f"Unknown setting '{key}'. Settings: {', '.join(CONFIG_KEYS)}.")
        if isinstance(value, str):
            try:
                value = json.loads(value)
            except ValueError:
                if key not in ("name", "listen", "comfy_root", "comfy_python", "ollama_bin", "output_dir",
                               "models_folder"):
                    raise AgentError(f"The value for {key} must be JSON.") from None
        warning = None
        if value is not None:
            if key == "assign":
                if not isinstance(value, dict) or set(value) - set(SERVICES):
                    raise AgentError('assign must look like {"image": [device ids], "llm": [device ids]}.')
                clean = {}
                for svc, ids in value.items():
                    if ids is None:
                        clean[svc] = None         # back to the default for that service
                        continue
                    if not isinstance(ids, list) or not all(isinstance(x, str) and DEVICE_ID_RE.match(x)
                                                            for x in ids):
                        raise AgentError(f"assign.{svc} must be a list of device ids from 'gpus'.")
                    clean[svc] = list(dict.fromkeys(ids))
                value = clean
            elif key == "ollama_bin":
                value = os.path.abspath(os.path.expanduser(str(value)))
                if not os.path.isfile(value):
                    raise AgentError(f"There's no Ollama program at {value}.")
            elif key == "base_port":
                if not isinstance(value, int) or isinstance(value, bool) or not 1024 <= value <= 65000:
                    raise AgentError("base_port must be a whole number between 1024 and 65000.")
            elif key == "listen":
                parts = [p.strip() for p in str(value).split(",") if p.strip()]
                try:
                    addrs = [ipaddress.ip_address(p) for p in parts]
                except ValueError:
                    raise AgentError("listen must be an IP address such as 127.0.0.1.") from None
                if not addrs:
                    raise AgentError("listen must be an IP address such as 127.0.0.1.")
                value = ",".join(parts)
                if not all(a.is_loopback for a in addrs):
                    warning = ("ComfyUI has no password: with this setting anyone on the network can use "
                               "its engines.")
            elif key == "extra_args":
                if not isinstance(value, list) or not all(isinstance(a, str) and len(a) < 300 for a in value):
                    raise AgentError("extra_args must be a list of text arguments.")
                bad = [a for a in value if a.split("=", 1)[0] in RESERVED_ARGS]
                if bad:
                    raise AgentError(f"{bad[0]} is set by the agent itself and can't be in extra_args.")
            elif key == "comfy_root":
                value = os.path.abspath(os.path.expanduser(str(value)))
                if not os.path.isfile(os.path.join(value, "main.py")):
                    raise AgentError(f"There's no ComfyUI (main.py) in {value}.")
            elif key == "comfy_python":
                value = os.path.abspath(os.path.expanduser(str(value)))
                if not os.path.isfile(value):
                    raise AgentError(f"There's no Python at {value}.")
            elif key == "output_dir":
                # (an empty text puts ComfyUI's own output folder back, like null)
                if not str(value).strip():
                    value = None
                else:
                    value = os.path.abspath(os.path.expanduser(str(value).strip()))
                    if not os.path.isdir(value):
                        raise AgentError(f"There's no folder at {value}. Make it first, then save it here.")
                    try:
                        probe = os.path.join(value, f".aihost-write-test-{os.getpid()}")
                        with open(probe, "w", encoding="utf-8") as f:
                            f.write("ok")
                        os.remove(probe)
                    except OSError:
                        raise AgentError(f"This host can't save files in {value}.") from None
                    warning = "Running ComfyUIs keep saving to the old folder until they start again."
            elif key == "models_folder":
                # (an empty text puts ComfyUI's and Ollama's own folders back, like null)
                value = self._check_models_folder(value)
                warning = ("ComfyUIs and chat engines running now keep using the old folder until they start "
                           "again.") if self._engines_live() else None
            elif key == "name":
                value = str(value).strip()
                if not value or len(value) > 60:
                    raise AgentError("name must be 1 to 60 characters.")
            elif key == "ollama_env":
                # Only the settings given change: a value sets one, null removes it (null for the
                # whole of ollama_env removes them all).
                if not isinstance(value, dict):
                    raise AgentError('ollama_env must look like {"OLLAMA_NUM_PARALLEL": "2"} (null removes a setting).')
                clean = {}
                for k, v in value.items():
                    ok, item = ollama_env_item(k, "" if v is None else v)
                    if not ok:
                        raise AgentError(item)
                    clean[item[0]] = None if v is None else item[1]
                value = clean
        with FileLock(os.path.join(self.home, "node.lock"), timeout=10, max_age=60):
            raw = self._raw()
            if key == "assign" and value is not None:
                cur = raw.get("assign") if isinstance(raw.get("assign"), dict) else {}
                merged = {s: v for s, v in cur.items() if s in SERVICES and isinstance(v, list)}
                for svc, ids in value.items():
                    if ids is None:
                        merged.pop(svc, None)
                    else:
                        merged[svc] = ids
                value = merged or None
            elif key == "ollama_env" and value is not None:
                merged = self._ollama_env_setting()
                for k, v in value.items():
                    if v is None:
                        merged.pop(k, None)
                    else:
                        merged[k] = v
                if len(merged) > OLLAMA_ENV_MAX:
                    raise AgentError(f"ollama_env can hold at most {OLLAMA_ENV_MAX} settings.")
                value = merged or None
            if value is None:
                raw.pop(key, None)
            else:
                raw[key] = value
            _save(self.node_json, raw)
        self._reload()
        res = {"ok": True}
        res.update(self.config())
        if warning:
            res["warning"] = warning
        if key == "ollama_env" and any(isinstance(r, dict) and r.get("kind") == "ollama" and not r.get("adopted")
                                       for r in self._engines_state()["running"].values()):
            res["note"] = "Chat engines running now keep their old settings until they start again."
        return res

    # ================================================================ the models folder: set and move
    def _check_models_folder(self, value):
        """The models folder as node.json keeps it (absolute; made when missing), or None for ComfyUI's and
        Ollama's own folders. AgentError for one that can't be used."""
        if value is None or not str(value).strip():
            return None
        v = os.path.abspath(os.path.expanduser(str(value).strip()))
        if not os.path.isdir(v):
            try:
                os.makedirs(v)
            except OSError:
                raise AgentError(f"Couldn't make the folder {v}. Is its drive plugged in?") from None
        try:
            probe = os.path.join(v, f".aihost-write-test-{os.getpid()}")
            with open(probe, "w", encoding="utf-8") as f:
                f.write("ok")
            os.remove(probe)
        except OSError:
            raise AgentError(f"This host can't save files in {v}.") from None
        for d in [self.models_default, self.models, self._chat_dir()[0]]:
            if os.path.isdir(d) and _inside(v, d) and not _same_place(v, d):
                raise AgentError(f"Choose a folder outside {d}: models are kept in that folder now, so the new "
                                 "one can't be inside it.")
        return v

    def _engines_live(self) -> list:
        """Engines this agent started that are running now (not the Mac's adopted Ollama app)."""
        st = self._engines_state()
        return [r for p, r in st["running"].items()
                if isinstance(r, dict) and not r.get("adopted") and self._rec_alive(r, p)]

    def _move_job(self):
        """The models move running now (its job record), or None."""
        return next((j for j in self._all_jobs() if j.get("kind") == "move" and self._job_live(j)), None)

    def _downloads_ok(self) -> None:
        """AgentError when downloads can't start now: the models folder's drive is gone, or models are moving."""
        missing = self._models_missing()
        if missing:
            raise AgentError(missing)
        if self._move_job():
            raise AgentError("This host is moving its models to another folder right now. Downloads can start "
                             "again when that's finished.")

    @staticmethod
    def _bytes_in(folder: str) -> int:
        return sum(s for _r, s in _tree_files(folder)) if os.path.isdir(folder) else 0

    def models_folder(self, value=None, set_it: bool = False, move: bool = False) -> dict:
        """`models-folder`: where this host keeps its models (image and chat), with sizes and free space.
        `models-folder PATH|null [--move]`: set it (null: ComfyUI's and Ollama's own folders again); --move
        also moves the models already here into the new place, as a background job (see _move_worker)."""
        if set_it:
            return self._models_folder_set(value, move)
        root = self._models_root()
        chat, kind = self._chat_dir()
        old = [d for d in self._model_dirs()[1:]]
        job = self._move_job()
        return {"models_folder": root, "image_models": self.models, "image_models_default": self.models_default,
                "image_bytes": self._bytes_in(self.models),
                "not_moved": [{"path": d, "bytes": self._bytes_in(d)} for d in old],
                "chat_models": chat, "chat_models_kind": kind, "chat_bytes": self._bytes_in(chat),
                "chat_models_default": self._chat_dir(None)[0], "mac": sys.platform == "darwin",
                "chat_follows": sys.platform != "darwin" and kind != "owner",
                "free": _free_at(root or self.models), "missing": self._models_missing(),
                "job": self._view(job) if job else None}

    def _models_folder_set(self, value, move: bool) -> dict:
        if isinstance(value, str) and value.strip().lower() in ("null", "none", ""):
            value = None
        new_root = self._check_models_folder(value)
        new_img = os.path.join(new_root, MODELS_IMAGE_SUB) if new_root else self.models_default
        new_chat, new_kind = self._chat_dir(new_root or None)
        moves, notes = [], []
        if move:
            if self._move_job():
                raise AgentError("This host is already moving its models. Wait for that to finish.")
            for src in self._model_dirs():
                if os.path.isdir(src) and not _same_place(src, new_img):
                    if _inside(new_img, src) or _inside(src, new_img):
                        raise AgentError(f"The image models can't move from {src} to {new_img}: one folder is "
                                         "inside the other.")
                    moves.append({"what": "image", "src": src, "dst": new_img,
                                  "link": os.path.normcase(src) == os.path.normcase(self.models_default)})
            old_chat, old_kind = self._chat_dir()
            if sys.platform == "darwin":
                notes.append("Chat models stay where the Ollama app keeps them on a Mac.")
            elif old_kind == "service":
                notes.append(f"Chat models stay in the Ollama service's folder ({old_chat}): this account can't "
                             "move them.")
            elif old_kind != "owner" and new_kind != "owner" and os.path.isdir(old_chat) \
                    and not _same_place(old_chat, new_chat):
                if _inside(new_chat, old_chat) or _inside(old_chat, new_chat):
                    raise AgentError(f"The chat models can't move from {old_chat} to {new_chat}: one folder is "
                                     "inside the other.")
                moves.append({"what": "chat", "src": old_chat, "dst": new_chat, "link": old_kind in ("default", "env")})
            if moves:
                busy = self._engines_live()
                if busy:
                    names = sorted({str(r.get("name") or "a card") for r in busy})
                    what = "An engine is" if len(busy) == 1 else f"{len(busy)} engines are"
                    raise AgentError(f"{what} running on this host ({', '.join(names)}) and may have models "
                                     "open. Stop them on the Engines tab, then save again.")
                if any(self._job_live(j) for j in self._all_jobs()):
                    raise AgentError("A download is running on this host. Wait for it to finish (or cancel it), "
                                     "then save again.")
                need = {}
                for mv in moves:
                    mv["bytes"] = self._bytes_in(mv["src"])
                    vs, vd = _volume(mv["src"]), _volume(mv["dst"])
                    if vs is None or vs != vd:            # (on one drive a move is a rename: no space needed)
                        where, n = need.get(vd, (mv["dst"], 0))
                        need[vd] = (where, n + mv["bytes"])
                for _vol, (where, n) in need.items():
                    free = _free_at(where)
                    if n + MOVE_SPARE > free:
                        raise AgentError(f"Not enough space for the models in {where}: they take {_gb(n)}, and "
                                         f"{_gb(free)} is free there ({_gb(MOVE_SPARE)} is kept spare).")
        res = self.config_set("models_folder", new_root)
        res.pop("ok", None)
        res = {"ok": True, **res}
        if notes:
            res["note"] = " ".join(notes)
        if not move:
            return res
        if not moves:
            res["moved"] = False
            res["note"] = " ".join(["The models are already in that folder."] + notes)
            return res
        label = "Moving models to " + (new_root or "ComfyUI’s and Ollama’s own folders")
        jid = self._new_job(label, [], kind="move",
                            extra={"moves": moves, "total_bytes": sum(mv["bytes"] for mv in moves)})
        res.update(job=jid, moved=True)
        return res

    def _move_worker(self, jid: str, path: str, job: dict) -> dict:
        """The background half of `models-folder PATH --move`: every file from each old folder into the new
        one, keeping its place inside. On one drive a file is just renamed; to another drive it is copied
        (as <name>.moving, checked for size, renamed) and then the original is deleted. A file already in
        the new folder with the same size isn't copied again (the old copy is deleted); one with another
        size is left alone and reported. Emptied old folders are removed, and where the old folder was
        ComfyUI's or Ollama's own, a link to the new one is left there so other programs still find them."""
        done = 0
        rep = {"moved": 0, "already": 0, "conflicts": [], "in_use": [], "linked": [], "left": []}
        clock = {"save": 0.0, "t": time.time(), "b": 0}

        def beat(force=False):
            now = time.time()
            if force or now - clock["save"] >= 1:
                job.update(done_bytes=done, rate=max(0, (done - clock["b"]) / max(now - clock["t"], 1e-3)),
                           beat=now, result=rep)
                clock.update(save=now, t=now, b=done)
                _save(path, job)

        try:
            for mv in job.get("moves") or []:
                src, dst = mv["src"], mv["dst"]
                if not os.path.isdir(src) or _same_place(src, dst):
                    continue
                os.makedirs(dst, exist_ok=True)
                one_drive = _volume(src) is not None and _volume(src) == _volume(dst)
                for rel, size in _tree_files(src, chat=mv.get("what") == "chat"):
                    if rel.endswith(".moving"):
                        continue                  # (an unfinished copy from an earlier move: not a model)
                    s, d = os.path.join(src, rel), os.path.join(dst, rel)
                    job["current"] = rel.replace("\\", "/")
                    if os.path.lexists(d):
                        if os.path.isfile(d) and os.path.getsize(d) == size:
                            try:
                                os.remove(s)
                                rep["already"] += 1
                            except OSError:
                                rep["in_use"].append(s)
                        else:
                            rep["conflicts"].append(s)
                        done += size
                        beat()
                        continue
                    os.makedirs(os.path.dirname(d), exist_ok=True)
                    if one_drive:
                        try:
                            os.replace(s, d)
                            rep["moved"] += 1
                            done += size
                            beat()
                            continue
                        except PermissionError:
                            rep["in_use"].append(s)       # Windows: another program has it open
                            done += size
                            beat()
                            continue
                        except OSError as e:
                            if getattr(e, "errno", None) != 18:     # EXDEV: not one drive after all - copy
                                raise
                            one_drive = False
                    tmp = d + ".moving"
                    base = done

                    def step(n, base=base):
                        nonlocal done
                        done = base + n
                        beat()
                    try:
                        _copy_with_progress(s, tmp, step)
                        if os.path.getsize(tmp) != size:
                            raise AgentError(f"{rel} came out the wrong size in the new folder, so the move "
                                             "stopped. The original is untouched; try again.")
                        os.replace(tmp, d)
                    except BaseException:
                        try:
                            os.remove(tmp)
                        except OSError:
                            pass
                        raise
                    try:
                        os.remove(s)
                        rep["moved"] += 1
                    except OSError:
                        rep["in_use"].append(s)           # copied; the original goes on the next move
                    done = base + size
                    beat()
                _prune_empty(src)
                if mv.get("link") and not os.path.lexists(src):
                    if _make_link(src, dst):
                        rep["linked"].append(src)
                elif os.path.isdir(src) and not _is_link(src) and _tree_files(src):
                    rep["left"].append(src)
            job.update(state="done", current=None, rate=0, done_bytes=done, result=rep)
        except AgentError as e:
            job.update(state="failed", error=str(e), rate=0, result=rep)
        except OSError as e:
            self.log(f"models move {jid} failed:\n" + traceback.format_exc())
            full = getattr(e, "errno", None) == 28 or getattr(e, "winerror", None) in (39, 112)
            job.update(state="failed", rate=0, result=rep, error=(
                "The new folder's drive is full, so the move stopped. Files already moved are in the new "
                "folder; free some space and save again to move the rest." if full else
                f"The move stopped ({e.strerror or e}). Files already moved are in the new folder; save again "
                "to move the rest."))
        except Exception as e:  # noqa: BLE001
            self.log(f"models move {jid} failed:\n" + traceback.format_exc())
            job.update(state="failed", error=f"The move stopped ({str(e)[:200]}). Save again to move the rest.",
                       rate=0, result=rep)
        job["beat"] = time.time()
        _save(path, job)
        return {"ok": job["state"] == "done"}

    # ========================================================================= engines
    def _engines_lock(self) -> FileLock:
        return FileLock(os.path.join(self.home, "engines.lock"), timeout=60, max_age=300)

    def _engines_state(self) -> dict:
        st = _load(self.engines_path, {})
        if not isinstance(st, dict):
            st = {}
        if not isinstance(st.get("ports"), dict):       # (hand-edited: null, a list, text, a number)
            st["ports"] = {}
        if not isinstance(st.get("running"), dict):
            st["running"] = {}
        else:
            # A key that isn't a port number (only a hand edit makes one: this agent writes str(port)) names no
            # engine it can check, list or stop - every path int()s it: forgotten, as a record that isn't a
            # dict is (_rec_alive). Nothing is killed.
            st["running"] = {k: r for k, r in st["running"].items() if re.fullmatch(r"[0-9]{1,5}", str(k))}
        return st

    @staticmethod
    def _port_of(v):
        """A port as engines.json should hold it, else None (hand-edited junk: text, a list, NaN, 1e999, true)."""
        return v if type(v) is int and 0 < v < 65536 else None

    @staticmethod
    def _record_port(st: dict, key: str, port: int) -> None:
        """st["ports"][key] = port (the engines answer's "ports": the last port of each kind|device),
        and no other key keeps that same port: an explicit --port can give one card the port another
        card had last, and the map then names only the engine that is on it now (host.py reads it
        to tell which card a stopped port was)."""
        for k in [k for k, p in st["ports"].items() if k != key]:
            # (Not _port_of: a hand-edited "18650" or 18650.0 under another key names this same port to
            # host.py, which reads the map with int(), so it goes too. Other junk is kept - it names no port.)
            try:
                same = int(st["ports"][k]) == int(port)
            except (TypeError, ValueError, OverflowError):    # (junk by hand: text, a list, 1e999 / Infinity)
                same = False
            if same:
                del st["ports"][k]
        st["ports"][key] = port

    # ------------------------------------------------------------------------- leases
    @staticmethod
    def _stopping(r: dict) -> bool:
        """Is this engine being stopped right now (marked under the engines lock by a stop)?"""
        try:
            t = float(r.get("stopping") or 0)
        except (TypeError, ValueError):
            return False
        return bool(t) and 0 <= time.time() - t < STOP_WAIT

    def _wait_stopping(self, kind: str, device: str) -> None:
        """Wait (at most STOP_WAIT) while that device's engine of `kind` is being stopped, so a
        start right after the last release gets a fresh engine, not one that is going away."""
        deadline = time.time() + STOP_WAIT
        while time.time() < deadline:
            st = self._engines_state()
            if not any(isinstance(r, dict) and r.get("device") == device and r.get("kind", "comfy") == kind
                       and self._stopping(r) for r in st["running"].values()):
                return
            time.sleep(0.25)

    @staticmethod
    def _new_lease_id(st: dict, rec: dict | None = None) -> str:
        used = set()
        for r in list(st["running"].values()) + [rec or {}]:
            if isinstance(r, dict) and isinstance(r.get("leases"), dict):
                used.update(r["leases"])
        while True:
            lid = "L-" + secrets.token_hex(4)
            if lid not in used:
                return lid

    @staticmethod
    def _since(lease) -> float:
        try:
            return float(lease.get("since") or 0)
        except (AttributeError, TypeError, ValueError):
            return 0.0

    @staticmethod
    def _prune_leases(rec: dict, now: float) -> bool:
        """Drop the leases that have ended (process gone, time up). True when any were dropped."""
        leases = rec.get("leases")
        if not isinstance(leases, dict):
            return False
        dead = [lid for lid, lease in leases.items() if not lease_live(lease, now)]
        for lid in dead:
            del leases[lid]
        return bool(dead)

    @classmethod
    def _users(cls, rec: dict, now: float | None = None, with_live: bool = False) -> list:
        """Who holds this engine: [{role, by, label}] for its live leases (keep-warm ones aside);
        with_live, every lease, each with "live". An engine started without leases counts as held
        by someone unknown while it runs ("app" when older code recorded its client process)."""
        now = _now() if now is None else now
        leases = rec.get("leases")
        if not isinstance(leases, dict):
            if rec.get("owner_pid"):
                items = [{"role": "owner", "by": "app", "label": None,
                          "live": same_process(rec.get("owner_pid"), rec.get("owner_start")) is not False}]
            else:
                w = rec.get("waiting")           # (a start that hasn't answered: held by those waiting for it)
                items = [{"role": "owner", "by": "unknown", "label": None,
                          "live": waiting_live(w) if isinstance(w, list) else True}]
        else:
            items = [{"role": lease.get("role") or "owner", "by": lease.get("by") or "unknown",
                      "label": lease.get("label"), "live": lease_live(lease, now)}
                     for lease in sorted((x for x in leases.values() if isinstance(x, dict)), key=cls._since)
                     if lease.get("holder") != "warm"]
        if with_live:
            return items
        return [{k: v for k, v in u.items() if k != "live"} for u in items if u["live"]]

    @staticmethod
    def _warm_until(rec: dict, now: float | None = None):
        """When this engine's last keep-warm lease runs out (epoch seconds), or None."""
        now = _now() if now is None else now
        leases = rec.get("leases")
        ends = []
        for lease in (leases.values() if isinstance(leases, dict) else ()):
            if isinstance(lease, dict) and lease.get("holder") == "warm" and lease_live(lease, now):
                ends.append(float(lease.get("expires")))
        return max(ends) if ends else None

    def _lease_request(self, opts: dict, owner_pid) -> dict | None:
        """The lease an engine-start asks for (checked), or None. --owner-pid (older callers) is a
        proc lease with role owner; a process that is already gone ties nothing ({"holder": "gone"}:
        unlike a caller that gave no lease at all, it never counts as a holder - see _add_lease)."""
        pid_s, name = opts.get("--lease-pid"), opts.get("--lease-name")
        if pid_s is not None and name is not None:
            raise AgentError("Give --lease-pid or --lease-name, not both.")
        if pid_s is None and name is None and owner_pid is None:
            extra = next((k for k in ("--lease-ttl", "--lease-role", "--lease-by", "--lease-label") if k in opts), None)
            if extra:
                raise AgentError(f"{extra} goes with --lease-pid or --lease-name.")
            return None
        if "--lease-ttl" in opts and name is None:
            raise AgentError("--lease-ttl goes with --lease-name.")
        role = str(opts.get("--lease-role") or "owner").strip().lower()
        if role not in LEASE_ROLES:
            raise AgentError(f"--lease-role must be {' or '.join(LEASE_ROLES)}.")
        by = opts.get("--lease-by")
        if by is not None:
            by = str(by).strip().lower()
            if not LEASE_BY_RE.match(by):
                raise AgentError("--lease-by must be a short name such as suite, bootleg or host "
                                 "(letters, digits, '.', '_' or '-').")
        label = opts.get("--lease-label")
        if label is not None:
            label = re.sub(r"[\x00-\x1f\x7f]", "", str(label)).strip()[:80].strip() or None
        if name is not None:
            name = str(name).strip()
            if not LEASE_NAME_RE.match(name):
                raise AgentError("--lease-name must be 1 to 80 letters, digits or @._:- (e.g. pc-suite@3e1170c0).")
            ttl = opts.get("--lease-ttl")
            if ttl is None:
                ttl = LEASE_TTL_DEFAULT
            elif not re.fullmatch(r"[0-9]{1,7}", str(ttl)) or not 1 <= int(ttl) <= LEASE_TTL_MAX:
                raise AgentError(f"--lease-ttl must be a number of seconds from 1 to {LEASE_TTL_MAX}.")
            return {"holder": "named", "name": name, "ttl": int(ttl), "role": role, "by": by or "named",
                    "label": label}
        if pid_s is not None:
            if not re.fullmatch(r"[0-9]{1,10}", str(pid_s)):
                raise AgentError("--lease-pid must be a process id (a number).")
            pid = int(pid_s)
            if not pid_alive(pid):
                raise AgentError(f"--lease-pid: no process {pid} is running on this computer.")
        else:
            pid = int(owner_pid)
            if not pid_alive(pid):
                return {"holder": "gone"}
        return {"holder": "proc", "pid": pid, "pid_start": proc_start(pid), "role": role, "by": by or "app",
                "label": label}

    def _add_lease(self, st: dict, rec: dict, req: dict | None, existed: bool) -> tuple:
        """Record a caller's lease in an engine's record (under the engines lock; the caller saves).
        (lease id or None, changed, fresh): fresh when the caller's lease is new (not a renewal).
        One lease per process, role and `by`, and one per name: asking again renews it (same id).
        An engine that ran without leases before (older code, or a caller that gave none) first
        gets a lease for whoever that was - the client process older code recorded, else an
        "unknown" one only engine-stop ends - so a release never stops it under them; a caller
        without a lease sharing an engine that has leases gets that "unknown" one too. Keep-warm
        leases end once someone takes the engine again.
        A --owner-pid whose process has already exited ({"holder": "gone"}) holds nothing: no lease
        is added (no "unknown" one either, which would keep the engine up until engine-stop), ended
        leases are dropped, and an engine this call starts gets an empty lease list, so nobody
        holds it and a sweep stops it.
        A caller that gave no lease options holds the engine for good (only engine-stop ends it) -
        but only once the engine has answered it: until then it is one of the callers "waiting" for
        the start (new_waiter(): its process and start time), listed on the record of an engine kept
        without leases, or on the "unknown" lease of one with leases, so a caller that gives up (see
        _start_failed) or is ended without a word (a pid that no longer runs; engine_sweep, and
        lease_live for the lease) never keeps a never-answering engine running for nobody. The first
        of them the engine answers makes it for good (_waited_ok: the list goes).
        self.added_unknown: the waiting id this very call got for a caller without lease options
        that started the waiting (a new record or "unknown" lease; else None); self.joined_unknown:
        the waiting id such a caller got joining callers already waiting. Read both right after the
        call, still under the engines lock; a start that then fails gives it back (_start_failed),
        one that answers passes it to _waited_ok. None for both when the engine is already held for
        good without a lease (older code, or a lease-less start that answered): nothing to give back."""
        self.added_unknown = self.joined_unknown = None
        now = _now()
        leases = rec.get("leases")
        changed = False
        if isinstance(req, dict) and req.get("holder") == "gone":
            if isinstance(leases, dict):
                return None, self._prune_leases(rec, now), False
            if existed:
                return None, False, False         # an engine older code started: left as it was
            rec["leases"] = {}
            return None, True, False
        if not isinstance(leases, dict):
            if req is None:
                if not existed and not rec.get("adopted"):
                    # Starting it for a caller without lease options: kept without leases, as older
                    # agents did, once it answers; until then held only by the callers waiting.
                    me = new_waiter()
                    rec["waiting"] = [me]
                    self.added_unknown = me["id"]
                    return None, True, False
                if existed and isinstance(rec.get("waiting"), list):
                    me = new_waiter()             # joining such a start that hasn't answered yet
                    rec["waiting"].append(me)
                    self.joined_unknown = me["id"]
                    return None, True, False
                return None, False, False         # kept without leases already (older code, or it answered)
            leases = {}
            if existed:
                if rec.get("owner_pid"):
                    if same_process(rec.get("owner_pid"), rec.get("owner_start")) is not False:
                        leases[self._new_lease_id(st, rec)] = {
                            "holder": "proc", "pid": rec["owner_pid"], "pid_start": rec.get("owner_start"),
                            "role": "owner", "by": "app", "label": None, "since": now}
                elif isinstance(rec.get("waiting"), list):
                    # A start by callers without lease options that hasn't answered yet: their
                    # "unknown" lease still waits with them (it goes with the last of them, so this
                    # caller's lease is then the only one), and is kept for good once it answers.
                    w = [x for x in rec["waiting"] if isinstance(x, dict)]
                    if w:
                        leases[self._new_lease_id(st, rec)] = {"holder": "unknown", "role": "owner", "by": "unknown",
                                                               "label": None, "since": now, "waiting": w}
                elif not rec.get("adopted"):
                    leases[self._new_lease_id(st, rec)] = {"holder": "unknown", "role": "owner", "by": "unknown",
                                                           "label": None, "since": now}
                # (An engine older code adopted - the Mac's start.sh ComfyUI - gets no "unknown" lease:
                # adopting never meant anyone held it, and older Suites stopped it with engine-stop
                # when done; the Ollama app's record is treated the same way in _ollama_adopt.)
            rec["leases"] = leases
            rec.pop("owner_pid", None)            # leases say who holds it from now on
            rec.pop("owner_start", None)
            rec.pop("waiting", None)
            changed = True
        elif self._prune_leases(rec, now):
            changed = True
        lid, fresh = None, False
        if req is None:
            uid = next((k for k, x in leases.items() if isinstance(x, dict) and x.get("holder") == "unknown"), None)
            if uid is None:
                me = new_waiter()
                leases[self._new_lease_id(st, rec)] = {"holder": "unknown", "role": "owner", "by": "unknown",
                                                       "label": None, "since": now, "waiting": [me]}
                self.added_unknown = me["id"]
                changed = True
            elif isinstance(leases[uid].get("waiting"), list):
                me = new_waiter()                 # its start hasn't answered yet: waits with them
                leases[uid]["waiting"].append(me)
                self.joined_unknown = me["id"]
                changed = True
            # (else that "unknown" lease holds the engine for good already: nothing to give back)
        else:
            if req["holder"] == "named":
                lid = next((k for k, x in leases.items() if isinstance(x, dict) and x.get("holder") == "named"
                            and x.get("name") == req["name"]), None)
                entry = {"holder": "named", "name": req["name"], "expires": now + req["ttl"]}
            else:
                lid = next((k for k, x in leases.items() if isinstance(x, dict) and x.get("holder") == "proc"
                            and x.get("pid") == req["pid"] and (x.get("pid_start") or None) == (req["pid_start"] or None)
                            and x.get("role") == req["role"] and x.get("by") == req["by"]), None)
                entry = {"holder": "proc", "pid": req["pid"], "pid_start": req["pid_start"]}
            old = leases.get(lid) if lid else None
            fresh = old is None
            entry.update(role=req["role"], by=req["by"],
                         label=req["label"] if req["label"] is not None else (old or {}).get("label"),
                         since=(old or {}).get("since") or now)
            lid = lid or self._new_lease_id(st, rec)
            leases[lid] = entry
            changed = True
        for k in [k for k, x in leases.items() if isinstance(x, dict) and x.get("holder") == "warm"]:
            del leases[k]
            changed = True
        return lid, changed, bool(lid and fresh)

    def _poke(self, port, device, change: str, pid=None):
        """After a lease change: tell the host server running from this home (if there is one and
        it isn't this very process) with one POST /v1/share/poke on this computer, owner key, at
        most POKE_TIMEOUT seconds. Its answer (a dict such as {"ok": true, "note": "..."}), or None;
        every failure is ignored (no host server, an older one, a slow one). `pid` (a stop's or a
        sweep's poke: the process id of the engine that was stopped, as engines.json recorded it)
        goes in the body as "pid" only when it is a whole number above 0 - so a host server can
        tell a poke that arrives late, after a new engine is already up on the same port, from one
        about the engine it has now; older host servers read only port, device and change."""
        try:
            info = _load(os.path.join(self.home, "host.json"), None)
            if not isinstance(info, dict):
                return None
            hpid, hport = info.get("pid"), info.get("port")       # (the host server's; `pid` is the engine's)
            if type(hpid) is not int or hpid == os.getpid() or type(hport) is not int or not 0 < hport < 65536:
                return None
            # The poke must arrive from loopback (the server takes it from this computer only), so
            # it goes to a loopback address the server listens on (or 127.0.0.1 for a wildcard).
            addr = None
            for a in str(info.get("listen") or "127.0.0.1").split(","):
                a = a.strip().strip("[]")
                if a in ("", "0.0.0.0", "::", "localhost"):
                    addr = "127.0.0.1"            # (as host.py reaches itself)
                    break
                try:
                    ip = ipaddress.ip_address(a.split("%", 1)[0])
                except ValueError:
                    continue
                if ip.is_loopback:
                    addr = f"[{a}]" if ip.version == 6 else a
                    break
            if addr is None:
                return None                       # bound to LAN addresses only: no loopback way in
            if not pid_alive(hpid):
                return None
            with open(os.path.join(self.home, "admin_token"), encoding="utf-8") as f:
                token = f.read().strip()
            if not token:
                return None
            # The owner key goes only to our own host server: one that answers hello with the
            # host_id in host.json (not another program that got the port after a crash).
            t0 = time.monotonic()
            hello = _local_json(f"http://{addr}:{hport}/v1/hello", POKE_TIMEOUT)
            hid = info.get("host_id")
            if not isinstance(hello, dict) or not hid or hello.get("host_id") != hid:
                return None
            left = POKE_TIMEOUT - (time.monotonic() - t0)
            if left < 0.2:
                return None
            note = {"port": int(port), "device": device, "change": change}
            if type(pid) is int and pid > 0:
                note["pid"] = pid
            body = json.dumps(note).encode("utf-8")
            req = urllib.request.Request(f"http://{addr}:{hport}/v1/share/poke", data=body, method="POST",
                                         headers={"Authorization": "Bearer " + token, "User-Agent": UA,
                                                  "Content-Type": "application/json"})
            with _LOCAL.open(req, timeout=left) as r:
                ans = json.loads(r.read(65536).decode("utf-8", "replace"))
            return ans if isinstance(ans, dict) else None
        except Exception:  # noqa: BLE001 - best effort
            return None

    def _poked(self, ans: dict, fresh: bool, port, device, change: str = "added") -> dict:
        """`ans` with "sharing" (the local host server's answer to a poke) when this call changed
        who holds the engine (fresh) and a host server answered."""
        if fresh and isinstance(ans, dict) and not ans.get("error"):
            note = self._poke(port, device, change)
            if note is not None:
                ans["sharing"] = note
        return ans

    @staticmethod
    def _mark_stopping(rec: dict) -> None:
        rec["stopping"] = time.time()

    def _kill_recorded(self, targets: list, restore: dict | None = None) -> tuple:
        """Stop these engines of ours - (port, copy of its record) pairs, each marked "stopping"
        under the engines lock - only ever the very process recorded (same start time) or one whose
        command line is ComfyUI's main.py for that port (`ollama serve` for a chat engine). Then
        forget each one that is gone and un-mark the rest; `restore` ({port: {lease id: lease}})
        puts the leases a release took back on an engine that couldn't be stopped, so the caller
        can try again. (stopped ports, plain notes); the ports whose leases were put back are
        in self.restored_ports afterwards, and self.reused_ports ({port: its note}) has the
        engines that were already gone, their pid now another program's (forgotten, not a failure)."""
        self.restored_ports, self.reused_ports = [], {}
        stopped, done, notes = [], [], []
        for p, r in targets:
            pid = r.get("pid")
            chat = r.get("kind") == "ollama"
            what = "Ollama" if chat else "ComfyUI"
            mine = self._ollama_is(pid, r) if chat else self._engine_is(pid, p, r)
            if mine is None:
                # Couldn't check that process right now: leave it alone but keep the
                # record so a later stop can try again.
                notes.append(f"Port {p}: couldn't check that process just now, so it was left alone.")
                continue
            if mine is False and pid_alive(pid):
                # A crash or reboot left the record and another program got its pid.
                notes.append(f"Port {p}: the process there isn't {what} any more, so it was left alone.")
                self.reused_ports[p] = notes[-1]
                done.append(p)
                continue
            if mine and not kill_tree(pid):
                notes.append(f"Couldn't stop the {what} on port {p}.")
                continue
            stopped.append(p)
            done.append(p)
        if targets:
            with self._engines_lock():
                st = self._engines_state()
                for p, r in targets:
                    cur = st["running"].get(str(p))
                    if not isinstance(cur, dict) or cur.get("pid") != r.get("pid"):
                        continue
                    if p in done:
                        del st["running"][str(p)]
                    else:
                        cur.pop("stopping", None)
                        back = (restore or {}).get(p)
                        if back:
                            if not isinstance(cur.get("leases"), dict):
                                cur["leases"] = {}
                            cur["leases"].update(back)
                            self.restored_ports.append(p)
                _save(self.engines_path, st)
        return stopped, notes

    @staticmethod
    def _waiting_lists(rec: dict) -> list:
        """(holder, its "waiting" list) for this engine's callers without lease options still
        waiting for its start: the record's own (no leases) and any "unknown" lease's."""
        out = [(rec, rec["waiting"])] if isinstance(rec.get("waiting"), list) else []
        leases = rec.get("leases")
        for x in (leases.values() if isinstance(leases, dict) else ()):
            if isinstance(x, dict) and x.get("holder") == "unknown" and isinstance(x.get("waiting"), list):
                out.append((x, x["waiting"]))
        return out

    @classmethod
    def _stop_waiting(cls, rec: dict, wid) -> bool:
        """Take the caller `wid` off the callers waiting for this engine's start (an "unknown"
        lease left with nobody waiting goes). True when anything changed."""
        changed = False
        for holder, w in cls._waiting_lists(rec):
            left = [x for x in w if not (isinstance(x, dict) and x.get("id") == wid)]
            if len(left) == len(w):
                continue
            changed = True
            holder["waiting"] = left
            if not left and holder is not rec:
                leases = rec["leases"]
                for k in [k for k, x in leases.items() if x is holder]:
                    del leases[k]
        return changed

    @classmethod
    def _answered(cls, rec: dict, wid) -> bool:
        """The engine answered the waiting caller `wid`: from now on it is held for good without a
        lease, as one started without leases always was (only engine-stop ends it) - the waiting
        list it was on goes (from the record, or from its "unknown" lease, kept for good then).
        True when anything changed."""
        changed = False
        for holder, w in cls._waiting_lists(rec):
            if any(isinstance(x, dict) and x.get("id") == wid for x in w):
                del holder["waiting"]
                changed = True
        return changed

    def _waited_ok(self, port, pid, wid) -> None:
        """After an engine-start by a caller without lease options got its answer: _answered, saved
        (under the engines lock; nothing when the engine was forgotten or replaced meanwhile)."""
        with self._engines_lock():
            st = self._engines_state()
            rec = st["running"].get(str(port))
            if isinstance(rec, dict) and rec.get("pid") == pid and self._answered(rec, wid):
                _save(self.engines_path, st)

    def _start_failed(self, port, pid, lease_id, fresh: bool, already: bool, timed_out: bool,
                      unknown=None) -> bool:
        """An engine-start whose engine didn't answer. Under the engines lock: take back the lease
        this very call added (fresh; the caller gets an error, so it never learns that id), then
        decide. True: leave the engine running - it only timed out, and someone else still holds
        it (another live lease; for an engine that was already running without leases, the older
        caller that started it), so one caller's wait doesn't stop it under them. False: it may be
        stopped; it is marked "stopping" first, so a start meanwhile waits and then gets a fresh
        engine instead of joining the one going away (see _after_failed_start).
        unknown: the waiting id a caller without lease options got (_add_lease's added_unknown /
        joined_unknown): it stops waiting - off the record's "waiting" list, or its "unknown"
        lease's (a lease left with nobody waiting goes). An engine whose start no caller has seen
        answer yet is then kept only while another caller still waits for it and still runs (one
        ended without a word doesn't count); one kept without leases by older code (no "waiting")
        keeps the old rule: the caller that started it holds it (already)."""
        with self._engines_lock():
            st = self._engines_state()
            rec = st["running"].get(str(port))
            if not isinstance(rec, dict) or rec.get("pid") != pid:
                return False                      # forgotten or replaced meanwhile: as before
            leases = rec.get("leases")
            changed = False
            if fresh and lease_id and isinstance(leases, dict) and lease_id in leases:
                del leases[lease_id]
                changed = True
            if unknown and self._stop_waiting(rec, unknown):
                changed = True
            if isinstance(leases, dict):
                others = any(lease_live(x) for k, x in leases.items()
                             if k != lease_id and isinstance(x, dict) and x.get("holder") != "warm")
            elif isinstance(rec.get("waiting"), list):
                others = waiting_live(rec["waiting"])      # a start no caller has seen answer yet
            else:
                others = bool(already)
            keep = bool(timed_out and others)
            if not keep:
                self._mark_stopping(rec)
                changed = True
            if changed:
                _save(self.engines_path, st)
            return keep

    def _after_failed_start(self, port, pid, gone: bool) -> None:
        """After _start_failed let a failed start stop its engine: forget the engine once it is
        really gone (so "engine-stop --all" can still find it otherwise), else un-mark it."""
        with self._engines_lock():
            st = self._engines_state()
            rec = st["running"].get(str(port))
            if not isinstance(rec, dict) or rec.get("pid") != pid:
                return
            if gone:
                del st["running"][str(port)]
            else:
                rec.pop("stopping", None)
            _save(self.engines_path, st)

    def _answer_host(self, listen: str) -> str:
        first = (listen or "127.0.0.1").split(",")[0].strip()
        if first in ("0.0.0.0", "::", "", "localhost"):
            return "127.0.0.1"
        return f"[{first}]" if ":" in first else first

    def _stats(self, port: int, listen: str = "127.0.0.1", timeout: float = 2.0):
        st = _local_json(f"http://{self._answer_host(listen)}:{port}/system_stats", timeout)
        return st if isinstance(st, dict) and "devices" in st else None

    def _free_port(self, st: dict, key: str, base: int, listen: str) -> int:
        taken = ({p for p in (self._port_of(v) for k, v in st["ports"].items() if k != key) if p}
                 | {int(p) for p in st["running"] if re.fullmatch(r"[0-9]{1,5}", str(p))})
        for p in range(base, base + 200):
            if p not in taken and port_free(p, self._answer_host(listen).strip("[]")):
                return p
        raise AgentError(f"No free network port was found from {base} up on this computer.")

    def _rec_alive(self, r: dict, port=None) -> bool:
        """Is the process of this engines.json record still running (and still that process)?
        An adopted Ollama whose pid couldn't be found counts while it answers on its port. A record
        that isn't a dict (hand-edited engines.json) counts as gone, so it is forgotten."""
        if not isinstance(r, dict):
            return False
        if r.get("kind") == "ollama" and r.get("adopted") and not r.get("pid") and port:
            return self._ollama_version(int(port), 1.5) is not None
        return same_process(r.get("pid"), r.get("proc_start")) is not False

    def _engine_is(self, pid, port: int, rec: dict | None = None):
        """Is `pid` the ComfyUI engine on `port`? True / False / None (can't tell right now).
        A pid recorded with its start time must still be that very process, so a pid that another
        program got after a crash or reboot never counts; otherwise (older records, or a start
        time that can't be read) the command line must be ComfyUI's main.py for that port."""
        if not pid_alive(pid):
            return False
        rec = rec or {}
        same = same_process(pid, rec.get("proc_start"))
        if same is not None:
            return same
        cl = proc_cmdline(pid)
        if cl is None:
            return None
        mains = [rec.get("main"), os.path.join(self.comfy_root, "main.py")]
        # An adopted engine (the Mac's start.sh ComfyUI) may run a relative "main.py".
        return comfy_cmdline(cl, mains, port, loose=bool(rec.get("adopted")))

    @staticmethod
    def _stop_child(proc: subprocess.Popen) -> bool:
        """Stop an engine this very call started (its Popen handle proves the pid is ours).
        True when it is gone."""
        if proc.poll() is not None:
            return True
        if kill_tree(proc.pid):
            return True
        try:
            proc.kill()
            proc.wait(10)
        except Exception:  # noqa: BLE001
            pass
        return proc.poll() is not None

    def engine_start(self, kind: str = "comfy", device: str | None = None, port: int | None = None,
                     owner_pid: int | None = None, lease: dict | None = None) -> dict:
        """Start (or adopt) the engine of that kind for one device and wait until it answers.
        `lease` (from _lease_request; --owner-pid alone makes one too) is recorded on the engine,
        also when it was already running; the answer then carries its id ("lease") and every
        call's answer carries "users" (who holds the engine now)."""
        if lease is None and owner_pid is not None:
            lease = self._lease_request({}, owner_pid)
        if kind == "ollama":
            return self._ollama_start(device, port, None, lease)
        if kind != "comfy":
            raise AgentError(f"Engines of kind '{kind}' are not supported yet.")
        self._need_comfy()
        ans = self.gpus()
        devs = {d["id"]: d for d in ans["gpus"]}
        if device and (device not in devs or not devs[device]["usable"]):
            ans = self.gpus(refresh=True)              # the card may have just come back
            devs = {d["id"]: d for d in ans["gpus"]}
        image = ans["assign"].get("image", [])
        if not device:
            device = next((i for i in image if devs.get(i, {}).get("usable")), None)
            if not device:
                raise AgentError("No graphics card on this computer is set up and working for image work. "
                                 "Check the host's card settings.")
        dev = devs.get(device)
        if dev is None:
            raise AgentError("That graphics card isn't on this computer (any more).")
        short = gpumod.short_name(dev)
        if not dev["usable"]:
            raise AgentError(f"{short} can't be used right now: {dev['why'] or 'it is not working'}")
        if device not in image:
            raise AgentError(f"{short} isn't set up for image work on this host.")
        cfg = self._engine_cfg()
        key = f"{kind}|{device}"
        proc, pid, already = None, None, False
        lease_id, fresh, users, adopted_now = None, False, [], None
        unknown_id = None                          # the waiting id this call got (no lease options; see _add_lease)
        self._wait_stopping(kind, device)          # a stop of that engine in progress finishes first
        with self._engines_lock():
            st = self._engines_state()
            for p, r in list(st["running"].items()):
                if not self._rec_alive(r, p):
                    del st["running"][p]          # died (or its pid was reused) since we last looked
            # (One being stopped right now doesn't count: a fresh one starts beside it.)
            running = next(((int(p), r) for p, r in st["running"].items()
                            if r.get("device") == device and r.get("kind", "comfy") == kind
                            and not self._stopping(r)), None)
            if running:
                mine = self._engine_is(running[1].get("pid"), running[0], running[1])
                if mine is False:
                    del st["running"][str(running[0])]   # that pid belongs to another program now
                    running = None
                elif mine is None and self._stats(running[0], cfg["listen"], 1.5) is None:
                    if time.time() - float(running[1].get("started") or time.time()) > ENGINE_WAIT + 60:
                        # Its pid can't be checked (on Windows: a service now holds it) and it hasn't
                        # answered long after any start would have finished: forget it, kill nothing.
                        del st["running"][str(running[0])]
                        running = None
                    else:
                        raise AgentError(f"ComfyUI is still starting on {short} and couldn't be checked just now. "
                                         "Give it a minute, then try again.")
            if running:
                port, pid = running[0], running[1]["pid"]
                already = True
                lease_id, changed, fresh = self._add_lease(st, running[1], lease, existed=True)
                unknown_id = self.added_unknown or self.joined_unknown
                users = self._users(running[1])
                if changed:
                    _save(self.engines_path, st)
            else:
                want = port or self._port_of(st["ports"].get(key))
                if want and not port and str(want) in st["running"]:
                    want = None                   # (still held by an engine being stopped)
                others = ({p for p in (self._port_of(v) for k, v in st["ports"].items() if k != key) if p}
                          | {int(p) for p in st["running"] if re.fullmatch(r"[0-9]{1,5}", str(p))})
                if not want and cfg["base_port"] not in others:
                    want = cfg["base_port"]       # the first engine gets the base port (and on the Mac
                    #                               finds the ComfyUI start.sh left running there)
                stats = self._stats(want, cfg["listen"]) if want else None
                if stats is not None:
                    lp = listener_pid(want) if (sys.platform == "darwin" and device == "mps"
                                                and want == cfg["base_port"]) else None
                    cl = proc_cmdline(lp) if lp else None
                    if lp and comfy_cmdline(cl, [os.path.join(self.comfy_root, "main.py")], want, loose=True):
                        # The Mac's ComfyUI started the old way (start.sh): adopt it.
                        rec = {"pid": lp, "device": device, "kind": kind, "started": time.time(), "adopted": True,
                               "name": dev["name"], "proc_start": proc_start(lp)}
                        lease_id, _, fresh = self._add_lease(st, rec, lease, existed=False)
                        users = self._users(rec)
                        st["running"][str(want)] = rec
                        self._record_port(st, key, want)
                        _save(self.engines_path, st)
                        adopted_now = self._started(want, lp, dev, stats, already=True, lease=lease_id, users=users)
                    else:
                        want = None               # someone else's ComfyUI: leave it alone
                elif want and not port_free(want, self._answer_host(cfg["listen"]).strip("[]")):
                    want = None
                if adopted_now is None:
                    if want is None and port:
                        raise AgentError(f"Port {port} is already in use on this computer.")
                    if want is None:
                        want = self._free_port(st, key, cfg["base_port"], cfg["listen"])
                    port = want
                    self._record_port(st, key, port)
                    proc = self._spawn(dev, port, cfg)
                    pid = proc.pid
                    # main + proc_start let later calls tell this engine from a process that reuses its
                    # pid after a crash or reboot.
                    rec = {"pid": pid, "device": device, "kind": kind, "started": time.time(),
                           "name": dev["name"], "main": os.path.join(self.comfy_root, "main.py"),
                           "proc_start": proc_start(pid)}
                    lease_id, _, fresh = self._add_lease(st, rec, lease, existed=False)
                    unknown_id = self.added_unknown or self.joined_unknown
                    users = self._users(rec)
                    st["running"][str(port)] = rec
                    try:
                        _save(self.engines_path, st)
                    except OSError:
                        # Unrecorded, nothing could ever find and stop it later: stop it now.
                        self._stop_child(proc)
                        raise AgentError("Couldn't update this computer's list of running engines, so the new "
                                         "ComfyUI was stopped again. Give it a minute, then try again.") from None
        if adopted_now is not None:
            return self._poked(adopted_now, fresh, adopted_now["port"], device)
        # Wait outside the lock so other requests (and a second client asking for the same
        # engine, which then waits here too) aren't blocked.
        stats, timed_out = self._wait_ready(port, pid, proc, cfg["listen"])
        if stats is not None:
            if unknown_id:
                self._waited_ok(port, pid, unknown_id)    # (a lease-less caller: held for good from now on)
            return self._poked(self._started(port, pid, dev, stats, already=already, lease=lease_id, users=users),
                               fresh, port, device)
        log = os.path.join(self.home, f"engine-{port}.log")
        tail = _tail(log, 20)
        # (A caller without lease options stops waiting, so it doesn't count as someone else
        # holding the engine - another lease-less caller still waiting, and still running, does.)
        kept = self._start_failed(port, pid, lease_id, fresh, already, timed_out, unknown=unknown_id)
        if kept:
            gone = False                          # others still hold it: not this caller's to stop
        elif proc is not None:
            gone = self._stop_child(proc)         # our own child: the Popen handle proves the pid is ours
        else:
            rec = self._engines_state()["running"].get(str(port))
            mine = self._engine_is(pid, port, rec if isinstance(rec, dict) and rec.get("pid") == pid else {})
            gone = mine is False or bool(mine and kill_tree(pid))
        if not kept:
            self._after_failed_start(port, pid, gone)
        if timed_out and kept:
            msg = (f"ComfyUI on {short} didn't answer within {ENGINE_WAIT} seconds. It was left running, "
                   "because someone else is using it.")
        elif timed_out:
            msg = f"ComfyUI didn't finish starting on {short} within {ENGINE_WAIT} seconds, " + (
                "so it was stopped." if gone else "and it couldn't be stopped just now.")
        else:
            msg = f"ComfyUI stopped while starting on {short}."
        low = tail.lower()
        if "out of memory" in low:
            msg += " The card ran out of memory."
        elif "no kernel image is available" in low:
            msg += " This card isn't supported by this ComfyUI's PyTorch."
        elif "address already in use" in low or "10048" in low or "only one usage of each socket" in low:
            msg += " Another program took its network port; try again."
        elif "modulenotfounderror" in low:
            msg += " ComfyUI is missing a Python package."
        if tail:
            msg += "\n\nLast lines of its log:\n" + tail
        return {"error": msg, "log_tail": tail, "port": port}

    def _started(self, port, pid, dev, stats, already, lease=None, users=None) -> dict:
        devices = stats.get("devices") or [{}]
        return {"ok": True, "kind": "comfy", "port": port, "pid": pid, "device": dev["id"], "name": dev["name"],
                "device_name": devices[0].get("name") or dev["name"], "already": bool(already),
                "lease": lease, "users": list(users or [])}

    def _spawn(self, dev: dict, port: int, cfg: dict) -> subprocess.Popen:
        root = self.comfy_root
        args = [self.comfy_python, "-s", os.path.join(root, "main.py"), "--listen", cfg["listen"],
                "--port", str(port), "--disable-auto-launch"]
        args += list(dev["bind"].get("args") or []) + cfg["extra_args"]
        out = self._output_dir()
        if out:
            args += ["--output-directory", out]             # (the owner's folder, Host settings > Settings)
        paths = self._comfy_paths_file()
        if paths:
            args += ["--extra-model-paths-config", paths]   # (the owner's models folder, likewise)
        if port != cfg["base_port"]:
            # A second ComfyUI must not share the first one's database or temp folder (ComfyUI
            # empties its temp folder when it starts).
            db = os.path.join(self.home, f"engine-{port}.db").replace("\\", "/")
            args += ["--database-url", "sqlite:///" + db,
                     "--temp-directory", os.path.join(self.home, f"engine-{port}")]
        env = dict(os.environ)
        for k in ("CUDA_VISIBLE_DEVICES", "HIP_VISIBLE_DEVICES", "ROCR_VISIBLE_DEVICES", "ONEAPI_DEVICE_SELECTOR"):
            env.pop(k, None)                      # only the binding decides what the engine sees
        env.update({str(k): str(v) for k, v in (dev["bind"].get("env") or {}).items()})
        env.update({"PYTHONUNBUFFERED": "1", "PYTHONIOENCODING": "utf-8"})
        log = open(os.path.join(self.home, f"engine-{port}.log"), "wb")
        try:
            log.write((time.strftime("# %Y-%m-%d %H:%M:%S ") + f"engine for {dev['name']} ({dev['id']})\n# "
                       + " ".join(args) + "\n").encode("utf-8", "replace"))
            log.flush()
            return popen_detached(args, cwd=root, env=env, stdout=log, stderr=subprocess.STDOUT)
        finally:
            log.close()                           # the child has its own handle

    def _wait_ready(self, port, pid, proc, listen) -> tuple:
        """(system_stats or None, timed_out)."""
        deadline = time.time() + ENGINE_WAIT
        while time.time() < deadline:
            stats = self._stats(port, listen, timeout=2)
            if stats is not None:
                return stats, False
            if proc is not None:
                if proc.poll() is not None:
                    return None, False
            elif not pid_alive(pid):
                return None, False
            time.sleep(1)
        return None, True

    # ------------------------------------------------------------------ Ollama engines
    def _ollama_bin(self, required: bool = True):
        """The Ollama program: node.json "ollama_bin", else where the installers put it, else
        PATH. None when it isn't installed (a plain error when `required`)."""
        raw = self._raw().get("ollama_bin")
        if raw:
            p = os.path.abspath(os.path.expanduser(str(raw)))
            if os.path.isfile(p):
                return p
            if required:
                raise AgentError(f"The Ollama program set in this host's settings (ollama_bin) isn't at {p} any "
                                 "more. Reinstall Ollama from ollama.com or change that setting.")
            return None
        for p in OLLAMA_PLACES:
            if os.path.isabs(p) and os.path.isfile(p) and (IS_WIN or os.access(p, os.X_OK)):
                return p
        p = shutil.which("ollama")
        if p:
            return os.path.abspath(p)
        if required:
            name = self._raw().get("name") or socket.gethostname()
            raise AgentError(f"Ollama isn't installed on {name} — get it from ollama.com")
        return None

    @staticmethod
    def _ollama_version(port: int, timeout: float = 2.0):
        """The version of the Ollama answering on 127.0.0.1:<port>, or None."""
        ans = _local_json(f"http://127.0.0.1:{int(port)}/api/version", timeout)
        if isinstance(ans, dict) and isinstance(ans.get("version"), str):
            return ans["version"]
        return None

    @staticmethod
    def _ollama_is(pid, rec: dict | None = None):
        """Is `pid` the Ollama server of that engines.json record? True / False / None (can't
        tell right now). A pid recorded with its start time must still be that very process;
        otherwise its command line must be `ollama serve`."""
        if not pid_alive(pid):
            return False
        rec = rec or {}
        same = same_process(pid, rec.get("proc_start"))
        if same is not None:
            return same
        cl = proc_cmdline(pid)
        if cl is None:
            return None
        return re.search(r"ollama(?:\.exe)?[\"']?\s+serve(?:[\"'\s]|$)", cl, re.I) is not None

    @staticmethod
    def _orphan(r: dict) -> bool:
        """A private Ollama engine nobody needs any more: no lease on it is live (its client
        processes exited, its named leases ran out) apart from keep-warm time - the Suite's exit
        and start-up sweeps (engine-stop --all) stop it then, so nothing outlives the Suite - or,
        recorded by older code, its one client process has exited."""
        if r.get("kind") != "ollama" or r.get("adopted"):
            return False
        leases = r.get("leases")
        if isinstance(leases, dict):
            return not any(lease_live(x) for x in leases.values() if not (isinstance(x, dict)
                                                                          and x.get("holder") == "warm"))
        if isinstance(r.get("waiting"), list):    # a lease-less start that never answered anyone still here
            return not waiting_live(r["waiting"])
        return bool(r.get("owner_pid")) and same_process(r.get("owner_pid"), r.get("owner_start")) is False

    @staticmethod
    def _ollama_answer(port, pid, dev: dict, version, already: bool, adopted: bool = False,
                       note: str | None = None, lease=None, users=None) -> dict:
        ans = {"ok": True, "kind": "ollama", "port": int(port), "pid": pid, "device": dev["id"],
               "name": dev["name"], "device_name": dev["name"], "adopted": bool(adopted),
               "already": bool(already), "version": version, "url": f"http://127.0.0.1:{int(port)}",
               "lease": lease, "users": list(users or [])}
        if note:
            ans["note"] = note
        return ans

    def _ollama_models(self):
        """(extra environment, plain note or None) for a private `ollama serve`: the owner's models
        folder (<folder>/Ollama, not on a Mac: see _chat_dir); else on Linux the models of the Ollama
        service when that's where this computer's models are (see linux_models_env). Nothing else, or
        when OLLAMA_MODELS is already set."""
        folder, kind = self._chat_dir()
        if kind == "folder":
            missing = self._models_missing()
            if missing:
                raise AgentError(missing)
            try:
                os.makedirs(folder, exist_ok=True)
            except OSError:
                raise AgentError(f"Couldn't make the chat models folder {folder}.") from None
            return {"OLLAMA_MODELS": folder}, None
        if not sys.platform.startswith("linux") or os.environ.get("OLLAMA_MODELS"):
            return {}, None
        return linux_models_env(os.path.join(os.path.expanduser("~"), ".ollama", "models"),
                                OLLAMA_LINUX_SERVICE_HOME)

    def _ollama_start(self, device: str | None = None, port: int | None = None, owner_pid: int | None = None,
                      lease: dict | None = None) -> dict:
        """Start (or adopt) the chat engine for one device: a private `ollama serve` on
        127.0.0.1:<port> that sees only that device, with node.json's ollama_env (see
        _ollama_env). On macOS an Ollama already answering on 11434 (the Ollama app) is adopted
        instead (device mps) and is never stopped by us; on Windows and Linux the Ollama app's
        11434 is never used. `lease`: as engine_start (owner_pid has become a lease there)."""
        if port is not None and int(port) == OLLAMA_APP_PORT and sys.platform != "darwin":
            raise AgentError(f"Port {OLLAMA_APP_PORT} belongs to the Ollama app; chat engines use ports from "
                             f"{OLLAMA_BASE_PORT} up.")
        ans = self.gpus()
        devs = {d["id"]: d for d in ans["gpus"]}
        if sys.platform == "darwin" and device in (None, "mps") and port in (None, OLLAMA_APP_PORT):
            ver = self._ollama_version(OLLAMA_APP_PORT)
            if ver is not None:
                return self._ollama_adopt(devs.get("mps") or {"id": "mps", "name": "Apple GPU"}, ver, lease)
            if port == OLLAMA_APP_PORT:
                raise AgentError("The Ollama app isn't running on this Mac (nothing answers on port 11434). "
                                 "Open Ollama, or start a chat engine without --port.")
        if device and (device not in devs or not devs[device].get("llm_usable")):
            ans = self.gpus(refresh=True)              # the card may have just come back
            devs = {d["id"]: d for d in ans["gpus"]}
        llm = ans["assign"].get("llm", [])
        if not device:
            device = next((i for i in llm if devs.get(i, {}).get("llm_usable")), None)
            if not device:
                raise AgentError("No graphics card (or processor) on this computer is set up and working for chat. "
                                 "Check the host's card settings.")
        dev = devs.get(device)
        if dev is None:
            raise AgentError("That graphics card isn't on this computer (any more).")
        short = "the processor" if device == "cpu" else gpumod.short_name(dev)
        if not dev.get("llm_usable"):
            raise AgentError(f"{short[:1].upper() + short[1:]} can't be used for chat right now: "
                             f"{dev.get('llm_why') or 'it is not working'}")
        if device not in llm:
            raise AgentError(f"{short[:1].upper() + short[1:]} isn't set up for chat on this host.")
        exe = self._ollama_bin()
        models_env, models_note = self._ollama_models()
        extra_env = dict(models_env)
        owner_env = self._ollama_env(dev)
        if "OLLAMA_MODELS" in owner_env:
            extra_env.pop("OLLAMA_NOPRUNE", None)  # the owner's own models folder: as they set it
            models_note = None
        extra_env.update(owner_env)
        key = f"ollama|{device}"
        proc, pid, already = None, None, False
        lease_id, fresh, users = None, False, []
        unknown_id = None                          # the waiting id this call got (no lease options; see _add_lease)
        self._wait_stopping("ollama", device)      # a stop of that engine in progress finishes first
        with self._engines_lock():
            st = self._engines_state()
            for p, r in list(st["running"].items()):
                if not self._rec_alive(r, p):
                    del st["running"][p]          # died (or its pid was reused) since we last looked
            # (One being stopped right now doesn't count: a fresh one starts beside it.)
            running = next(((int(p), r) for p, r in st["running"].items() if r.get("device") == device
                            and r.get("kind") == "ollama" and not r.get("adopted")
                            and not self._stopping(r)), None)
            if running:
                mine = self._ollama_is(running[1].get("pid"), running[1])
                if mine is False:
                    del st["running"][str(running[0])]   # that pid belongs to another program now
                    running = None
                elif mine is None and self._ollama_version(running[0], 1.5) is None:
                    if time.time() - float(running[1].get("started") or time.time()) > OLLAMA_WAIT + 60:
                        del st["running"][str(running[0])]   # can't be checked, long dead: forget, kill nothing
                        running = None
                    else:
                        raise AgentError(f"The chat engine is still starting on {short} and couldn't be checked just "
                                         "now. Give it a minute, then try again.")
            if running:
                port, pid = running[0], running[1]["pid"]
                already = True
                # Every caller's lease is kept (older agents kept only the newest --owner-pid, so
                # one client closing stopped the engine under the others).
                lease_id, changed, fresh = self._add_lease(st, running[1], lease, existed=True)
                unknown_id = self.added_unknown or self.joined_unknown
                users = self._users(running[1])
                if changed:
                    _save(self.engines_path, st)
            else:
                want = port or self._port_of(st["ports"].get(key))
                if want == OLLAMA_APP_PORT:
                    want = None
                if want and not port and str(want) in st["running"]:
                    want = None                   # (still held by an engine being stopped)
                if want and not port_free(want):
                    if port:
                        raise AgentError(f"Port {port} is already in use on this computer.")
                    want = None
                if want is None:
                    want = self._free_port(st, key, OLLAMA_BASE_PORT, "127.0.0.1")
                port = want
                self._record_port(st, key, port)
                proc = self._ollama_spawn(exe, dev, port, extra_env)
                pid = proc.pid
                rec = {"pid": pid, "device": device, "kind": "ollama", "started": time.time(), "name": dev["name"],
                       "bin": exe, "proc_start": proc_start(pid), "ollama_env": owner_env}
                lease_id, _, fresh = self._add_lease(st, rec, lease, existed=False)
                unknown_id = self.added_unknown or self.joined_unknown
                users = self._users(rec)
                st["running"][str(port)] = rec
                try:
                    _save(self.engines_path, st)
                except OSError:
                    self._stop_child(proc)
                    raise AgentError("Couldn't update this computer's list of running engines, so the new chat "
                                     "engine was stopped again. Give it a minute, then try again.") from None
        # Wait outside the lock (a second caller for the same engine waits here too).
        ver, timed_out = self._ollama_wait(port, pid, proc)
        if ver is not None:
            if unknown_id:
                self._waited_ok(port, pid, unknown_id)    # (a lease-less caller: held for good from now on)
            return self._poked(self._ollama_answer(port, pid, dev, ver, already=already, note=models_note,
                                                   lease=lease_id, users=users), fresh, port, device)
        log = os.path.join(self.home, f"ollama-{port}.log")
        tail = _tail(log, 20)
        # (Same as engine_start: a lease-less caller stops waiting - not "someone else"; another one
        # still waiting, and still running, is.)
        kept = self._start_failed(port, pid, lease_id, fresh, already, timed_out, unknown=unknown_id)
        if kept:
            gone = False                          # others still hold it: not this caller's to stop
        elif proc is not None:
            gone = self._stop_child(proc)         # our own child: the Popen handle proves the pid is ours
        else:
            rec = self._engines_state()["running"].get(str(port))
            mine = self._ollama_is(pid, rec if isinstance(rec, dict) and rec.get("pid") == pid else {})
            gone = mine is False or bool(mine and kill_tree(pid))
        if not kept:
            self._after_failed_start(port, pid, gone)
        if timed_out and kept:
            msg = (f"The chat engine (Ollama) on {short} didn't answer within {OLLAMA_WAIT} seconds. It was left "
                   "running, because someone else is using it.")
        elif timed_out:
            msg = f"Ollama didn't finish starting on {short} within {OLLAMA_WAIT} seconds, " + (
                "so it was stopped." if gone else "and it couldn't be stopped just now.")
        else:
            msg = f"Ollama stopped while starting on {short}."
        low = tail.lower()
        if "address already in use" in low or "only one usage of each socket" in low or "10048" in low:
            msg += " Another program took its network port; try again."
        elif "access is denied" in low or "permission denied" in low:
            msg += " This computer didn't let it read its files (permissions)."
        if tail:
            msg += "\n\nLast lines of its log:\n" + tail
        return {"error": msg, "log_tail": tail, "port": port}

    def _ollama_adopt(self, dev: dict, version: str, lease: dict | None = None) -> dict:
        """Record the Ollama answering on 11434 (the Mac's Ollama app) as this host's chat engine
        for `dev`, adopted: listed by `engines`, never stopped. Callers' leases are recorded on it
        all the same (they say who is using it); a release never stops it."""
        lp = listener_pid(OLLAMA_APP_PORT)
        key = str(OLLAMA_APP_PORT)
        with self._engines_lock():
            st = self._engines_state()
            rec = st["running"].get(key)
            if not (isinstance(rec, dict) and rec.get("kind") == "ollama" and rec.get("adopted")
                    and rec.get("device") == dev["id"] and rec.get("pid") == lp and self._rec_alive(rec, key)):
                old = rec if isinstance(rec, dict) and rec.get("adopted") else {}
                rec = {"pid": lp, "device": dev["id"], "kind": "ollama", "adopted": True,
                       "started": time.time(), "name": dev["name"], "proc_start": proc_start(lp) if lp else None}
                if isinstance(old.get("leases"), dict):
                    rec["leases"] = old["leases"]  # the app restarted: who uses it hasn't changed
                st["running"][key] = rec
                changed = True
            else:
                changed = False
            lease_id, lchanged, fresh = self._add_lease(st, rec, lease, existed=False)
            wid = self.added_unknown or self.joined_unknown
            if wid and self._answered(rec, wid):    # (it answers already: a lease-less caller holds it for good)
                lchanged = True
            users = self._users(rec)
            if changed or lchanged:
                _save(self.engines_path, st)
            pid = rec.get("pid")
        return self._poked(self._ollama_answer(OLLAMA_APP_PORT, pid, dev, version, already=True, adopted=True,
                                               lease=lease_id, users=users), fresh, OLLAMA_APP_PORT, dev["id"])

    def _ollama_spawn(self, exe: str, dev: dict, port: int, extra_env: dict | None = None) -> subprocess.Popen:
        """`ollama serve` on 127.0.0.1:<port>, seeing only `dev` (its models folder is Ollama's
        default one, shared with the Ollama app; extra_env: see _ollama_models)."""
        bind = gpumod.llm_support(dev)["env"]
        env = {k: v for k, v in os.environ.items() if k.upper() not in BIND_VARS and k.upper() != "OLLAMA_HOST"}
        env.update({str(k): str(v) for k, v in bind.items()})
        extra = {str(k): str(v) for k, v in (extra_env or {}).items()}
        env.update(extra)
        env["OLLAMA_HOST"] = f"127.0.0.1:{int(port)}"
        log = open(os.path.join(self.home, f"ollama-{port}.log"), "wb")
        try:
            log.write((time.strftime("# %Y-%m-%d %H:%M:%S ") + f"chat engine for {dev['name']} ({dev['id']})\n# "
                       + " ".join(f"{k}={v}" for k, v in sorted({**bind, **extra}.items()))
                       + f" OLLAMA_HOST={env['OLLAMA_HOST']}"
                       + f"\n# {exe} serve\n").encode("utf-8", "replace"))
            log.flush()
            return popen_detached([exe, "serve"], cwd=self.home, env=env, stdout=log, stderr=subprocess.STDOUT)
        finally:
            log.close()                           # the child has its own handle

    def _ollama_wait(self, port, pid, proc) -> tuple:
        """(version or None, timed_out)."""
        deadline = time.time() + OLLAMA_WAIT
        while time.time() < deadline:
            ver = self._ollama_version(port, 2)
            if ver is not None:
                return ver, False
            if proc is not None:
                if proc.poll() is not None:
                    return None, False
            elif not pid_alive(pid):
                return None, False
            time.sleep(0.5)
        return None, True

    def engine_stop(self, device: str | None = None, port: int | None = None, all_: bool = False,
                    kind: str = "comfy") -> dict:
        """Stop engines this agent started (or adopted), or the ComfyUI listening on a port —
        only ever the very process we recorded (same start time) or one whose command line is
        ComfyUI's main.py (or, for a recorded chat engine, `ollama serve`).

        --device stops that device's engine of `kind` (default comfy); --port stops whatever
        engine of ours is on that port; --all stops every engine of `kind` ("all" = every kind),
        and with the default kind also chat engines whose client process has exited (orphans).
        An adopted Ollama (the Mac's Ollama app) is never stopped: it is listed in `kept`.
        Each recorded engine stopped is told to the local host server (a poke, "stopped")."""
        if not (device or port or all_):
            raise AgentError("Say which engine to stop: --device ID, --port N or --all.")
        kind = kind or "comfy"
        if kind not in ENGINE_KINDS + ("all",):
            raise AgentError(f"Unknown engine kind '{kind}'. Kinds: {', '.join(ENGINE_KINDS)}, all.")

        def kind_ok(r):
            return kind == "all" or r.get("kind", "comfy") == kind

        targets, kept, notes = [], [], []
        with self._engines_lock():
            st = self._engines_state()
            for p, r in st["running"].items():
                if not isinstance(r, dict):
                    continue
                by_name = bool((device and r.get("device") == device and kind_ok(r)) or (port and int(p) == int(port)))
                if not (by_name or (all_ and (kind_ok(r) or (kind == "comfy" and self._orphan(r))))):
                    continue
                if self._app_ollama(r):
                    if by_name:                   # asked for by name: say why it is still running
                        kept.append(int(p))
                        notes.append(f"Port {p}: that's this computer's own Ollama app, so it was left running.")
                    continue
                # Marked under the lock: a start for that card meanwhile waits for this stop and then
                # starts a fresh engine, instead of being handed the one going away.
                self._mark_stopping(r)
                targets.append((int(p), dict(r)))
            if targets:
                _save(self.engines_path, st)
        stopped, kill_notes = self._kill_recorded(targets)
        notes += kill_notes
        if port and not targets and not kept and kind == "ollama":
            # Chat engines are only ever stopped from our own records: an Ollama found on a port
            # (the Ollama app, someone's own `ollama serve`) is never ours to stop.
            if listener_pid(int(port)):
                notes.append(f"Port {port}: that program wasn't started by this host, so it was left alone.")
        elif port and not targets and not kept:
            # Not one of ours: stop it only if it really is ComfyUI - this host's main.py, or a
            # main.py that answers ComfyUI's API on that very port - serving that port.
            lp = listener_pid(int(port))
            if lp:
                cl = proc_cmdline(lp)
                mains = [os.path.join(self.comfy_root, "main.py")]
                if cl is None:
                    notes.append(f"Couldn't check what is using port {port} just now, so it was left alone.")
                elif comfy_cmdline(cl, mains, int(port)) or (
                        comfy_cmdline(cl, mains, int(port), loose=True)
                        and self._stats(int(port), self._engine_cfg()["listen"], 1.5) is not None):
                    if kill_tree(lp):
                        stopped.append(int(port))
                    else:
                        notes.append(f"Couldn't stop the ComfyUI on port {port}.")
                else:
                    notes.append(f"Something other than ComfyUI is using port {port}, so it was left alone.")
        res = {"ok": True, "stopped": sorted(stopped)}
        if kept:
            res["kept"] = sorted(kept)
        if notes:
            res["message"] = " ".join(notes)
        self._poke_stopped(targets, stopped)      # (every lease on them ended with them)
        return res

    def engine_release(self, lease_id: str | None = None, name: str | None = None, all_: bool = False,
                       keep_warm: int = 0) -> dict:
        """Let go of a lease (engine-release --lease ID), or of every named lease with that name
        (--lease-name NAME --all: the PC Suite's start-up clean-up on an ssh host). Leases that
        have ended are dropped too. An engine left with no live lease keeps running for keep_warm
        seconds (a "warm" lease; engine-sweep stops it after that) or, without keep_warm, is
        stopped right away through the same checks as engine-stop. An adopted Ollama (the Mac's
        Ollama app) is never stopped (listed in "kept"); an adopted ComfyUI (the Mac's start.sh
        one) is stopped like ours once its last lease goes, as engine-stop always did, so every
        caller (the PC Suite over ssh, host.py, a local Suite) behaves the same.

        {"ok", "released": bool, "count": leases let go of, "port"/"kind" (--lease), "stopped": [ports],
         "still_used_by": [{role, by, label}], "warm_until": epoch or null, "engines": [one per
         engine touched], "sharing": the local host server's note (optional)}. There is a
        "message" only when an engine that should have stopped couldn't be; an engine found
        already gone (its pid now another program's) is listed in "stopped", with a "note"."""
        if lease_id is not None and name is not None:
            raise AgentError("Give --lease or --lease-name, not both.")
        if lease_id is None and name is None:
            raise AgentError("Say which lease to let go of: --lease ID (or --lease-name NAME --all).")
        if lease_id is not None:
            if all_:
                raise AgentError("--all goes with --lease-name, not with --lease.")
            lease_id = str(lease_id).strip()
            if not LEASE_ID_RE.match(lease_id):
                raise AgentError("--lease must be a lease id from engine-start (like L-3f9a0c12).")
        else:
            name = str(name).strip()
            if not LEASE_NAME_RE.match(name):
                raise AgentError("--lease-name must be 1 to 80 letters, digits or @._:- (e.g. pc-suite@3e1170c0).")
            if not all_:
                raise AgentError("--lease-name goes with --all (it lets go of that name on every engine).")
        keep_warm = int(keep_warm or 0)
        if not 0 <= keep_warm <= KEEP_WARM_MAX:
            raise AgentError(f"--keep-warm must be a number of seconds from 0 to {KEEP_WARM_MAX}.")
        now = _now()
        count, infos, targets, restore = 0, [], [], {}
        with self._engines_lock():
            st = self._engines_state()
            changed = False
            for p, r in sorted(st["running"].items(), key=lambda x: int(x[0])):
                leases = r.get("leases") if isinstance(r, dict) else None
                if not isinstance(leases, dict):
                    continue
                if lease_id is not None:
                    mine = [lease_id] if lease_id in leases else []
                else:
                    mine = [k for k, x in leases.items() if isinstance(x, dict) and x.get("holder") == "named"
                            and x.get("name") == name]
                if not mine:
                    continue
                taken = {k: leases.pop(k) for k in mine}
                count += len(taken)
                changed = True
                self._prune_leases(r, now)
                info = {"port": int(p), "kind": r.get("kind", "comfy"), "device": r.get("device"),
                        "stopped": False, "still_used_by": self._users(r, now), "warm_until": None}
                others = any(lease_live(x, now) for x in leases.values()
                             if isinstance(x, dict) and x.get("holder") != "warm")
                if others or self._stopping(r):
                    info["warm_until"] = self._warm_until(r, now)   # (in use, or already going away)
                elif self._app_ollama(r):
                    info["kept"] = True            # the Ollama app: not ours to stop
                elif keep_warm > 0:
                    first = next((x for x in taken.values() if isinstance(x, dict)), {})
                    until = max(now + keep_warm, self._warm_until(r, now) or 0)
                    for k in [k for k, x in leases.items() if isinstance(x, dict) and x.get("holder") == "warm"]:
                        del leases[k]
                    leases[self._new_lease_id(st, r)] = {
                        "holder": "warm", "expires": until, "role": first.get("role") or "owner",
                        "by": first.get("by") or "unknown", "label": first.get("label"), "since": now}
                    info["warm_until"] = until
                elif self._warm_until(r, now):
                    info["warm_until"] = self._warm_until(r, now)   # someone's keep-warm still runs
                else:
                    self._mark_stopping(r)
                    targets.append((int(p), dict(r)))
                    restore[int(p)] = taken
                infos.append(info)
            if changed:
                _save(self.engines_path, st)
        stopped, notes = self._kill_recorded(targets, restore) if targets else ([], [])
        back = set(self.restored_ports) if targets else set()
        # An engine whose pid another program has now was already gone: it no longer runs, so the
        # let-go is done (a "note", not a "message" that callers read as a failed stop).
        reused = dict(self.reused_ports) if targets else {}
        notes = [n for n in notes if n not in reused.values()]
        stopped = sorted(set(stopped) | set(reused))
        for info in infos:
            if info["port"] in stopped:
                info.update(stopped=True, still_used_by=[], warm_until=None)
            elif info["port"] in back:
                info["kept_lease"] = True          # couldn't be stopped: the lease is held again (try again)
                count -= len(restore.get(info["port"]) or {})
        infos_poke = [i for i in infos if not i.get("kept_lease")]
        res = {"ok": True, "released": bool(count), "count": count, "stopped": sorted(stopped)}
        users, warm = [], [i["warm_until"] for i in infos if i["warm_until"]]
        for i in infos:
            users += [u for u in i["still_used_by"] if u not in users]
        res.update(still_used_by=users, warm_until=max(warm) if warm else None, engines=infos)
        if lease_id is not None and infos:
            res.update(port=infos[0]["port"], kind=infos[0]["kind"])
            if infos[0].get("kept"):
                res["kept"] = [infos[0]["port"]]
        if not count and not back:
            res["note"] = ("That lease isn't held any more (it was let go of already, or its engine stopped)."
                           if lease_id is not None else "No engine here had a lease by that name.")
        elif reused:
            res["note"] = " ".join(reused[p] for p in sorted(reused))
        if notes:
            res["message"] = " ".join(notes)
        for info in infos_poke:                    # after the stop, so the host server sees the end state
            note = self._poke(info["port"], info["device"], "released")
            if note is not None:
                info["sharing"] = note
                res.setdefault("sharing", note)
        return res

    def engine_sweep(self, port: int | None = None, kind: str = "all") -> dict:
        """Stop our engines that nobody holds a live lease on any more (their programs exited,
        their named leases and keep-warm time ran out), dropping the ended leases. Engines
        recorded without leases (older callers) are never swept (only engine-stop stops those) -
        except a start by callers without lease options that never answered any of them while
        none of them runs any more (ended without a word: see _add_lease) - nor is the Mac's
        Ollama app; an adopted ComfyUI with leases is swept like ours (as
        engine-release stops it). Each stopped engine is told to the local host server (a poke,
        "swept": nobody held it any more - not "stopped", which is a forced stop, the owner's Stop
        that the line doesn't undo). {"ok", "stopped": [ports], "in_use": [ports still held]}
        (+ "message" when one couldn't be stopped)."""
        kind = kind or "all"
        if kind not in ENGINE_KINDS + ("all",):
            raise AgentError(f"Unknown engine kind '{kind}'. Kinds: {', '.join(ENGINE_KINDS)}, all.")
        now = _now()
        targets, in_use = [], []
        with self._engines_lock():
            st = self._engines_state()
            changed = False
            for p, r in list(st["running"].items()):
                if not isinstance(r, dict) or (port and int(p) != int(port)):
                    continue
                if kind != "all" and r.get("kind", "comfy") != kind:
                    continue
                if not self._rec_alive(r, p):
                    del st["running"][p]           # exited on its own: forget it (and its leases)
                    changed = True
                    continue
                leases = r.get("leases")
                if self._app_ollama(r) or self._stopping(r):
                    continue
                if not isinstance(leases, dict):
                    if isinstance(r.get("waiting"), list) and not waiting_live(r["waiting"]):
                        self._mark_stopping(r)    # nobody waits for it any more: nobody holds it
                        changed = True
                        targets.append((int(p), dict(r)))
                    continue
                if self._prune_leases(r, now):
                    changed = True
                if any(lease_live(x, now) for x in leases.values()):
                    in_use.append(int(p))
                    continue
                self._mark_stopping(r)
                changed = True
                targets.append((int(p), dict(r)))
            if changed:
                _save(self.engines_path, st)
        stopped, notes = self._kill_recorded(targets) if targets else ([], [])
        res = {"ok": True, "stopped": sorted(stopped), "in_use": sorted(in_use)}
        if notes:
            res["message"] = " ".join(notes)
        self._poke_stopped(targets, stopped, "swept")
        return res

    @staticmethod
    def _app_ollama(r: dict) -> bool:
        """Is this record the adopted Ollama app (the Mac's own, on 11434)? It is never stopped by
        a release, a sweep or engine-stop. (An adopted ComfyUI - the Mac's start.sh one - is.)"""
        return bool(r.get("adopted")) and r.get("kind") == "ollama"

    def _poke_stopped(self, targets: list, stopped: list, change: str = "stopped") -> None:
        """Tell the local host server about engines a forced stop ("change": "stopped") or a sweep
        ("swept") ended, a poke per stopped engine, so it doesn't keep its door to a dead port open.
        (Only "stopped" is the owner's Stop to the line: it doesn't start that engine again by
        itself. A sweep stops an engine nobody holds any more; the line may need it again.)
        The first poke that gets no answer ends it (no host server, or a slow one): at most
        POKE_TIMEOUT in all when nothing answers. Each poke carries the stopped engine's recorded
        pid ("pid", when there is one): a host server that gets it late - after the line already
        started a new engine on that port - can tell it isn't about the engine there now."""
        dev = {p: r.get("device") for p, r in targets}
        pids = {p: r.get("pid") for p, r in targets}
        for p in sorted(set(stopped)):
            if p not in dev:
                continue
            pid = pids.get(p)
            ans = (self._poke(p, dev[p], change, pid=pid) if type(pid) is int and pid > 0
                   else self._poke(p, dev[p], change))
            if ans is None:
                break

    def engines(self) -> dict:
        """Every engine this agent started or adopted, both kinds. Ollama rows also carry
        `version` (null when it isn't answering), `url` and `ollama_env` (the settings it was
        started with). Every row has `users` ([{role, by, label, live}]: who holds it; an engine
        started without leases shows one "unknown" user), `warm_until` (epoch seconds or null),
        `leased` (whether it is managed through leases) and `stopping`."""
        with self._engines_lock():
            st = self._engines_state()
            rows, dead = [], []
            now = _now()
            for p, r in sorted(st["running"].items(), key=lambda x: int(x[0])):
                if not isinstance(r, dict):
                    dead.append(p)
                    continue
                alive = self._rec_alive(r, p)
                row = {"device": r.get("device"), "kind": r.get("kind", "comfy"), "port": int(p),
                       "pid": r.get("pid"), "name": r.get("name"), "started": r.get("started"),
                       "adopted": bool(r.get("adopted")), "alive": alive,
                       "users": self._users(r, now, with_live=True), "warm_until": self._warm_until(r, now),
                       "leased": isinstance(r.get("leases"), dict), "stopping": self._stopping(r)}
                if row["kind"] == "ollama":
                    ver = self._ollama_version(int(p), 1.5) if alive else None
                    row.update(answering=ver is not None, version=ver, url=f"http://127.0.0.1:{int(p)}")
                    if isinstance(r.get("ollama_env"), dict):
                        row["ollama_env"] = r["ollama_env"]
                else:
                    row["answering"] = bool(alive and self._stats(int(p), self._engine_cfg()["listen"], 1.5))
                rows.append(row)
                if not alive:
                    dead.append(p)
            if dead:                              # forget engines that have exited
                for p in dead:
                    del st["running"][p]
                _save(self.engines_path, st)
        return {"engines": rows, "ports": st["ports"]}

    # ========================================================================= catalog
    def _hf_info(self, repos: set, refresh: bool) -> dict:
        """{repo: {"gated": bool, "files": {path: size}}} from the HF API, cached."""
        cache = _load(self.hf_cache, {})
        # Re-ask for repos we never got a clean answer for (and everything on --refresh).
        todo = [r for r in repos if refresh or r not in cache or cache[r].get("error")]

        def get_json(url, timeout):
            # Anonymous HF API calls are rate limited: back off on 429 and retry.
            for attempt in range(6):
                try:
                    req = urllib.request.Request(url, headers={"User-Agent": UA})
                    with urllib.request.urlopen(req, timeout=timeout) as r:
                        return json.load(r)
                except urllib.error.HTTPError as e:
                    if e.code != 429 or attempt == 5:
                        raise
                    wait = float(e.headers.get("Retry-After") or 0) or 2 * (attempt + 1)
                    time.sleep(min(wait, 30))

        def fetch(repo):
            try:
                meta = get_json(f"https://huggingface.co/api/models/{repo}", 30)
                gated = bool(meta.get("gated")) or bool(meta.get("private"))
                files = {}
                if not gated:
                    for f in get_json(f"https://huggingface.co/api/models/{repo}/tree/main?recursive=true", 60):
                        if f.get("type") == "file":
                            files[f["path"]] = (f.get("lfs") or {}).get("size") or f.get("size")
                return repo, {"gated": gated, "files": files}
            except urllib.error.HTTPError as e:
                if e.code in (401, 404):      # doesn't exist (or private): a settled answer
                    return repo, {"gated": None, "files": {}, "absent": True}
                return repo, {"gated": None, "files": {}, "error": str(e)[:120]}
            except Exception as e:  # noqa: BLE001 - unknown repo state: treat as unavailable
                return repo, {"gated": None, "files": {}, "error": str(e)[:120]}

        if todo:
            with ThreadPoolExecutor(2) as ex:
                for repo, info in ex.map(fetch, todo):
                    # Never replace a good answer with a failed one.
                    if not (info.get("error") and repo in cache and not cache[repo].get("error")):
                        cache[repo] = info
            _save(self.hf_cache, cache)
        return cache

    def _installed(self, folder: str, file: str) -> bool:
        return any(os.path.isfile(os.path.join(d, folder, file)) for d in self._model_dirs())

    def _build_catalog(self, refresh: bool = False) -> dict:
        tdir = self._templates_required()
        index = os.path.join(tdir, "index.json")
        cats = _load(index, [])
        entries, model_refs = [], {}
        for c in cats:
            for t in c.get("templates", []):
                if t.get("openSource") is False:          # partner/API: sign-in + credits
                    continue
                wf = _load(os.path.join(tdir, t["name"] + ".json"), None)
                if not isinstance(wf, dict):
                    continue
                files = {}
                for n in _walk_nodes(wf):
                    for m in (n.get("properties") or {}).get("models") or []:
                        if m.get("name") and m.get("directory"):
                            files[(m["directory"], m["name"])] = m.get("url") or ""
                entries.append((c, t, files, wf))
                for k, url in files.items():
                    model_refs.setdefault(k, url)
        repos = set()
        for url in model_refs.values():
            m = HF_RE.match(url)
            if m:
                repos.add(m.group(1))
        hf = self._hf_info(repos | set(MIRROR_REPOS), refresh)
        # file name -> (url, size) in repos that need no login, for swapping in a free copy of a
        # file whose original repo is login-locked.
        open_copies = {}
        for repo in sorted(hf, key=lambda r: (not r.startswith("Comfy-Org/"), r)):
            info = hf[repo]
            if info.get("gated") is False:
                for path, size in (info.get("files") or {}).items():
                    open_copies.setdefault(os.path.basename(path),
                                           (f"https://huggingface.co/{repo}/resolve/main/{path}", size))

        def model_info(k, url):
            m = HF_RE.match(url)
            info = {"folder": k[0], "file": k[1], "url": url.split("?")[0], "size": None, "gated": None}
            if m:
                repo = hf.get(m.group(1), {})
                info["gated"] = repo.get("gated")
                info["size"] = (repo.get("files") or {}).get(urllib.parse.unquote(m.group(3)))
                info["url"] = info["url"].replace("/blob/", "/resolve/", 1)
            if info["gated"] is not False and k[1] in open_copies:
                info["url"], info["size"] = open_copies[k[1]]
                info["gated"], info["mirror"] = False, True
            if info["gated"] is not False and self._installed(*k):
                # Already on this computer, so nothing to download — but it can't be fetched again.
                info["gated"], info["needs_login"] = False, True
            return info

        appspecs = _load(APPSPECS, {})
        templates = []
        for c, t, files, wf in entries:
            models = [model_info(k, u) for k, u in sorted(files.items())]
            blocked = [m["file"] for m in models if m["gated"] is not False]
            outputs = (t.get("io") or {}).get("outputs", [])
            output_nodes = [o.get("nodeId") for o in outputs]
            templates.append({
                "name": t["name"], "title": t.get("title", t["name"]),
                "description": t.get("description", ""),
                "section": SECTIONS.get(c.get("title"), c.get("title")),
                "media": t.get("mediaType"), "tags": t.get("tags", []),
                "model_names": t.get("models", []), "date": t.get("date"),
                "usage": t.get("usage", 0),
                "inputs": [i.get("mediaType") for i in (t.get("io") or {}).get("inputs", [])],
                "outputs": [o.get("mediaType") for o in outputs],
                "output_nodes": output_nodes,
                "models": models,
                "size": sum(m["size"] or 0 for m in models),
                # Needs a login (or HF didn't answer): not offered.
                "blocked": blocked,
                "app": _validate_app(appspecs.get(t["name"]), wf, output_nodes),
            })
        cat = {"built": time.time(), "agent_version": AGENT_VERSION, "templates_dir": tdir,
               "index_mtime": _mtime(index), "appspecs_mtime": _mtime(APPSPECS), "models_dir": self.models,
               "templates": [t for t in templates if not t["blocked"]],
               "hidden_login": sorted(t["name"] for t in templates if t["blocked"])}
        _save(self.catalog_path, cat)
        return cat

    def _catalog_stale(self, cat: dict) -> bool:
        tdir = self.templates_dir()
        if (cat.get("agent_version") != AGENT_VERSION or cat.get("templates_dir") != tdir
                or cat.get("models_dir") != self.models
                or cat.get("index_mtime") != _mtime(os.path.join(tdir, "index.json"))
                or cat.get("appspecs_mtime") != _mtime(APPSPECS)):
            return True
        # Hugging Face didn't answer for some repos last time: ask again once in a while.
        if time.time() - cat.get("built", 0) > CATALOG_RETRY_AGE:
            hf = _load(self.hf_cache, {})
            if any(isinstance(v, dict) and v.get("error") for v in hf.values()):
                return True
        # A login-only model was only offered because it was installed; it's gone now.
        return any(m.get("needs_login") and not self._installed(m["folder"], m["file"])
                   for t in cat.get("templates", []) for m in t.get("models", []))

    def catalog(self, refresh: bool = False) -> dict:
        self._templates_required()
        cat = None if refresh else _load(self.catalog_path, None)
        if not isinstance(cat, dict) or "templates" not in cat or self._catalog_stale(cat):
            cat = self._build_catalog(refresh)
        return cat

    def status(self) -> dict:
        cat = self.catalog(False)
        res = {}
        for t in cat["templates"]:
            missing = [m for m in t["models"] if not self._installed(m["folder"], m["file"])]
            row = {"missing": len(missing), "missing_bytes": sum(m["size"] or 0 for m in missing)}
            login = [m["file"] for m in missing if m.get("needs_login")]
            if login:
                row["needs_login"] = login
            res[t["name"]] = row
        return {"templates": res, "jobs": self.jobs()["jobs"], "disk_free": self._free()}

    # ============================================================================ jobs
    def _job_path(self, jid: str) -> str:
        if not JOB_ID_RE.match(str(jid or "")):
            raise AgentError("That download id isn't valid.")
        return os.path.join(self.jobs_dir, jid + ".json")

    def _job_live(self, j: dict) -> bool:
        """Still downloading? The worker's pid must be alive and its heartbeat recent (so a pid
        reused by another program after a reboot doesn't count)."""
        if j.get("state") not in ("queued", "running") or not pid_alive(j.get("pid")):
            return False
        return time.time() - float(j.get("beat") or j.get("started") or 0) < JOB_STALE

    def _all_jobs(self) -> list:
        res = []
        for p in sorted(glob.glob(os.path.join(self.jobs_dir, "*.json"))):
            j = _load(p, None)
            if isinstance(j, dict) and j.get("id"):
                res.append(j)
        return res

    def _view(self, j: dict) -> dict:
        state = j.get("state")
        if state in ("queued", "running") and not self._job_live(j):
            state = "stopped"                     # the worker died without finishing (reboot, killed)
        v = {k: j.get(k) for k in ("id", "label", "done_bytes", "total_bytes", "rate", "error", "started",
                                   "current", "template", "kind")}
        v["state"] = state
        v["files"] = len(j.get("files") or [])
        if state != "running":
            v["rate"] = 0
        return v

    def jobs(self) -> dict:
        """The newest 30 downloads, plus every older one still running, so a long download is
        never pushed off the list (the Suite cancels what this lists when it closes)."""
        everything = self._all_jobs()
        older_live = [j for j in everything[:-30] if self._job_live(j)]
        return {"jobs": [self._view(j) for j in older_live + everything[-30:]]}

    def job(self, jid: str) -> dict:
        j = _load(self._job_path(jid), None)
        if not isinstance(j, dict):
            raise AgentError("There's no such download.")
        res = dict(j)
        res.update(self._view(j))
        res["files"] = j.get("files") or []
        return res

    def _live_files(self) -> dict:
        """{(folder, file): job id} for files a live job still has to fetch."""
        res = {}
        for j in self._all_jobs():
            if self._job_live(j):
                for f in j.get("files") or []:
                    key = (f["folder"], f["file"])
                    if not self._installed(*key):
                        res[key] = j["id"]
        return res

    def _owed(self) -> int:
        """Bytes live jobs still have to write (expected size minus what their .part has)."""
        owed, seen = 0, set()
        for j in self._all_jobs():
            if not self._job_live(j):
                continue
            for f in j.get("files") or []:
                key = (f["folder"], f["file"])
                if key in seen or self._installed(*key):
                    continue
                seen.add(key)
                part = os.path.join(self.models, f["folder"], f["file"] + ".part")
                have = os.path.getsize(part) if os.path.isfile(part) else 0
                owed += max(0, (f.get("size") or 0) - have)
        return owed

    def _check_space(self, need: int) -> None:
        free, owed = self._free(), self._owed()
        if need + owed > free - RESERVE_MARGIN:
            running = f" plus {_gb(owed)} for downloads already running" if owed else ""
            raise AgentError(f"Not enough disk space on this computer: this needs {_gb(need)}{running}, "
                             f"and {_gb(free)} is free ({_gb(RESERVE_MARGIN)} is kept spare).")

    def _new_job(self, label: str, files: list, template: str | None = None, kind: str = "install",
                 extra: dict | None = None) -> str:
        os.makedirs(self.jobs_dir, exist_ok=True)
        jid = time.strftime("%Y%m%d-%H%M%S") + "-" + str(os.getpid())
        n = 1
        while os.path.exists(os.path.join(self.jobs_dir, jid + ".json")):
            n += 1
            jid = time.strftime("%Y%m%d-%H%M%S") + "-" + str(os.getpid()) + "-" + str(n)
        now = time.time()
        job = {"id": jid, "label": label, "template": template, "kind": kind, "state": "queued", "files": files,
               "started": now, "beat": now, "done_bytes": 0, "rate": 0, "error": None, "current": None,
               "total_bytes": sum(f.get("size") or 0 for f in files), "pid": None}
        job.update(extra or {})
        path = self._job_path(jid)
        _save(path, job)
        with open(os.path.join(self.jobs_dir, jid + ".log"), "wb") as log:
            proc = popen_detached([sys.executable, "-s", os.path.abspath(__file__), "--home", self.home,
                                   "_worker", jid], cwd=self.home, stdout=subprocess.DEVNULL, stderr=log)
        # The worker waits until its pid is recorded here before it touches the job file. Its
        # start time lets cancel() tell it from a process that reuses the pid later. Re-read the
        # file first so a cancel that came in meanwhile isn't overwritten (the worker then quits).
        started = proc_start(proc.pid)            # before the re-read: keeps the read-to-write gap tiny
        cur = _load(path, None)
        job = cur if isinstance(cur, dict) else job
        job.update(pid=proc.pid, pid_start=started)
        _save(path, job)
        return jid

    def install(self, names: list) -> dict:
        if not names:
            raise AgentError("Say which template to download.")
        self._downloads_ok()
        cat = {t["name"]: t for t in self.catalog(False)["templates"]}
        live = self._live_files()
        files, seen, waits, need = [], set(), set(), 0
        for n in names:
            t = cat.get(n)
            if not t:
                raise AgentError(f"'{n}' isn't available on this computer (unknown, or its models need a sign-in).")
            for m in t["models"]:
                key = (m["folder"], m["file"])
                if key in seen or self._installed(*key):
                    continue
                seen.add(key)
                if m.get("needs_login"):
                    raise AgentError(f"{m['file']} needs a Hugging Face sign-in to download, so "
                                     f"'{t['title']}' can't be set up automatically.")
                if not m.get("url"):
                    raise AgentError(f"There's no download link for {m['file']}.")
                f = {"folder": m["folder"], "file": m["file"], "url": m["url"], "size": m["size"]}
                if key in live:
                    # Another download is already fetching it: this job waits for that file
                    # instead of fetching it a second time (and finishes only when it's there).
                    waits.add(live[key])
                    f["shared"] = True
                else:
                    need += m["size"] or 0
                files.append(f)
        if not files:
            return {"job": None, "message": "everything is already installed"}
        if all(f.get("shared") for f in files):
            return {"job": sorted(waits)[-1], "message": "already downloading"}
        self._check_space(need)
        jid = self._new_job(", ".join(cat[n]["title"] for n in names), files,
                            template=names[0] if len(names) == 1 else None)
        res = {"job": jid}
        if waits:
            res["waits_for"] = sorted(waits)
        return res

    def _probe_url(self, url: str) -> tuple:
        """(size or None, file name from the server or None) via HEAD; plain errors."""
        def head(u):
            req = urllib.request.Request(u, method="HEAD", headers={"User-Agent": UA})
            try:
                return urllib.request.urlopen(req, timeout=20)
            except urllib.error.HTTPError as e:
                if e.code not in (403, 405, 501):
                    raise
            # The server doesn't do HEAD (or, like Civitai's signed storage links, only allows
            # GET): ask for the first byte instead.
            req = urllib.request.Request(u, headers={"User-Agent": UA, "Range": "bytes=0-0"})
            return urllib.request.urlopen(req, timeout=20)
        try:
            with head(url) as r:
                total = re.search(r"/(\d+)\s*$", r.headers.get("content-range") or "")
                size = int(r.headers.get("x-linked-size") or (total.group(1) if total else 0)
                           or r.headers.get("content-length") or 0) or None
                name = None
                cd = r.headers.get("content-disposition") or ""
                m = re.search(r"filename\*=(?:UTF-8'')?([^;]+)", cd, re.I) or re.search(r'filename="?([^";]+)', cd, re.I)
                if m:
                    name = urllib.parse.unquote(m.group(1).strip().strip('"'))
                if not name:
                    q = urllib.parse.parse_qs(urllib.parse.urlsplit(r.geturl()).query)
                    m = re.search(r'filename="?([^";]+)', (q.get("response-content-disposition") or [""])[0])
                    if m:
                        name = urllib.parse.unquote(m.group(1))
                return size, name
        except urllib.error.HTTPError as e:
            if e.code in (401, 403):
                raise AgentError("That file needs a sign-in to download, so it was skipped.") from None
            if e.code == 404:
                raise AgentError("There's nothing at that link (404).") from None
            raise AgentError(f"The server answered with error {e.code}.") from None
        except Exception as e:  # noqa: BLE001
            host = urllib.parse.urlsplit(url).hostname or "the server"
            raise AgentError(f"Couldn't reach {host} ({getattr(e, 'reason', e)}).") from None

    def _catalog_match(self, url: str, base: str):
        """(folder, file) of a catalog template model with that link or that file name."""
        cat = _load(self.catalog_path, None)
        if not isinstance(cat, dict):
            return None
        bare = url.split("?")[0]
        by_name = None
        for t in cat.get("templates", []):
            for m in t.get("models", []):
                if m.get("url") == bare:
                    return m["folder"], m["file"]
                if by_name is None and os.path.basename(m.get("file", "")) == base:
                    by_name = (m["folder"], m["file"])
        return by_name

    def add(self, url: str, folder: str = "auto", file: str | None = None) -> dict:
        """Download one model file (Hugging Face, Civitai or a direct link) into this host's models."""
        url = (url or "").strip()
        named = bool(file) and url.lower().startswith(("http://", "https://")) \
            and (file or "").strip().lower().endswith(MODEL_EXTS)
        if not is_model_url(url) and not named:
            raise AgentError("That link isn't a model file download. Use a Hugging Face file link "
                             "(…/resolve/main/…), a Civitai download link, or a direct link to a "
                             ".safetensors / .gguf / … file.")
        folder = (folder or "auto").strip()
        if folder != "auto" and not re.fullmatch(r"[A-Za-z0-9_\-]+", folder):
            raise AgentError("That folder name isn't valid.")
        self._downloads_ok()
        if file:
            file = file.strip()
            if ("/" in file or "\\" in file or file.startswith(".") or not file.lower().endswith(MODEL_EXTS)
                    or not re.fullmatch(r"[^<>:\"|?*\x00-\x1f]+", file)):
                raise AgentError("That file name isn't valid (it must end in .safetensors, .gguf, .ckpt, …).")
        m = HF_RE.match(url)
        if m:
            url = url.replace("/blob/", "/resolve/", 1)
        size, served_name = self._probe_url(url)
        repo, path = None, None
        if m:
            repo, path = m.group(1), urllib.parse.unquote(m.group(3))
        else:
            path = served_name or urllib.parse.unquote(urllib.parse.urlsplit(url).path).rsplit("/", 1)[-1]
        base = os.path.basename(path)
        match = self._catalog_match(url, file or base)
        if file and match and match[1] != file and not (repo and file == target_name(repo, path)):
            match = None              # the user picked their own name: respect it
        if match and folder not in ("auto", match[0]):
            match = None              # the user picked another folder on purpose
        if match:
            file = match[1]           # templates look for exactly this name
        if folder == "auto":
            if match:
                folder = match[0]
            else:
                tags, pipe = [], None
                if repo:
                    try:
                        req = urllib.request.Request(f"https://huggingface.co/api/models/{repo}",
                                                     headers={"User-Agent": UA})
                        with urllib.request.urlopen(req, timeout=10) as r:
                            meta = json.load(r)
                        tags, pipe = meta.get("tags") or [], meta.get("pipeline_tag")
                    except Exception:  # noqa: BLE001 - only a hint for the folder guess
                        pass
                folder = guess_folder(path, size, "lora" in tags, pipe)
        if not file:
            if match and match[0] == folder:
                file = match[1]
            elif repo:
                file = target_name(repo, path)
            else:
                file = re.sub(r"[^A-Za-z0-9._-]", "_", base).lstrip(".")
            if not file.lower().endswith(MODEL_EXTS):
                raise AgentError("Couldn't tell what kind of model file that link is; give it a file name "
                                 "ending in .safetensors, .gguf, … .")
        key = (folder, file)
        live = self._live_files()
        if key in live:
            return {"job": live[key], "message": "already downloading", "folder": folder, "file": file}
        dest = next((p for p in (os.path.join(d, folder, file) for d in self._model_dirs()) if os.path.isfile(p)),
                    os.path.join(self.models, folder, file))
        if os.path.isfile(dest):
            if size is None or os.path.getsize(dest) == size:
                return {"job": None, "message": "already installed", "folder": folder, "file": file}
            raise AgentError(f"A different file named {file} is already in {folder}.")
        self._check_space(size or 0)
        jid = self._new_job(file, [{"folder": folder, "file": file, "url": url, "size": size}], kind="add")
        return {"job": jid, "folder": folder, "file": file, "size": size}

    def _file_lock(self, dest: str, jid: str = "") -> FileLock:
        def stale(info):                          # the job holding it is no longer downloading
            owner = info.get("owner")
            if not owner or not JOB_ID_RE.match(owner):
                return False
            j = _load(os.path.join(self.jobs_dir, owner + ".json"), None)
            return not (isinstance(j, dict) and j.get("state") in ("queued", "running")
                        and time.time() - float(j.get("beat") or 0) < JOB_STALE)
        return FileLock(dest + ".lock", owner=jid, timeout=0, stale=stale)

    def _part_busy(self, dest: str) -> bool:
        lk = self._file_lock(dest)
        if os.path.exists(lk.path) and not lk.is_stale():
            return True
        folder = os.path.basename(os.path.dirname(dest))
        return (folder, os.path.basename(dest)) in self._live_files()

    def cancel(self, jid: str) -> dict:
        path = self._job_path(jid)
        j = _load(path, None)
        if not isinstance(j, dict):
            raise AgentError("There's no such download.")
        if j.get("state") == "done":
            return {"ok": True, "state": "done"}
        if j.get("state") in ("queued", "running"):
            # The worker (and, when a launcher started it, its parent): pid -> recorded start time.
            procs = {}
            for pid, started in ((j.get("pid"), j.get("pid_start")), (j.get("worker_pid"), j.get("worker_start"))):
                if pid:
                    procs[pid] = procs.get(pid) or started
            for pid, started in procs.items():
                mine = self._worker_is(pid, started, jid)
                if mine is None:
                    if time.time() - float(j.get("beat") or j.get("started") or 0) >= JOB_STALE:
                        continue                  # no heartbeat for minutes: the worker is gone (see _job_live)
                    # Can't tell whether it's still our worker: don't report "cancelled" (or free
                    # its file locks) while it may still be downloading.
                    raise AgentError("Couldn't stop that download just now. Give it a minute, then try again.")
                if mine and not kill_tree(pid):
                    raise AgentError("Couldn't stop that download; try again.")
                # mine is False: gone, or the pid belongs to something else now (never touch it).
            j = _load(path, j)                    # it may have finished meanwhile
            if j.get("state") == "done":
                return {"ok": True, "state": "done"}
            j.update(state="cancelled", rate=0)
            _save(path, j)
            for mv in j.get("moves") or []:       # a models move: its unfinished copy (the original is untouched)
                for base, _dirs, fnames in os.walk(mv.get("dst") or ""):
                    for fn in fnames:
                        if fn.endswith(".moving"):
                            try:
                                os.remove(os.path.join(base, fn))
                            except OSError:
                                pass
            for f in j.get("files") or []:        # free its file locks (the .part stays for a resume)
                lk = os.path.join(self.models, f["folder"], f["file"]) + ".lock"
                info = _load(lk, None)
                # Only a lock whose holder is confirmed gone above (or is dead anyway).
                if isinstance(info, dict) and info.get("owner") == jid \
                        and (info.get("pid") in procs or not pid_alive(info.get("pid"))):
                    try:
                        os.remove(lk)
                    except OSError:
                        pass
        return {"ok": True, "state": j.get("state")}

    @staticmethod
    def _worker_is(pid, started, jid: str):
        """Is `pid` the download worker of job `jid`? True / False / None (can't tell right now).
        Checked by its recorded start time; for jobs recorded without one, by its command line."""
        same = same_process(pid, started)
        if same is not None:
            return same
        cl = proc_cmdline(pid)
        if cl is None:
            return None
        return "_worker" in cl and jid in cl

    # ------------------------------------------------------------------ the download worker
    def _worker(self, jid: str) -> dict:
        path = self._job_path(jid)
        job = None
        for _ in range(200):                      # wait (≤10 s) for the parent to record our pid
            job = _load(path, None)
            if not isinstance(job, dict):
                return {"error": "no such job"}
            if job.get("pid"):
                break
            time.sleep(0.05)
        if job.get("state") != "queued":
            return {"ok": True}                   # cancelled before it started
        job.update(state="running", worker_pid=os.getpid(), worker_start=proc_start(os.getpid()), beat=time.time())
        _save(path, job)
        if job.get("kind") == "move":
            return self._move_worker(jid, path, job)
        done_before = 0
        try:
            for f in job["files"]:
                dest_dir = os.path.join(self.models, f["folder"])
                os.makedirs(dest_dir, exist_ok=True)
                dest = os.path.join(dest_dir, f["file"])
                job["current"] = f["file"]
                lock = self._file_lock(dest, jid)
                while not lock.acquire(wait=False):
                    # Another job is fetching this very file: wait for it, then re-check.
                    job.update(beat=time.time(), waiting=True, rate=0)
                    _save(path, job)
                    time.sleep(2)
                job["waiting"] = False
                try:
                    if not os.path.isfile(dest):
                        self._download(job, path, f, dest, done_before)
                finally:
                    lock.release()
                done_before += os.path.getsize(dest) if os.path.isfile(dest) else (f.get("size") or 0)
                job.update(done_bytes=done_before, beat=time.time())
                _save(path, job)
            job.update(state="done", current=None, rate=0)
        except AgentError as e:
            job.update(state="failed", error=str(e), rate=0)
        except Exception as e:  # noqa: BLE001
            self.log(f"download {jid} failed:\n" + traceback.format_exc())
            job.update(state="failed", error=f"The download failed ({str(e)[:200]}).", rate=0)
        job["beat"] = time.time()
        _save(path, job)
        return {"ok": job["state"] == "done"}

    def _download(self, job: dict, path: str, f: dict, dest: str, done_before: int) -> None:
        """curl into <dest>.part with resume, retries and a stall timeout; rename when complete."""
        part, size, name = dest + ".part", f.get("size"), f["file"]
        curl = shutil.which("curl")
        if not curl and IS_WIN:
            c = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "curl.exe")
            curl = c if os.path.isfile(c) else None
        if not curl:
            raise AgentError("curl isn't installed on this computer, so it can't download models.")
        problem = None
        for attempt in range(6):
            cur = os.path.getsize(part) if os.path.isfile(part) else 0
            if size and cur > size:               # leftovers of a different file: start over
                os.remove(part)
                cur = 0
            if size and cur == size:
                break                             # already complete
            if self._free() - max(0, (size or 0) - cur) < WORKER_MIN_FREE:
                raise AgentError("The disk is nearly full (less than 10 GB would be left), so the download "
                                 "stopped. Free some space and try again; it will resume.")
            cmd = [curl, "-sS", "-L", "--fail", "-A", UA, "--retry", "3", "--retry-delay", "5",
                   "--connect-timeout", "30", "--speed-limit", "10000", "--speed-time", "120",
                   "-C", "-", "-o", part, f["url"]]
            proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                    stderr=subprocess.PIPE, creationflags=gpumod.NO_WINDOW)
            last_t, last_b = time.time(), cur
            while proc.poll() is None:
                time.sleep(1)
                now = time.time()
                b = os.path.getsize(part) if os.path.isfile(part) else 0
                job.update(rate=max(0, (b - last_b) / max(now - last_t, 1e-3)), done_bytes=done_before + b, beat=now)
                last_t, last_b = now, b
                _save(path, job)
                if self._free() < WORKER_MIN_FREE:
                    proc.kill()
                    proc.wait()
                    raise AgentError("The disk is nearly full (less than 10 GB left), so the download stopped. "
                                     "Free some space and try again; it will resume.")
            err = (proc.stderr.read() or b"").decode("utf-8", "replace").strip()
            proc.stderr.close()
            code = proc.returncode
            got = os.path.getsize(part) if os.path.isfile(part) else 0
            if code == 0:
                if size is None or got == size:
                    break
                # The server's file isn't the size we were told: don't keep a wrong file, and
                # don't download it again and again either.
                if os.path.isfile(part):
                    os.remove(part)
                raise AgentError(f"{name} on the server isn't the size expected ({_gb(got)} instead of "
                                 f"{_gb(size)}), so it was thrown away. Refresh the catalog and try again.")
            http = re.search(r"error:? (\d{3})", err)
            status = int(http.group(1)) if http else None
            if code == 22 and status:
                if status in (401, 403):
                    raise AgentError(f"{name} needs a sign-in to download, so it was skipped.")
                if status == 404:
                    raise AgentError(f"{name} isn't at its download link any more (404).")
                if status == 416:                 # the .part doesn't fit this file: start over
                    if os.path.isfile(part):
                        os.remove(part)
                    problem = "the partial file didn't match"
                    continue
                if status < 500 and status not in (408, 429):
                    raise AgentError(f"The server refused {name} (error {status}).")
            if code == 23:
                raise AgentError(f"Couldn't write {name} to disk (is the disk full?).")
            if code == 33:                        # the server can't resume: start over
                if os.path.isfile(part):
                    os.remove(part)
            problem = _curl_problem(code) if not status else f"server error {status}"
            time.sleep(min(30, 5 * (attempt + 1)))
        else:
            raise AgentError(f"{name}: the download kept failing ({problem}). Try again later; it will resume "
                             "where it stopped.")
        got = os.path.getsize(part) if os.path.isfile(part) else 0
        if size and got != size:
            if os.path.isfile(part):
                os.remove(part)
            raise AgentError(f"{name} came out the wrong size, so it was thrown away. Try again.")
        os.replace(part, dest)

    # ========================================================================== models
    def models_list(self) -> dict:
        used = {}
        try:
            for t in self.catalog(False)["templates"]:
                for m in t["models"]:
                    used.setdefault((m["folder"], m["file"]), []).append(t["title"])
        except AgentError:
            pass                                  # no template library: list the files anyway
        rows, seen = [], set()
        # (the models folder first; then ComfyUI's own while models there haven't been moved: both are used)
        for top in self._model_dirs():
            if not os.path.isdir(top):
                continue
            for folder in sorted(os.listdir(top)):
                base = os.path.join(top, folder)
                if not os.path.isdir(base):
                    continue
                for root, _dirs, fnames in os.walk(base):
                    for fn in fnames:
                        full = os.path.join(root, fn)
                        rel = os.path.relpath(full, base).replace(os.sep, "/")
                        if (folder, rel) in seen:
                            continue
                        seen.add((folder, rel))
                        low = fn.lower()
                        try:
                            size = os.path.getsize(full)
                        except OSError:
                            continue
                        if low.endswith(MODEL_EXTS):
                            rows.append({"folder": folder, "file": rel, "size": size,
                                         "used_by": used.get((folder, rel), [])[:6]})
                        elif low.endswith(".part") and low[:-5].endswith(MODEL_EXTS):
                            rows.append({"folder": folder, "file": rel, "size": size, "used_by": [],
                                         "partial": True, "downloading": self._part_busy(full[:-5])})
        return {"models": rows, "disk_free": self._free(), "models_dir": self.models}

    def delete(self, rel: str) -> dict:
        rel = (rel or "").replace("\\", "/").strip("/")
        parts = rel.split("/")
        if len(parts) < 2 or any(p in ("", ".", "..") for p in parts):
            raise AgentError("Can only delete model files inside this computer's models folder.")
        top = next((d for d in self._model_dirs() if os.path.isfile(os.path.join(d, *parts))), self.models)
        path = os.path.normpath(os.path.join(top, *parts))
        real_models = os.path.normcase(os.path.realpath(top))
        real_parent = os.path.normcase(os.path.realpath(os.path.dirname(path)))
        if not (real_parent == real_models or real_parent.startswith(real_models + os.sep)):
            raise AgentError("Can only delete model files inside this computer's models folder.")
        base = os.path.basename(path).lower()
        is_part = base.endswith(".part") and base[:-5].endswith(MODEL_EXTS)
        if not (base.endswith(MODEL_EXTS) or is_part):
            raise AgentError("Can only delete model files inside this computer's models folder.")
        if not os.path.isfile(path):
            raise AgentError("That file isn't there any more.")
        if is_part and self._part_busy(path[:-5]):
            raise AgentError("That file is still downloading; cancel the download first.")
        try:
            os.remove(path)                       # a symlink is removed itself, not what it points to
        except FileNotFoundError:
            raise AgentError("That file isn't there any more.") from None
        except OSError as e:
            # Windows won't delete a file another program has open; ComfyUI keeps a loaded model
            # open (memory-mapped) for as long as it runs.
            if IS_WIN and getattr(e, "winerror", None) in (5, 32, 33, 1224):
                raise AgentError("That file is in use, so it can't be deleted right now. A ComfyUI window or "
                                 "app on this computer probably has it loaded: close it (or wait for a scan "
                                 "or copy of the file to finish) and try again.") from None
            if isinstance(e, PermissionError):
                raise AgentError("This computer didn't allow deleting that file (no permission).") from None
            raise AgentError(f"Couldn't delete that file ({e.strerror or e}).") from None
        return {"ok": True}

    def disk(self) -> dict:
        try:
            total = shutil.disk_usage(self.models if os.path.isdir(self.models) else self.home).total
        except OSError:
            total = None
        return {"disk_free": self._free(), "disk_total": total, "models_dir": self.models}

    # =========================================================================== store
    # Bootleg Claude's axioms / dogmas (and prefs, theme) live on the host: <home>/store/<name>.txt,
    # the very files host.py serves at /v1/store/<name> (same names, same 64 KB UTF-8 limit).
    def _store_path(self, name: str) -> str:
        if name not in STORE_NAMES:
            raise AgentError(f"Unknown store '{name}'. Names: {', '.join(STORE_NAMES)}.")
        return os.path.join(self.home, "store", name + ".txt")

    def _store_read(self, name: str):
        """The stored bytes, or None when nothing is stored under that name. Any other problem
        reading it is an AgentError: "not set" would let a caller's seed overwrite the real text."""
        path = self._store_path(name)
        for attempt in range(5):
            try:
                with open(path, "rb") as f:
                    return f.read()
            except FileNotFoundError:
                return None
            except PermissionError as e:          # Windows: another writer is replacing it this moment
                if attempt == 4:
                    raise AgentError(f"Couldn't read the stored {name} just now ({e.strerror or e}).") from None
                time.sleep(0.05)
            except OSError as e:
                raise AgentError(f"Couldn't read the stored {name} just now ({e.strerror or e}).") from None
        return None

    def _store_lock(self, name: str) -> FileLock:
        """Held while a stored text is compared and replaced (store-set), so two writers that both
        give --if-version can't both win."""
        folder = os.path.join(self.home, "store")
        os.makedirs(folder, exist_ok=True)
        return FileLock(os.path.join(folder, name + ".lock"), timeout=15, max_age=60)

    def store_get(self, name: str) -> dict:
        """{name, text, version}; text is null when nothing is stored under that name yet.
        version: sha256 hex of the stored bytes, or "none" (for store-set --if-version)."""
        data = self._store_read(name)
        return {"name": name, "text": None if data is None else data.decode("utf-8", "replace"),
                "version": store_version(data)}

    def store_set(self, name: str, b64: str, if_missing: bool = False, if_version: str | None = None) -> dict:
        """Store a text sent as base64 ("-" reads the base64 from stdin). Atomic: a reader sees
        the old text or the new one, never half. With if_missing an existing text is never
        replaced (for seeding a new host): {ok, name, bytes, version, kept: true}. With if_version
        (store-get's "version": sha256 hex of the text the caller started from, or "none" for no
        text) the text is replaced only if it is still that one; otherwise nothing is written and
        the answer is {ok: false, conflict: true, name, version, text} with what is stored now.
        Every answer that saved (or kept) a text carries its version."""
        path = self._store_path(name)
        if if_missing and if_version is not None:
            raise AgentError("Give --if-missing or --if-version, not both.")
        if if_version is not None:
            if_version = str(if_version).strip().lower()
            if if_version != "none" and not re.fullmatch(r"[0-9a-f]{16,64}", if_version):
                raise AgentError("--if-version must be the version store-get gave (sha256 hex) or none.")
        if b64 == "-":
            b64 = sys.stdin.read()
        try:
            data = base64.b64decode(re.sub(r"\s+", "", b64 or ""), validate=True)
        except (binascii.Error, ValueError):
            raise AgentError("The text to store wasn't valid base64.") from None
        if len(data) > STORE_MAX:
            raise AgentError(f"That text is too big to store ({len(data) // 1024} KB; the limit is "
                             f"{STORE_MAX // 1024} KB).")
        try:
            data.decode("utf-8")
        except UnicodeDecodeError:
            raise AgentError("The text must be UTF-8.") from None
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with self._store_lock(name):
            return self._store_write(name, path, data, if_missing, if_version)

    def _store_write(self, name: str, path: str, data: bytes, if_missing: bool, if_version) -> dict:
        """store_set's write, under the store lock."""
        def kept():
            cur = self._store_read(name)
            return {"ok": True, "name": name, "bytes": len(cur or b""), "kept": True, "version": store_version(cur)}

        if if_missing and os.path.exists(path):
            return kept()
        if if_version is not None:
            cur = self._store_read(name)
            now_v = store_version(cur)
            if not (now_v == if_version or (now_v != "none" and if_version != "none" and now_v.startswith(if_version))):
                # (No "error": callers tell this apart by "conflict" and merge with "text".)
                return {"ok": False, "conflict": True, "name": name, "version": now_v,
                        "text": None if cur is None else cur.decode("utf-8", "replace"),
                        "note": f"The stored {name} was changed somewhere else since it was read, so it "
                                "wasn't saved."}
        tmp = f"{path}.{os.getpid()}-{threading.get_ident()}.tmp"     # unique per process and thread
        with open(tmp, "wb") as f:
            f.write(data)
        try:
            if if_missing:
                try:
                    os.link(tmp, path)            # fails when the name exists: never replaces a text
                    return {"ok": True, "name": name, "bytes": len(data), "version": store_version(data)}
                except FileExistsError:
                    return kept()
                except OSError:
                    if os.path.exists(path):      # no hard links on this disk: check, then place it
                        return kept()
            for attempt in range(5):
                try:
                    os.replace(tmp, path)
                    break
                except PermissionError:           # Windows: a reader has it open for a moment
                    if attempt == 4:
                        raise AgentError(f"Couldn't save the {name} text just now (another program has the file "
                                         "open); try again.") from None
                    time.sleep(0.1)
        finally:
            try:
                os.remove(tmp)
            except OSError:
                pass
        return {"ok": True, "name": name, "bytes": len(data), "version": store_version(data)}

    # ======================================================================== dispatch
    def dispatch(self, cmd: str, args: list) -> dict:
        opts, pos = _parse(args, flags=("--refresh", "--all", "--if-missing", "--move"),
                           valued=("--device", "--port", "--kind", "--b64", "--owner-pid", "--lease-pid",
                                   "--lease-name", "--lease-ttl", "--lease-role", "--lease-by", "--lease-label",
                                   "--lease", "--keep-warm", "--if-version"))
        port = opts.get("--port")
        if port is not None:
            # ASCII digits only ("²".isdigit() is True, but int("²") fails).
            if not re.fullmatch(r"[0-9]{1,5}", str(port)):
                raise AgentError("--port must be a number.")
            port = int(port)
        owner_pid = opts.get("--owner-pid")
        if owner_pid is not None:
            if not re.fullmatch(r"[0-9]{1,10}", str(owner_pid)):
                raise AgentError("--owner-pid must be a process id (a number).")
            owner_pid = int(owner_pid)
        if cmd == "info":
            return self.info()
        if cmd == "gpus":
            return self.gpus("--refresh" in opts)
        if cmd == "config":
            return self.config()
        if cmd == "config-set":
            if len(pos) != 2:
                raise AgentError("Usage: config-set KEY JSON")
            return self.config_set(pos[0], pos[1])
        if cmd == "models-folder":
            if len(pos) > 1:
                raise AgentError("Usage: models-folder [FOLDER|null] [--move]")
            return self.models_folder(pos[0] if pos else None, set_it=bool(pos), move="--move" in opts)
        if cmd == "engine-start":
            lease = self._lease_request(opts, owner_pid)
            return self.engine_start(opts.get("--kind") or "comfy", opts.get("--device"), port, owner_pid, lease)
        if cmd == "engine-release":
            warm = opts.get("--keep-warm")
            if warm is not None and not re.fullmatch(r"[0-9]{1,6}", str(warm)):
                raise AgentError(f"--keep-warm must be a number of seconds from 0 to {KEEP_WARM_MAX}.")
            return self.engine_release(opts.get("--lease"), opts.get("--lease-name"), "--all" in opts,
                                       int(warm or 0))
        if cmd == "engine-sweep":
            return self.engine_sweep(port, opts.get("--kind") or "all")
        if cmd == "engine-stop":
            return self.engine_stop(opts.get("--device"), port, "--all" in opts, opts.get("--kind") or "comfy")
        if cmd == "engines":
            return self.engines()
        if cmd == "store-get":
            if len(pos) != 1:
                raise AgentError("Usage: store-get NAME")
            return self.store_get(pos[0])
        if cmd == "store-set":
            if len(pos) != 1 or "--b64" not in opts:
                raise AgentError("Usage: store-set NAME --b64 BASE64")
            return self.store_set(pos[0], opts["--b64"], "--if-missing" in opts, opts.get("--if-version"))
        if cmd == "catalog":
            return self.catalog("--refresh" in opts)
        if cmd == "status":
            return self.status()
        if cmd == "install":
            return self.install(pos)
        if cmd == "add":
            if not pos:
                raise AgentError("Usage: add URL FOLDER|auto [FILE]")
            return self.add(pos[0], pos[1] if len(pos) > 1 else "auto", pos[2] if len(pos) > 2 else None)
        if cmd == "jobs":
            return self.jobs()
        if cmd in ("job", "cancel", "_worker"):
            if len(pos) != 1:
                raise AgentError(f"Usage: {cmd} ID")
            return {"job": self.job, "cancel": self.cancel, "_worker": self._worker}[cmd](pos[0])
        if cmd == "models":
            return self.models_list()
        if cmd == "delete":
            if len(pos) != 1:
                raise AgentError("Usage: delete FOLDER/FILE")
            return self.delete(pos[0])
        if cmd == "disk":
            return self.disk()
        raise AgentError(f"Unknown command '{cmd}'." if cmd else "No command given.")


def _parse(args: list, flags: tuple, valued: tuple) -> tuple:
    """Split args into ({option: value or True}, [positional]). Options may appear anywhere."""
    opts, pos, i = {}, [], 0
    while i < len(args):
        a = str(args[i])
        name, eq, val = a.partition("=")
        if name in flags and not eq:
            opts[name] = True
        elif name in valued:
            if not eq:
                i += 1
                if i >= len(args):
                    raise AgentError(f"{name} needs a value.")
                val = str(args[i])
            opts[name] = val
        elif a.startswith("--") and len(a) > 2:
            raise AgentError(f"Unknown option {a}.")
        else:
            pos.append(a)
        i += 1
    return opts, pos


def run(argv: list, home: str | None = None) -> dict:
    """Run one command; argv excludes the program name (e.g. ["--home", "D:/h", "gpus"]).
    Always returns a dict; never raises."""
    argv = [str(a) for a in argv]
    while argv and argv[0].startswith("--home"):
        if argv[0] == "--home" and len(argv) > 1:
            home, argv = argv[1], argv[2:]
        elif argv[0].startswith("--home="):
            home, argv = argv[0].split("=", 1)[1], argv[1:]
        else:
            return {"error": "--home needs a folder."}
    cmd, args = (argv[0] if argv else ""), argv[1:]
    host = None
    try:
        host = Host(home)
        return host.dispatch(cmd, args)
    except AgentError as e:
        return {"error": str(e)}
    except Exception as e:  # noqa: BLE001 - never a traceback on stdout
        where = host.log_path if host else os.path.join(os.path.abspath(os.path.expanduser(home or DEFAULT_HOME)),
                                                         "agent.log")
        try:
            os.makedirs(os.path.dirname(where), exist_ok=True)
            with open(where, "a", encoding="utf-8") as f:
                f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + f"{' '.join(argv)}\n{traceback.format_exc()}\n")
        except OSError:
            pass
        return {"error": f"Something unexpected went wrong on this computer ({type(e).__name__}: "
                         f"{str(e)[:200]}). Details are in {where}."}


def main() -> None:
    res = run(sys.argv[1:])
    try:
        sys.stdout.write("\n" + json.dumps(res) + "\n")
        sys.stdout.flush()
    except Exception:  # noqa: BLE001 - stdout gone (ssh closed): nothing left to tell
        pass
    sys.exit(0)


if __name__ == "__main__":
    main()
