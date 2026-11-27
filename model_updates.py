"""Model updates: ask the Ollama server whether each installed model has a newer
build, and pull updates with live progress.

Why not compare digests against registry.ollama.ai from here: the registry
serves platform-specific builds (the Mac Studio gets MLX conversions) only to
signed-in Ollama clients, so a manifest fetched anonymously describes a
DIFFERENT build than the one installed and every MLX model looks "outdated".
So `check_one()` asks the server itself: it starts a real `/api/pull` and reads
the first report for each layer. An up-to-date model reports every layer
complete and finishes in about a second. A model with a new build reports a
layer that still needs downloading; we close the stream right there (the server
cancels the pull and the installed manifest is untouched, a few KB of partial
download are kept for resume). Layers under 1 MB (a changed config or license)
are allowed to finish: that's a free metadata refresh, not an update.

Everything talks to the server over plain HTTP the same way the brains do, so
this acts on the host Bootleg Claude runs on (host_link: the Mac through its
tunnel, this computer's private Ollama, or a LAN host's /ollama with this
computer's key; pulls there need the owner's key). This computer's Ollama has to
be started for a check or pull (callers do that: host_link.ensure_llm); before
that, installed_models() reads the list from disk.
"""
from __future__ import annotations

import json
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from typing import Callable, Optional

import requests

import host_link
import model_registry as mr

_SESSION = requests.Session()
_SESSION.trust_env = False          # the host's Ollama is never reached through a system proxy


def _api(path: str) -> str:
    base = mr.native_base_url()
    if not base:
        raise requests.ConnectionError(f"chat isn't running on {host_link.label()} yet")
    return f"{base}{path}"

_MIN_UPDATE_BYTES = 1_000_000
_CHECK_TIMEOUT = (10, 90)
_PULL_TIMEOUT = (10, 900)          # per-chunk read timeout; a pull can stall on verify
_RELEASES = "https://api.github.com/repos/ollama/ollama/releases/latest"

# Statuses reported per model.
CURRENT, UPDATE, UNAVAILABLE, ERROR = "current", "update", "unavailable", "error"


def installed_models(timeout: float = 5.0) -> Optional[list[dict]]:
    if host_link.lazy_pending():
        disk = host_link.local_models()     # this computer, Ollama not started: read the disk
        return None if disk is None else [m for m in disk.values() if m.get("name")]
    data = mr._http_json("/api/tags", None, timeout=timeout)
    if data is None:
        return None
    return [m for m in (data.get("models") or []) if m.get("name")]


def _closing(cancel) -> bool:
    try:
        return cancel is not None and cancel.is_set()
    except Exception:  # noqa: BLE001
        return False


def check_one(name: str) -> dict:
    """Ask the server whether `name` has a newer build. Never raises."""
    seen: set = set()
    try:
        with _SESSION.post(_api("/api/pull"), headers=host_link.ollama_headers() or None,
                           json={"model": name, "stream": True},
                           stream=True, timeout=_CHECK_TIMEOUT) as r:
            if r.status_code in (401, 403):
                return {"status": ERROR, "error": "Only the host's owner can check or download models."}
            if r.status_code >= 400:
                return _error_result(r.text)
            for line in r.iter_lines():
                if not line:
                    continue
                ev = json.loads(line)
                if ev.get("error"):
                    return _error_result(ev["error"])
                digest, total = ev.get("digest"), ev.get("total") or 0
                if digest and digest not in seen:
                    seen.add(digest)
                    if total >= _MIN_UPDATE_BYTES and (ev.get("completed") or 0) < total:
                        # Leaving the `with` closes the stream -> server cancels.
                        return {"status": UPDATE, "download_bytes": total}
                if ev.get("status") == "success":
                    return {"status": CURRENT}
        return {"status": ERROR, "error": "pull stream ended without a result"}
    except (requests.RequestException, ValueError) as e:
        return {"status": ERROR, "error": f"{type(e).__name__}: {e}"}


