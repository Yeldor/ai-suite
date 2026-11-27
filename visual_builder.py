"""Visual Builder — the AI Suite's catalog of ready-made apps, for one host.

Every ComfyUI template that runs locally (no partner/API sign-in, no
login-locked models) as a simple catalog. Picking one downloads the model files
it needs ONTO THE HOST (the Mac Studio, or this computer's own ComfyUI) and opens
it as a simple "App Mode" app: the inputs that matter, a Run button, the result.

  this computer (client)                   the host (node/agent.py)
  ---------------------------------------  ----------------------------------------
  VBApi(suite, node) — js_api for the page catalog, status, install/add jobs,
    every host call goes through node.run    models, delete, gpus — JSON out
  StaticServer — serves vb_ui/ (page +     ComfyUI engines, one per graphics card
    template preview images)
  open_app → SuiteApi (engine start,
    window) + vb_app.js
  WaitApi — js_api for a waiting room           GPU sharing (docs/gpu-sharing.md 7.4): a host
    (vb_ui/wait.html): the place in line,      that keeps a line for its cards; it isn't this
    Leave the line, Let the next person go     computer's turn yet, so the app's window waits
    first, Use the other card instead          and turns into the app by itself

Hugging Face search ("Models" tab) runs here — it's just web search; the chosen
file is downloaded by the host into its own models folder.
"""
from __future__ import annotations

import functools
import json
import os
import sys
import threading
import traceback
import urllib.parse
import urllib.request
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

APP_DIR = os.path.dirname(os.path.abspath(__file__))
if os.path.join(APP_DIR, "node") not in sys.path:
    sys.path.insert(0, os.path.join(APP_DIR, "node"))
import vb_common  # noqa: E402  (node/vb_common.py, shared with the host agent)
from compute_nodes import _log, _shq, device_label, short_gpu_name, summarize_cards  # noqa: E402,F401
from compute_nodes import share_summary  # noqa: E402

UI_DIR = os.path.join(APP_DIR, "vb_ui")
HF_API = "https://huggingface.co/api/models"
FOLDERS = vb_common.FOLDERS
CREATIVE_PIPES = {"text-to-image", "image-to-image", "text-to-video", "image-to-video",
                  "image-to-3d", "text-to-3d", "text-to-audio", "text-to-speech", "audio-to-audio",
                  "unconditional-image-generation"}
# Files from a Hugging Face repo worth offering (ComfyUI loads these).
HF_FILE_EXTS = (".safetensors", ".sft", ".gguf", ".ckpt", ".pth", ".pt")


def _safe(fallback):
    """js_api methods must always answer: an exception becomes a plain message
    (details to the log), never a traceback in the page or a stuck spinner."""
    def deco(fn):
        @functools.wraps(fn)
        def wrapper(self, *args, **kwargs):
            try:
                return fn(self, *args, **kwargs)
            except Exception:  # noqa: BLE001
                _log(f"VBApi.{fn.__name__} failed:\n{traceback.format_exc()}")
                return fallback(self) if callable(fallback) else fallback
        return wrapper
    return deco


def _oops(self):
    return {"error": "Something went wrong on this computer — try again."}


class _Quiet(SimpleHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def end_headers(self):
        self.send_header("Cache-Control", "no-cache")
        super().end_headers()


class StaticServer:
    """Serves vb_ui/ (the catalog page and its preview images) on localhost."""

    def __init__(self):
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), partial(_Quiet, directory=UI_DIR))
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def url(self, page: str = "index.html") -> str:
        return f"http://127.0.0.1:{self.port}/{page}"


