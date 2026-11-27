#!/usr/bin/env python3
"""Visual Builder helper — runs ON THE MAC STUDIO (copied to ~/visual-builder/vb.py).

The AI Suite on the PC calls this over ssh; every command prints one JSON
object on stdout. It knows ComfyUI's template library and the model files each
template needs, and downloads those files straight onto the Mac.

  catalog [--refresh]     build/return the catalog: every template that runs
                          locally (no partner/API nodes) and whose models don't
                          need a Hugging Face login. --refresh re-asks HF for
                          file sizes and gating (cached otherwise).
  status                  which model files are installed, per template
  install NAME [NAME..]   start a background job downloading what's missing
  add URL FOLDER [FILE]   start a job downloading any Hugging Face file URL
  jobs | job ID | cancel ID
  models                  installed model files (folder, size, used by)
  delete FOLDER/FILE      remove one model file
  disk                    free space on the Mac

Downloads go to "<file>.part" and are renamed only when complete, so a model
half-downloaded is never mistaken for an installed one; cancelling keeps the
.part so the next try resumes. Only the Python standard library + curl.
"""
from __future__ import annotations

import glob
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor

HOME = os.path.expanduser("~")
COMFY = os.path.join(HOME, "ComfyUI")
MODELS = os.path.join(COMFY, "models")
VB = os.path.join(HOME, "visual-builder")
JOBS = os.path.join(VB, "jobs")
HF_CACHE = os.path.join(VB, "hf_cache.json")
CATALOG = os.path.join(VB, "catalog.json")
APPSPECS = os.path.join(VB, "appspecs.json")
SITE = glob.glob(os.path.join(COMFY, ".venv/lib/python3*/site-packages"))[0]
TEMPLATES = os.path.join(SITE, "comfyui_workflow_templates_json", "templates")
MODEL_EXTS = (".safetensors", ".ckpt", ".pt", ".pth", ".bin", ".gguf", ".onnx", ".sft")
_HF_RE = re.compile(r"https://huggingface\.co/([^/]+/[^/]+)/(?:resolve|blob)/([^/]+)/([^?#]+)")
# Comfy-Org re-hosts many models whose original repos need a login (license
# click-through). Their file lists are searched for a no-login copy of the same
# file; repos that don't exist are simply ignored.
MIRROR_REPOS = ["Comfy-Org/flux1-dev", "Comfy-Org/flux1-schnell", "Comfy-Org/flux1-kontext-dev_ComfyUI",
                "Comfy-Org/FLUX.1-Krea-dev_ComfyUI", "Comfy-Org/OmniGen2_ComfyUI",
                "Comfy-Org/Chroma1-HD_repackaged", "Comfy-Org/flux2-dev", "Comfy-Org/flux2-klein",
                "Comfy-Org/sigclip_vision_384", "Comfy-Org/Lumina_Image_2.0_Repackaged"]
# Friendly section names for ComfyUI's template categories.
SECTIONS = {"Image": "Make images", "Image Tools": "Fix & edit images", "Video": "Make videos",
            "Video Tools": "Video tools", "Audio": "Music & audio", "3D Model": "3D models",
            "LLM": "Text AI", "Node Basics": "Basics", "Character & Fashion": "Characters & fashion",
            "Product & Ads": "Product & ads", "Brand & Design": "Brand & design", "Vector": "Vector art"}


def out(obj) -> None:
    print(json.dumps(obj))


def _load(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def _save(path, obj) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f)
    os.replace(tmp, path)


# --------------------------------------------------------------------- catalog
def _walk_nodes(wf):
    for n in wf.get("nodes", []):
        yield n
    for sg in (wf.get("definitions") or {}).get("subgraphs", []):
        for n in sg.get("nodes", []):
            yield n