def _error_result(msg: str) -> dict:
    text = str(msg or "").strip()
    low = text.lower()
    # Models created locally or pulled from another registry have nothing to
    # compare against on ollama.com.
    if "file does not exist" in low or "not found" in low or "manifest unknown" in low:
        return {"status": UNAVAILABLE, "error": text}
    return {"status": ERROR, "error": text or "unknown error"}


def check_all(names: list[str], workers: int = 4) -> dict[str, dict]:
    with ThreadPoolExecutor(max_workers=workers) as pool:
        results = list(pool.map(check_one, names))
    return dict(zip(names, results))


def server_versions(timeout: float = 5.0) -> dict:
    """The server's Ollama version and the latest GitHub release (best effort)."""
    out = {"current": None, "latest": None}
    v = mr._http_json("/api/version", None, timeout=timeout)
    if v:
        out["current"] = v.get("version")
    try:
        req = urllib.request.Request(_RELEASES, headers={"Accept": "application/vnd.github+json",
                                                         "User-Agent": "bootleg-claude"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            tag = json.loads(resp.read().decode("utf-8")).get("tag_name") or ""
        out["latest"] = tag.lstrip("v") or None
    except Exception:  # noqa: BLE001 - offline / rate-limited: just omit it
        pass
    return out


def version_newer(latest: Optional[str], current: Optional[str]) -> bool:
    def parts(v):
        return [int(p) if p.isdigit() else 0 for p in str(v).split("-")[0].split(".")]
    if not latest or not current:
        return False
    return parts(latest) > parts(current)


def pull(name: str, on_progress: Callable[[dict], None], cancel=None) -> tuple[bool, str]:
    """Pull `name` (downloads only what changed), reporting aggregate progress
    about 4x/s: {status, completed, total, rate}. Returns (ok, message)."""
    layers: dict[str, list] = {}       # digest -> [completed, total]
    last_push, last_bytes, last_t, rate = 0.0, 0, time.monotonic(), 0.0
    try:
        resp = _SESSION.post(_api("/api/pull"), headers=host_link.ollama_headers() or None,
                             json={"model": name, "stream": True},
                             stream=True, timeout=_PULL_TIMEOUT)
    except requests.RequestException as e:
        return False, f"{type(e).__name__}: {e}"
    if resp.status_code in (401, 403):
        resp.close()
        return False, "Only the host's owner can download models."

    done = threading.Event()

    def _watch():
        while not done.wait(0.2):
            if _closing(cancel):
                try:
                    resp.close()
                except Exception:  # noqa: BLE001
                    pass
                return

    threading.Thread(target=_watch, daemon=True).start()
    status = "starting"
    try:
        if resp.status_code >= 400:
            return False, resp.text.strip() or f"HTTP {resp.status_code}"
        for line in resp.iter_lines():
            if not line:
                continue
            ev = json.loads(line)
            if ev.get("error"):
                return False, ev["error"]
            status = ev.get("status") or status
            if ev.get("digest") and ev.get("total"):
                layers[ev["digest"]] = [ev.get("completed") or 0, ev["total"]]
            now = time.monotonic()
            if now - last_push >= 0.25 or status == "success":
                completed = sum(c for c, _ in layers.values())
                total = sum(t for _, t in layers.values())
                if now - last_t >= 1.0:
                    rate = max(0.0, (completed - last_bytes) / (now - last_t))
                    last_bytes, last_t = completed, now
                on_progress({"status": status, "completed": completed,
                             "total": total, "rate": rate})
                last_push = now
            if status == "success":
                return True, "updated"
        if _closing(cancel):
            return False, "cancelled"
        return False, f"pull ended at '{status}'"
    except (requests.RequestException, AttributeError, ValueError, OSError) as e:
        if _closing(cancel):
            return False, "cancelled"
        return False, f"{type(e).__name__}: {e}"
    finally:
        done.set()
        try:
            resp.close()
        except Exception:  # noqa: BLE001
            pass