class VBApi:
    """js_api for one Visual Builder window, bound to one host (node). Slow calls
    run on pywebview's worker threads, never the UI thread."""

    def __init__(self, suite, node):
        self._suite = suite          # SuiteApi: theme, engine windows
        self._node = node            # compute_nodes.Node: every host call goes through it

    def _vb(self, *args, timeout: float = 60.0) -> dict:
        return self._node.run(*args, timeout=timeout)

    # --- look ------------------------------------------------------------------ #
    @_safe("")
    def theme_js(self) -> str:
        return self._suite._theme_script()

    @_safe({})
    def theme(self) -> dict:
        return self._suite.theme()

    # --- which host / which graphics card ----------------------------------------- #
    @_safe(_oops)
    def node_info(self, refresh: bool = False) -> dict:
        """The host this window works with and its graphics cards.

        device        the card new apps will run on (the user's pick, else the host's default)
        gpus          cards the host lets images run on and that work (for the picker)
        all_gpus      every card the host found, each with `assigned` — so the host's set-up is visible
        role          "owner" (this computer, the Mac over ssh) or "user" (paired with a LAN host)
        can_download  may this computer download models onto the host (a LAN host's owner can
                      turn that off for other computers)
        can_delete    may it delete model files there (owner only)
        summary       one line: "RTX 4050 → images · RTX 5070 Ti → not shared"
        share         (a LAN host that keeps a line for its cards) its line as this computer sees it:
                      compute_nodes.share_summary - the picker shows each card's state
        """
        n = self._node
        view = n.devices(refresh=bool(refresh))
        eff = n.effective_device()
        device = next((d for d in view.get("all_gpus") or [] if d.get("id") == eff), None)
        role = n.role
        out = {"id": n.id, "label": n.label, "kind": n.kind, "device": device,
               "device_pref": n.device, "default_device": view.get("default"),
               "gpus": view.get("gpus") or [], "all_gpus": view.get("all_gpus") or [],
               "can_pick": len(view.get("gpus") or []) > 1, "error": view.get("error"),
               "role": role, "can_download": bool(n.can_download), "can_delete": role == "owner",
               "summary": summarize_cards(view)}
        sharing = getattr(self._suite, "_sharing", None)
        sc = sharing(n) if sharing is not None else None
        if sc is not None:
            out["share"] = share_summary(sc.state())
        return out

    @_safe(_oops)
    def share_state(self) -> dict:
        """One look at the host's line for its cards, for the picker's words when nothing is at stake here
        (then no long-poll pushes them; the page asks when the window gets the focus or the mouse comes
        to the card line, at most every 15 s). {"share": summary}, {"share": None} for hosts without one."""
        sharing = getattr(self._suite, "_sharing", None)
        sc = sharing(self._node) if sharing is not None else None
        if sc is None:
            return {"share": None}
        r = sc.state()
        if r.get("error"):
            return {"error": str(r["error"])}
        return {"share": share_summary(r)}

    def _no_downloads(self):
        """A plain refusal when this computer may not download onto the host, else None."""
        if self._node.can_download:
            return None
        return {"error": f"The owner of {self._node.label} has turned off downloads from other computers. "
                         "Only the host's owner can add models there."}

    @_safe(lambda self: {"ok": False, "error": "Couldn't change the graphics card.",
                         "message": "Couldn't change the graphics card."})
    def set_device(self, device_id) -> dict:
        """Pick the card new apps run on ("" / null = let the host choose)."""
        return self._suite.set_node_device(self._node.id, device_id)

    # --- catalog ------------------------------------------------------------------ #
    @_safe(_oops)
    def catalog(self) -> dict:
        # A first build asks Hugging Face about every model: it can take minutes.
        cat = self._vb("catalog", timeout=600)
        if "templates" not in cat:
            return cat if cat.get("error") else {"error": f"{self._node.label} sent no catalog."}
        st = self._vb("status", timeout=120)
        status = st.get("templates", {}) if not st.get("error") else {}
        for t in cat["templates"]:
            s = status.get(t["name"], {})
            t["missing_bytes"] = s.get("missing_bytes", t.get("size") or 0)
            t["ready"] = s.get("missing", 1) == 0 if s else False
            thumb = t["name"] + ".webp"
            t["thumb"] = (f"thumbs/{urllib.parse.quote(thumb)}"
                          if os.path.isfile(os.path.join(UI_DIR, "thumbs", thumb)) else None)
            t.pop("description_full", None)
        cat["disk_free"] = st.get("disk_free")
        cat["jobs"] = st.get("jobs", [])
        cat["node"] = {"id": self._node.id, "label": self._node.label, "kind": self._node.kind,
                       "role": self._node.role}
        return cat

    @_safe(_oops)
    def status(self) -> dict:
        return self._vb("status", timeout=120)

    # --- downloads (they run on the host) -------------------------------------------- #
    @_safe(_oops)
    def install(self, name: str) -> dict:
        return self._no_downloads() or self._vb("install", name, timeout=120)

    @_safe(_oops)
    def jobs(self) -> dict:
        return self._vb("jobs")

    @_safe(_oops)
    def job(self, jid: str) -> dict:
        return self._vb("job", jid)

    @_safe(_oops)
    def cancel(self, jid: str) -> dict:
        return self._vb("cancel", jid)

    # --- installed models ------------------------------------------------------------ #
    @_safe(_oops)
    def models(self) -> dict:
        return self._vb("models", timeout=120)

    @_safe(_oops)
    def delete(self, rel: str) -> dict:
        return self._vb("delete", rel)

    @_safe(list(FOLDERS))
    def folders(self) -> list:
        return list(FOLDERS)

    @_safe(_oops)
    def add_url(self, url: str, folder: str = "auto", file: str = "") -> dict:
        """Download any model link onto the host. folder "auto" = let the host decide."""
        url = (url or "").strip()
        if not url:
            return {"error": "Paste a link to a model file first."}
        if not url.lower().startswith(("http://", "https://")):
            return {"error": "That doesn't look like a web link (it should start with https://)."}
        folder = (folder or "").strip() or "auto"
        if folder != "auto" and folder not in FOLDERS:
            return {"error": f"Unknown folder {folder!r}."}
        refused = self._no_downloads()
        if refused:
            return refused
        args = ["add", url, folder] + ([file.strip()] if file and file.strip() else [])
        # The host checks the link (HEAD) before starting the job.
        return self._vb(*args, timeout=90)

    # --- Hugging Face search (runs here; downloads happen on the host) -------------- #
    @_safe(lambda self: {"results": [], "error": "Hugging Face search failed — try again."})
    def hf_search(self, query: str) -> dict:
        params = {"search": (query or "").strip(), "sort": "downloads", "direction": "-1",
                  "limit": "60", "full": "true"}
        if not params["search"]:
            params.update({"sort": "trendingScore", "filter": "text-to-image"})
        try:
            rows = _get_json(f"{HF_API}?{urllib.parse.urlencode(params)}")
        except Exception as e:  # noqa: BLE001
            _log(f"hf_search: {e}")
            return {"results": [], "error": "Couldn't reach Hugging Face — check the internet connection."}
        out = []
        for m in rows if isinstance(rows, list) else []:
            tags = m.get("tags") or []
            if m.get("gated") or m.get("private"):
                continue          # needs a login: skipped by design
            if m.get("pipeline_tag") not in CREATIVE_PIPES and "lora" not in tags:
                continue          # chat models belong in Bootleg Claude's Discover tab
            out.append({"id": m.get("id"), "likes": m.get("likes", 0), "downloads": m.get("downloads", 0),
                        "kind": "LoRA" if "lora" in tags else (m.get("pipeline_tag") or ""),
                        "pipeline_tag": m.get("pipeline_tag"), "created": m.get("createdAt")})
        return {"results": out[:40], "error": None}

    @_safe(lambda self: {"files": [], "folders": list(FOLDERS), "error": "Couldn't list that repo's files."})
    def hf_files(self, repo: str, kind: str = "") -> dict:
        """Model files in a repo: {path, size, folder (best guess), name (the file
        name it will be saved under on the host), url}."""
        repo = (repo or "").strip().strip("/")
        try:
            tree = _get_json(f"{HF_API}/{urllib.parse.quote(repo, safe='/')}/tree/main?recursive=true")
        except Exception as e:  # noqa: BLE001
            _log(f"hf_files {repo}: {e}")
            return {"files": [], "folders": list(FOLDERS),
                    "error": "Couldn't list its files (Hugging Face didn't answer, or the repo needs a login)."}
        is_lora = (kind or "").lower() == "lora"
        pipe = None if is_lora else (kind or None)
        files = []
        for f in tree if isinstance(tree, list) else []:
            path = f.get("path") or ""
            if f.get("type") != "file" or not path.lower().endswith(HF_FILE_EXTS):
                continue
            size = (f.get("lfs") or {}).get("size") or f.get("size")
            files.append({
                "path": path, "size": size,
                "folder": vb_common.guess_folder(path, size, repo_is_lora=is_lora, pipeline_tag=pipe),
                "name": vb_common.target_name(repo, path),
                "url": f"https://huggingface.co/{repo}/resolve/main/{urllib.parse.quote(path)}"})
        files.sort(key=lambda x: x["size"] or 0)
        return {"files": files, "folders": list(FOLDERS), "error": None}

    # --- open a template as a simple app ----------------------------------------------- #
    @_safe(lambda self: {"ok": False, "message": "Couldn't open it — something went wrong on this computer."})
    def open_app(self, name: str, title: str, outputs: list, app: dict | None = None) -> dict:
        """Open the app in its own window. On a LAN host that keeps a line for its cards the line is
        joined first: {"ok": true, "waiting": true, "message"} when the window waits for the card
        (it opens the app by itself), {"ok": true, "looking": true, "message"} when it opened while
        waiting (pictures run now are saved for the turn)."""
        r = self._suite._open_template_app(self._node, name, title or name, outputs or [], app)
        if not isinstance(r, dict):
            return {"ok": False, "message": "Couldn't open it."}
        if r.get("ok") is False and not r.get("message"):
            r["message"] = "Couldn't open it."
        return r