def _hf_info(repos: set, refresh: bool) -> dict:
    """{repo: {"gated": bool, "files": {path: size}}} from the HF API, cached."""
    cache = _load(HF_CACHE, {})
    # Re-ask for repos we never got a clean answer for (and everything on --refresh).
    todo = [r for r in repos if refresh or r not in cache or cache[r].get("error")]

    def get_json(url, timeout):
        # Anonymous HF API calls are rate limited: back off on 429 and retry.
        for attempt in range(6):
            try:
                req = urllib.request.Request(url, headers={"User-Agent": "visual-builder"})
                with urllib.request.urlopen(req, timeout=timeout) as r:
                    return json.load(r)
            except urllib.error.HTTPError as e:
                if e.code != 429 or attempt == 5:
                    raise
                time.sleep(float(e.headers.get("Retry-After") or 0) or 2 * (attempt + 1))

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
            if e.code in (401, 404):     # doesn't exist (or private): a settled answer
                return repo, {"gated": None, "files": {}, "absent": True}
            return repo, {"gated": None, "files": {}, "error": str(e)[:120]}
        except Exception as e:  # noqa: BLE001 - unknown repo state: treat as unavailable
            return repo, {"gated": None, "files": {}, "error": str(e)[:120]}

    with ThreadPoolExecutor(2) as ex:
        for repo, info in ex.map(fetch, todo):
            # Never replace a good answer with a failed one.
            if not (info.get("error") and repo in cache and not cache[repo].get("error")):
                cache[repo] = info
    _save(HF_CACHE, cache)
    return cache


def build_catalog(refresh: bool = False) -> dict:
    cats = _load(os.path.join(TEMPLATES, "index.json"), [])
    entries, model_refs = [], {}
    for c in cats:
        for t in c.get("templates", []):
            if t.get("openSource") is False:          # partner/API: sign-in + credits
                continue
            path = os.path.join(TEMPLATES, t["name"] + ".json")
            wf = _load(path, None)
            if wf is None:
                continue
            files = {}
            for n in _walk_nodes(wf):
                for m in (n.get("properties") or {}).get("models") or []:
                    if m.get("name") and m.get("directory"):
                        files[(m["directory"], m["name"])] = m.get("url") or ""
            entries.append((c, t, files))
            for key, url in files.items():
                model_refs.setdefault(key, url)
    repos = {m.group(1) for url in model_refs.values() if (m := _HF_RE.match(url))}
    hf = _hf_info(repos | set(MIRROR_REPOS), refresh)
    # file name -> (url, size) in repos that need no login, for swapping in a
    # free copy of a file whose original repo is login-locked.
    open_copies = {}
    for repo in sorted(hf, key=lambda r: (not r.startswith("Comfy-Org/"), r)):
        info = hf[repo]
        if info.get("gated") is False:
            for path, size in (info.get("files") or {}).items():
                open_copies.setdefault(os.path.basename(path),
                                       (f"https://huggingface.co/{repo}/resolve/main/{path}", size))

    def model_info(key, url):
        m = _HF_RE.match(url)
        info = {"folder": key[0], "file": key[1], "url": url.split("?")[0], "size": None, "gated": None}
        if m:
            repo = hf.get(m.group(1), {})
            info["gated"] = repo.get("gated")
            info["size"] = (repo.get("files") or {}).get(m.group(3))
            info["url"] = info["url"].replace("/blob/", "/resolve/")
        if info["gated"] is not False and key[1] in open_copies:
            info["url"], info["size"] = open_copies[key[1]]
            info["gated"], info["mirror"] = False, True
        if info["gated"] is not False and _installed(*key):
            info["gated"] = False          # already on the Mac: nothing to download
        return info

    appspecs = _load(APPSPECS, {})
    templates = []
    for c, t, files in entries:
        models = [model_info(k, u) for k, u in sorted(files.items())]
        blocked = [m["file"] for m in models if m["gated"] is not False]
        templates.append({
            "name": t["name"], "title": t.get("title", t["name"]),
            "description": t.get("description", ""),
            "section": SECTIONS.get(c.get("title"), c.get("title")),
            "media": t.get("mediaType"), "tags": t.get("tags", []),
            "model_names": t.get("models", []), "date": t.get("date"),
            "usage": t.get("usage", 0),
            "inputs": [i.get("mediaType") for i in (t.get("io") or {}).get("inputs", [])],
            "outputs": [o.get("mediaType") for o in (t.get("io") or {}).get("outputs", [])],
            "output_nodes": [o.get("nodeId") for o in (t.get("io") or {}).get("outputs", [])],
            "models": models,
            "size": sum(m["size"] or 0 for m in models),
            # Needs a login (or HF didn't answer): not offered.
            "blocked": blocked,
            "app": appspecs.get(t["name"]),
        })
    cat = {"built": time.time(), "templates": [t for t in templates if not t["blocked"]],
           "hidden_login": sorted(t["name"] for t in templates if t["blocked"])}
    _save(CATALOG, cat)
    return cat


def catalog(refresh: bool) -> dict:
    cat = None if refresh else _load(CATALOG, None)
    newest = max(os.path.getmtime(os.path.join(TEMPLATES, "index.json")),
                 os.path.getmtime(APPSPECS) if os.path.exists(APPSPECS) else 0)
    if cat is None or newest > cat.get("built", 0):
        cat = build_catalog(refresh)
    return cat


# ---------------------------------------------------------------------- status
def _installed(folder: str, file: str) -> bool:
    return os.path.isfile(os.path.join(MODELS, folder, file))


def status() -> dict:
    cat = catalog(False)
    res = {}
    for t in cat["templates"]:
        missing = [m for m in t["models"] if not _installed(m["folder"], m["file"])]
        res[t["name"]] = {"missing": len(missing), "missing_bytes": sum(m["size"] or 0 for m in missing)}
    return {"templates": res, "jobs": list_jobs()["jobs"], "disk_free": shutil.disk_usage(HOME).free}


# ------------------------------------------------------------------------ jobs
def _new_job(label: str, files: list) -> str:
    os.makedirs(JOBS, exist_ok=True)
    jid = time.strftime("%Y%m%d-%H%M%S") + "-" + str(os.getpid())
    job = {"id": jid, "label": label, "state": "queued", "files": files, "started": time.time(),
           "done_bytes": 0, "total_bytes": sum(f.get("size") or 0 for f in files), "rate": 0, "error": None}
    _save(os.path.join(JOBS, jid + ".json"), job)
    # Detached worker: survives this ssh session ending.
    subprocess.Popen([sys.executable, os.path.abspath(__file__), "_worker", jid],
                     stdout=subprocess.DEVNULL, stderr=open(os.path.join(JOBS, jid + ".log"), "w"),
                     stdin=subprocess.DEVNULL, start_new_session=True)
    return jid


def install(names: list) -> dict:
    cat = {t["name"]: t for t in catalog(False)["templates"]}
    files, seen = [], set()
    for n in names:
        t = cat.get(n)
        if not t:
            return {"error": f"unknown or unavailable template {n!r}"}
        for m in t["models"]:
            key = (m["folder"], m["file"])
            if key not in seen and not _installed(*key):
                seen.add(key)
                files.append({"folder": m["folder"], "file": m["file"], "url": m["url"], "size": m["size"]})
    if not files:
        return {"job": None, "message": "everything is already installed"}
    need = sum(f["size"] or 0 for f in files)
    if need > shutil.disk_usage(HOME).free - 20e9:
        return {"error": f"not enough disk space on the Mac (needs {need/1e9:.0f} GB)"}
    return {"job": _new_job(", ".join(names), files)}


def add(url: str, folder: str, file: str | None) -> dict:
    m = _HF_RE.match(url.strip())
    if not m:
        return {"error": "paste a Hugging Face file link (…/resolve/main/… or …/blob/main/…)"}
    if not re.fullmatch(r"[A-Za-z0-9_\-]+", folder):
        return {"error": "bad folder name"}
    url = url.strip().replace("/blob/", "/resolve/")
    file = file or os.path.basename(m.group(3))
    if "/" in file or file.startswith("."):
        return {"error": "bad file name"}
    size = None
    try:
        req = urllib.request.Request(url, method="HEAD", headers={"User-Agent": "visual-builder"})
        with urllib.request.urlopen(req, timeout=20) as r:
            size = int(r.headers.get("x-linked-size") or r.headers.get("content-length") or 0) or None
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            return {"error": "that file needs a Hugging Face login — skipped"}
        return {"error": f"Hugging Face said {e.code}"}
    except Exception as e:  # noqa: BLE001
        return {"error": f"couldn't reach Hugging Face: {e}"}
    if _installed(folder, file):
        return {"job": None, "message": "already installed"}
    return {"job": _new_job(file, [{"folder": folder, "file": file, "url": url, "size": size}])}


def _job_path(jid):
    if not re.fullmatch(r"[0-9\-]+", jid or ""):
        raise SystemExit(out({"error": "bad job id"}))
    return os.path.join(JOBS, jid + ".json")


def list_jobs() -> dict:
    jobs = []
    for p in sorted(glob.glob(os.path.join(JOBS, "*.json")))[-30:]:
        j = _load(p, None)
        if j:
            # A worker that died without finishing (Mac rebooted, killed) shows as stopped.
            if j["state"] in ("queued", "running") and not _alive(j.get("pid")):
                j["state"] = "stopped"
            jobs.append({k: j[k] for k in ("id", "label", "state", "done_bytes", "total_bytes",
                                            "rate", "error", "started")} | {"current": j.get("current")})
    return {"jobs": jobs}