def _refused(self):
    return {"ok": False, "error": "Something went wrong on this computer."}


class WaitApi:
    """js_api for a waiting room (vb_ui/wait.html, docs/gpu-sharing.md 7.4). The page shows what the
    Suite's long-poll of the host learns (snapshot() once, then pushes to window.waitUpdate); its
    buttons act on this computer's place in that card's line. Once the window has turned into the app
    every call but the look is refused: the window then shows the host's own page, which must not be
    able to act for this computer."""

    def __init__(self, suite, wait):
        self._suite = suite          # SuiteApi (theme)
        self._wait = wait            # suite._Waiting

    @_safe("")
    def theme_js(self) -> str:
        return self._suite._theme_script() if self._wait.stage not in ("opened", "gone") else ""

    @_safe({})
    def theme(self) -> dict:
        return self._suite.theme()

    @_safe(_refused)
    def snapshot(self) -> dict:
        """What the page shows now (the same dict waitUpdate gets)."""
        return self._wait.model()

    @_safe(_refused)
    def leave(self) -> dict:
        """Leave the line; the window closes."""
        return self._wait.leave()

    @_safe(_refused)
    def let_next_go(self) -> dict:
        """Let the person behind go first (at most 3 times an hour, the host says)."""
        return self._wait.let_next_go()

    @_safe(_refused)
    def rejoin(self) -> dict:
        """Get back in line (after the host dropped this computer's place)."""
        return self._wait.rejoin()

    @_safe(_refused)
    def take_turn(self) -> dict:
        """Take my turn: this computer missed its turn and its place was kept; the host offers it the card again."""
        return self._wait.take_turn()

    @_safe(_refused)
    def use_other(self, card_id=None) -> dict:
        """Use the other card instead (it's free now): this line is left and the app opens there."""
        return self._wait.use_other(card_id)

    @_safe(_refused)
    def try_again(self) -> dict:
        """Start the app again after the engine didn't start on this computer's turn."""
        return self._wait.try_again()


def _get_json(url: str, timeout: float = 20.0):
    req = urllib.request.Request(url, headers={"User-Agent": "visual-builder"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))