def _alive(pid) -> bool:
    try:
        return bool(pid) and (os.kill(int(pid), 0) is None)
    except OSError:
        return False


def cancel(jid: str) -> dict:
    j = _load(_job_path(jid), None)
    if not j:
        return {"error": "no such job"}
    if _alive(j.get("pid")):
        os.killpg(os.getpgid(int(j["pid"])), signal.SIGTERM)
    j["state"] = "cancelled"
    _save(_job_path(jid), j)
    return {"ok": True}


def _worker(jid: str) -> None:
    path = _job_path(jid)
    job = _load(path, None)
    job["state"], job["pid"] = "running", os.getpid()
    _save(path, job)
    done_before = 0
    try:
        for f in job["files"]:
            dest_dir = os.path.join(MODELS, f["folder"])
            os.makedirs(dest_dir, exist_ok=True)
            dest = os.path.join(dest_dir, f["file"])
            if os.path.isfile(dest):
                done_before += f.get("size") or os.path.getsize(dest)
                continue
            part = dest + ".part"
            job["current"] = f["file"]
            proc = subprocess.Popen(["curl", "-sS", "-L", "--fail", "--retry", "8", "--retry-delay", "5",
                                     "-C", "-", "-o", part, f["url"]], stderr=subprocess.PIPE)
            last_t, last_b = time.time(), os.path.getsize(part) if os.path.exists(part) else 0
            while proc.poll() is None:
                time.sleep(1)
                now = time.time()
                cur = os.path.getsize(part) if os.path.exists(part) else 0
                job["rate"] = max(0, (cur - last_b) / max(now - last_t, 1e-3))
                last_t, last_b = now, cur
                job["done_bytes"] = done_before + cur
                _save(path, job)
            if proc.returncode != 0:
                err = (proc.stderr.read() or b"").decode(errors="replace").strip()
                raise RuntimeError(f"{f['file']}: {err or 'download failed'}")
            os.replace(part, dest)
            done_before += os.path.getsize(dest)
            job["done_bytes"] = done_before
        job["state"], job["current"] = "done", None
    except Exception as e:  # noqa: BLE001
        job["state"], job["error"] = "failed", str(e)[:300]
    _save(path, job)


# ---------------------------------------------------------------------- models
def models() -> dict:
    cat = catalog(False)
    used = {}
    for t in cat["templates"]:
        for m in t["models"]:
            used.setdefault((m["folder"], m["file"]), []).append(t["title"])
    rows = []
    for folder in sorted(os.listdir(MODELS)):
        base = os.path.join(MODELS, folder)
        if not os.path.isdir(base):
            continue
        for root, _dirs, fnames in os.walk(base):
            for fn in fnames:
                if not fn.endswith(MODEL_EXTS):
                    continue
                rel = os.path.relpath(os.path.join(root, fn), base)
                rows.append({"folder": folder, "file": rel, "size": os.path.getsize(os.path.join(root, fn)),
                             "used_by": used.get((folder, rel), [])[:6]})
    return {"models": rows, "disk_free": shutil.disk_usage(HOME).free}


def delete(rel: str) -> dict:
    target = os.path.realpath(os.path.join(MODELS, rel))
    if not target.startswith(os.path.realpath(MODELS) + os.sep) or not target.endswith(MODEL_EXTS):
        return {"error": "can only delete model files inside ~/ComfyUI/models"}
    if not os.path.isfile(target):
        return {"error": "no such file"}
    os.remove(target)
    return {"ok": True}


def main(argv):
    cmd, args = (argv[1] if len(argv) > 1 else ""), argv[2:]
    if cmd == "_worker":
        return _worker(args[0])
    if cmd == "catalog":
        return out(catalog("--refresh" in args))
    if cmd == "status":
        return out(status())
    if cmd == "install":
        return out(install(args))
    if cmd == "add":
        return out(add(args[0], args[1], args[2] if len(args) > 2 else None))
    if cmd == "jobs":
        return out(list_jobs())
    if cmd == "job":
        return out(_load(_job_path(args[0]), {"error": "no such job"}))
    if cmd == "cancel":
        return out(cancel(args[0]))
    if cmd == "models":
        return out(models())
    if cmd == "delete":
        return out(delete(args[0]))
    if cmd == "disk":
        return out({"disk_free": shutil.disk_usage(HOME).free})
    out({"error": f"unknown command {cmd!r}"})


if __name__ == "__main__":
    main(sys.argv)
