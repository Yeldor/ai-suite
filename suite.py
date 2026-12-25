"""AI Suite — local AI use in your LAN: one front door for the AI apps, on this computer or on a host you pick.

  "Using: <target> ▾"   the switcher at the top: This computer, the Mac Studio (ssh), or
                        a host on the network (paired with a 6-digit code — "Add a host on
                        my network…"). The choice is nodes.json "selected", shared with
                        Bootleg Claude. Under it, one line of the target's set-up ("RTX 4050
                        → images · RTX 5070 Ti → not shared"). "Host settings" opens the
                        target's own admin page (This computer and ssh hosts — the ones you
                        own), starting its host server (node/host.py) on demand.
  Bootleg Claude        chat. Launched as its own process (gui.py), exactly as
                        "Bootleg Claude.bat" does; it keeps its own single-instance guard.
  ComfyUI · <target>    the full ComfyUI on the target's engine, in a window here.
  Visual Builder        the catalog of ready-made apps for the target (one window per host).

Hosts are reached through compute_nodes (docs/compute-nodes.md): every host runs
node/agent.py; this file only asks it to start/stop ComfyUI "engines" (one per
graphics card) and shows them in windows. Opening a window takes a lease on its
engine (docs/gpu-sharing.md §5); when the last window using it closes the Suite
lets go of that lease, and the host stops the engine unless someone else (another
computer through this computer's host server, Bootleg Claude) still uses it — while
this computer is shared it stays ready a few minutes first. The Stop buttons stop
it for everyone, after asking when someone else uses it. Every engine is stopped
when the Suite exits, and engines orphaned by a crash are stopped at start-up —
nothing AI keeps running on this computer after the Suite closes. On ssh hosts the
Suite's leases are named (pc-suite@<this computer>) and run out on their own;
they are let go of at start-up (a crash's leftovers) and on exit. This computer's
host server (for Host settings, or while "Share this computer on my network" is
ticked) runs only while the Suite does: it is started with --parent-pid and
stopped on exit.

GPU sharing (docs/gpu-sharing.md 7.2-7.4): on a LAN host that keeps a line for its cards, the
ComfyUI and Visual Builder cards show one line per card (Reserve this card / Leave the line / I'm
done), and opening an app joins the line first: when it isn't this computer's turn the window opens
on a waiting room (vb_ui/wait.html) that turns into the app by itself, with a chime and a flashing
taskbar button (never the focus). One long-poll per host, only while this computer has a place in
line or a turn there. While this computer is shared, the hub shows the owner's strip ("Sharing ·
RTX 5070 Ti: Sam's turn (12 min) · 1 waiting · Use it now · Gaming · Sharing settings"), fed by one
long-poll of this computer's own host server (owner key, loopback). Hosts without sharing: as before.

Threading: every js_api call runs on a pywebview worker thread, so slow host
calls never block the UI; Python -> page pushes go through _js().
"""
from __future__ import annotations

import functools
import json
import os
import re
import subprocess
import sys
import threading
import time
import traceback
import urllib.parse

import webview

import compute_nodes
import config
import hosts_ui
import model_registry as mr
import osbits
import theme
import official  # is this the original AI Suite? (LICENSE section 2)
import updater  # newer official versions from GitHub Releases

APP_DIR = os.path.dirname(os.path.abspath(__file__))
if os.path.join(APP_DIR, "node") not in sys.path:
    sys.path.insert(0, os.path.join(APP_DIR, "node"))
try:
    import vb_common                       # node/vb_common.py, shared with the host agent
    _MODEL_EXTS = vb_common.MODEL_EXTS
except Exception:  # noqa: BLE001 - the Suite still starts; links are then judged by extension
    vb_common = None
    _MODEL_EXTS = (".safetensors", ".ckpt", ".pt", ".pth", ".bin", ".gguf", ".onnx", ".sft")

_NO_WINDOW = {"creationflags": 0x08000000} if os.name == "nt" else {}
# A fresh copy (no nodes.json yet - read before anything writes it) shows the welcome panel until it
# is answered (firstrun.json); "Set up this computer…" at the bottom of the hub opens it again.
_FRESH_INSTALL = not os.path.isfile(compute_nodes.NODES_FILE)
_FIRST_RUN_FILE = os.path.join(APP_DIR, "firstrun.json")
_UNFILTERED = {r.tag for r in mr._CURATED if r.uncensored}
MAC_ID, PC_ID = "mac", "pc"
# How long this computer's host server gets to stop when asked: it first waits (up to 160 s) for
# engine starts still under way, then gives back the engines it held for other computers. Ended
# sooner, those engines would be left running with nobody's lease.
HOST_STOP_WAIT = 200.0
# Remove (forget_host): its places in line are left with calls this short, on a thread of their own, and Remove
# waits this long for their first round (a host that answers is done by then; one that went to sleep never holds it
# up, and neither do the tries again later).
LEAVE_CALL_S = 5.0
FORGET_WAIT = 2.0
# A leave that didn't reach the host (asleep, switched off) is that one pending action: tried again after these
# waits (about 30, 90, 210 and 450 s after Remove), never after LEAVE_RETRY_FOR (the host keeps a line across a
# restart for 10 min, docs 8.9), once the Suite closes, or once that host is paired again. Nothing after that.
LEAVE_RETRY_S = (30.0, 60.0, 120.0, 240.0)
LEAVE_RETRY_FOR = 600.0
# pywebview window uid -> (SuiteApi, Node): which host a window's model downloads go to.
_WINDOW_NODES: dict = {}
_log = compute_nodes._log


def _mac() -> dict:
    return (config.SSH_HOSTS or {}).get("mac-studio", {})


def _comfy_root_of(py):
    """ComfyUI's folder for its own Python (portable: <x>/python_embeded -> <x>/ComfyUI; a venv inside
    ComfyUI: the venv's parent), or None when that folder has no main.py."""
    if not py:
        return None
    d = os.path.dirname(os.path.abspath(py))
    root = None
    if os.path.basename(d).lower() in ("python_embeded", "python_embedded"):
        root = os.path.join(os.path.dirname(d), "ComfyUI")
    else:
        p = d
        for _ in range(3):
            if os.path.basename(p).lower() in (".venv", "venv"):
                root = os.path.dirname(p)
                break
            p = os.path.dirname(p)
    return root if root and os.path.isfile(os.path.join(root, "main.py")) else None


def _comfy_python_in(folder):
    """(ComfyUI folder, its Python) for a folder a person picked: the folder with main.py, or the
    portable folder around it (ComfyUI_windows_portable). None when it isn't a ComfyUI with its own
    Python (python_embeded next to it, or a .venv / venv inside it)."""
    folder = os.path.abspath(os.path.expanduser(str(folder or "")))
    for root in (folder, os.path.join(folder, "ComfyUI")):
        if not os.path.isfile(os.path.join(root, "main.py")):
            continue
        up = os.path.dirname(root)
        cands = [os.path.join(up, "python_embeded", "python.exe"), os.path.join(up, "python_embedded", "python.exe")]
        for v in (".venv", "venv"):
            cands += [os.path.join(root, v, "Scripts", "python.exe"), os.path.join(root, v, "bin", "python3"),
                      os.path.join(root, v, "bin", "python")]
        for c in cands:
            if os.path.isfile(c):
                return root, c
    return None


def _mutex_exists(name: str) -> bool:
    """Is another process holding this single-instance name (i.e. that app is open)? (A named
    mutex on Windows, a locked file on macOS / Linux: osbits.)"""
    return osbits.running(name)


def _is_model_link(url: str) -> bool:
    if not url:
        return False
    if vb_common is not None:
        try:
            return vb_common.is_model_url(url)
        except Exception:  # noqa: BLE001
            pass
    path = urllib.parse.urlsplit(url).path.lower()
    return url.lower().startswith(("http://", "https://")) and path.endswith(_MODEL_EXTS)


def _safe(fallback):
    """Hub API methods always answer the page with a plain dict, never a traceback."""
    def deco(fn):
        @functools.wraps(fn)
        def wrapper(self, *args, **kwargs):
            try:
                return fn(self, *args, **kwargs)
            except Exception:  # noqa: BLE001
                _log(f"SuiteApi.{fn.__name__} failed:\n{traceback.format_exc()}")
                return dict(fallback)
        return wrapper
    return deco


_FAIL = {"ok": False, "error": "Something went wrong on this computer — try again.",
         "message": "Something went wrong on this computer — try again."}

_TOAST_JS = r"""(function(t,bad){try{
var d=document.createElement('div');d.textContent=t;
d.style.cssText='position:fixed;left:50%;bottom:28px;transform:translateX(-50%);z-index:2147483647;'+
'max-width:80vw;padding:10px 16px;border-radius:10px;font:13px/1.45 "Segoe UI",system-ui,sans-serif;'+
'color:#fff;background:'+(bad?'#7d2c27':'#2f2e2b')+';border:1px solid #57534d;box-shadow:0 10px 34px #0009';
document.body.appendChild(d);setTimeout(function(){d.remove();},bad?9000:6000);}catch(e){}})"""

# A problem that must not vanish on its own (an app that didn't load): stays until dismissed.
_BANNER_JS = r"""(function(t){try{
var o=document.getElementById('suite-banner');if(o)o.remove();
var d=document.createElement('div');d.id='suite-banner';d.setAttribute('role','alert');d.textContent=t;
d.style.cssText='position:fixed;left:0;right:0;top:0;z-index:2147483647;padding:12px 46px 12px 16px;'+
'font:13.5px/1.5 "Segoe UI",system-ui,sans-serif;color:#fff;background:#7d2c27;'+
'border-bottom:1px solid #57534d;box-shadow:0 8px 28px #0009';
var x=document.createElement('button');x.textContent='×';x.title='Dismiss';
x.style.cssText='position:absolute;right:10px;top:5px;background:none;border:0;color:#fff;font-size:22px;cursor:pointer';
x.onclick=function(){d.remove();};d.appendChild(x);document.body.appendChild(d);}catch(e){}})"""


def _user32():
    import ctypes
    return ctypes.windll.user32


def _hwnd(win) -> int:
    """A pywebview window's native handle (0 when it can't be had)."""
    try:
        return int(win.native.Handle.ToInt64())
    except Exception:  # noqa: BLE001 - not WinForms, or not shown yet
        pass
    try:
        return int(_user32().FindWindowW(None, str(win.title)) or 0)
    except Exception:  # noqa: BLE001
        return 0


def _flash(win) -> bool:
    """Flash a window's taskbar button until it is looked at (FlashWindowEx; Windows only, nothing on
    macOS). It never brings the window forward or takes the focus (docs 7.4). True when asked."""
    if os.name != "nt" or win is None:
        return False
    try:
        import ctypes
        from ctypes import wintypes
        hwnd = _hwnd(win)
        if not hwnd:
            return False

        class FLASHWINFO(ctypes.Structure):
            _fields_ = [("cbSize", wintypes.UINT), ("hwnd", wintypes.HWND), ("dwFlags", wintypes.DWORD),
                        ("uCount", wintypes.UINT), ("dwTimeout", wintypes.DWORD)]
        # FLASHW_ALL (caption + taskbar button) | FLASHW_TIMERNOFG (until the window is brought forward)
        fi = FLASHWINFO(ctypes.sizeof(FLASHWINFO), hwnd, 0x3 | 0xC, 0, 0)
        _user32().FlashWindowEx(ctypes.byref(fi))
        return True
    except Exception:  # noqa: BLE001
        _log(f"flashing a window:\n{traceback.format_exc()}")
        return False


def _chime_fallback() -> None:
    """The page's WebAudio chime couldn't play (no sound device, audio not allowed yet): the system's
    own notification sound instead (Windows: MessageBeep; macOS: afplay; Linux: canberra / paplay
    when there is one). Never waits for it."""
    osbits.system_sound()


def _eta_long(eta) -> str:
    """[10, 20] -> "about 10–20 minutes" (the waiting room's and §7.7's wording)."""
    t = compute_nodes.share_eta_text(eta)
    if t.startswith("about "):
        return t[:-len("min")] + "minutes" if t.endswith(" min") else t
    return "no estimate yet" if t == "no estimate" else t


class SuiteApi:
    def __init__(self):
        self._window = None
        self._nodes = compute_nodes.load_nodes()
        self._lock = threading.RLock()
        self._closing = False
        self._builder_windows: dict = {}     # node id -> Visual Builder window
        # ComfyUI windows (the ComfyUI tile and Visual Builder apps), keyed by
        # (node id, device id, kind) with kind "comfy" or "app:<template>".
        self._engine_windows: dict = {}
        self._window_engine: dict = {}       # same key -> the Engine it shows
        self._opening: set = set()           # keys being opened right now (double-click guard)
        self._claims: dict = {}              # id(engine) -> [engine, opens in flight] (don't stop it under them)
        self._force_close: set = set()       # window keys a Stop closed: their engine stops for everyone
        self._static = None                  # serves vb_ui/ for the Visual Builder
        self._themes = None
        self._cleanup_done = threading.Event()
        self._named_cleanup = threading.Event()   # start-up let-go of old leases on ssh hosts finished
        self._named_pending: set = set()     # ssh host ids where that let-go failed (tried again before an open)
        self._named_lock = threading.Lock()  # one such retry at a time; guards _named_opens
        self._named_opens: dict = {}         # ssh host id -> opens past that point (they may take a lease)
        self._host_servers: dict = {}        # node id -> hosts_ui.LocalHostServer / SshHostServer
        self._host_stopping: dict = {}       # node id -> the thread stopping this computer's host server
        self._share_lock = threading.Lock()  # one change of "Share this computer" at a time
        self._admin_windows: dict = {}       # node id -> its Host settings window
        # GPU sharing (docs/gpu-sharing.md 7.2-7.4)
        self._waits: dict = {}               # window key -> _Waiting (a window in its waiting room)
        self._share_heard: dict = {}         # node id -> the listener on its ShareClient.watch
        self._share_ready: dict = {}         # node id -> cards it was this computer's turn on (last look)
        self._share_offered: dict = {}       # node id -> those of them offered, not started yet (last look)
        self._share_own: dict = {}           # node id -> {card ("" = any card there): this computer's own line
        #                                      actions in flight on it} (a turn they give on that card is no news)
        self._turn_starts: dict = {}         # (node id, card) -> the turn (ready_by) a window here restarted ComfyUI for
        self._seen_down: set = set()         # (node id, card): a window here is on it and its engine was seen gone
        #                                      (Gaming stopped it, it crashed): loaded again on the next turn there
        self._reloaded: set = set()          # (node id, card) loaded again for a turn: views from before its engine
        #                                      came back (not running yet) are old news until one shows it running
        self._restarting: set = set()        # (node id, card) whose restart for a turn is under way
        self._game_guard = None              # (when asked, does the host's game guard work) - the strip's games note
        self._cold: set = set()              # window keys closed for Gaming: their engine is let go of with no keep-ready
        self._owner_watch = None             # ShareWatch on this computer's own host server (sharing on)
        self._leaving: list = []             # threads leaving a line (waited for briefly at exit)
        self._closing_ev = threading.Event()  # set when the Suite closes: a Remove's leave retries stop waiting

    # --- helpers ---------------------------------------------------------- #
    def _js(self, fn: str, *args) -> None:
        if self._window is None or self._closing:
            return
        try:
            self._window.evaluate_js(f"{fn}({','.join(json.dumps(a) for a in args)})")
        except Exception:  # noqa: BLE001 - window closing
            pass

    def _node(self, node_id=None):
        """A host by id; None / "" = the Suite-wide target (the switcher's choice)."""
        if not node_id:
            return compute_nodes.get_selected()
        n = self._nodes.get(node_id)
        if n is None:                        # paired from Bootleg Claude meanwhile?
            n = compute_nodes.sync_nodes().get(node_id)
        return n

    def _local_node(self):
        # list(): sync_nodes()/forget() may change the dict from another thread meanwhile.
        return next((n for n in list(self._nodes.values()) if n.kind == "local"), None)

    def _share_on(self) -> bool:
        n = self._local_node()
        return bool(n and n.cfg.get("share_on_network"))

    def _host_server(self, node):
        with self._lock:
            hs = self._host_servers.get(node.id)
            if hs is None:
                hs = (hosts_ui.LocalHostServer.for_node(node) if node.kind == "local"
                      else hosts_ui.SshHostServer(node))
                self._host_servers[node.id] = hs
            return hs

    def _stop_local_host(self, node, hs, then_share=None) -> None:
        """Stop this computer's host server (if this Suite started it), giving it HOST_STOP_WAIT to
        hand back the engines it held for other computers, then sweep: an engine it still held
        when it ended (or crashed) stops unless someone's live lease holds it — never the Suite's
        or Bootleg Claude's, never the Mac's Ollama app, never one recorded without leases (older
        callers; only engine-stop ends those). An adopted ComfyUI (the Mac's start.sh one) that
        has leases is swept like any other once none of them is live (engine-sweep). then_share:
        start it again with that network setting (the Host settings window still needs it)."""
        try:
            was = getattr(hs, "proc", None) is not None      # (one we started: it may have held engines)
            try:
                hs.stop(timeout=HOST_STOP_WAIT)
            except Exception:  # noqa: BLE001
                _log(f"stopping this computer's host server:\n{traceback.format_exc()}")
            if self._closing or not was:
                return                       # (closing: the exit's own sweep follows)
            try:
                r = node.run("engine-sweep", "--kind", "all", timeout=90)
                refused = compute_nodes.stop_refusal(r)
                if refused:
                    _log(f"sweep after the host server stopped: {refused}")
                elif r.get("stopped"):
                    _log(f"sweep after the host server stopped: stopped {r['stopped']}")
            except Exception:  # noqa: BLE001
                _log(f"sweep after the host server stopped:\n{traceback.format_exc()}")
            if then_share is not None and not self._closing:
                with self._lock:
                    wanted = node.id in self._admin_windows
                if wanted:
                    ok, msg = hs.ensure(share=then_share)
                    if not ok:
                        _log(f"restarting this computer's host server: {msg}")
        finally:
            with self._lock:
                if self._host_stopping.get(node.id) is threading.current_thread():
                    self._host_stopping.pop(node.id, None)

    def _stop_local_host_bg(self, node, hs, then_share=None) -> None:
        """_stop_local_host on its own thread (a page call never waits for it); starting the host
        server again waits for it first (_host_stopped)."""
        t = threading.Thread(target=self._stop_local_host, args=(node, hs, then_share), daemon=True)
        with self._lock:
            self._host_stopping[node.id] = t
        t.start()

    def _host_stopped(self, node) -> None:
        """Wait for a stop of this computer's host server still under way (before starting it)."""
        with self._lock:
            t = self._host_stopping.get(node.id)
        if t is not None and t is not threading.current_thread():
            t.join(HOST_STOP_WAIT + 120)

    def _theme_script(self) -> str:
        if self._themes is None:
            self._themes = _themes_js()
        return self._themes

    def _ssh(self, command: str, timeout: float = 20.0):
        """One command on the Mac (for the hub's Mac status line)."""
        node = self._node(MAC_ID)
        if node is not None and node.kind == "ssh":
            code, out, err = node.transport.exec(command, timeout)
            return (0 if code == 0 else 1), out, err
        mac = _mac()
        cmd = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8",
               "-o", "StrictHostKeyChecking=accept-new"]
        key = os.path.expanduser(mac.get("key_path") or "")
        if key and os.path.isfile(key):
            cmd += ["-i", key]
        cmd += [f"{mac.get('user')}@{mac.get('host')}" if mac.get("user") else mac.get("host", ""),
                command]
        try:
            r = subprocess.run(cmd, capture_output=True, timeout=timeout,
                               stdin=subprocess.DEVNULL, **_NO_WINDOW)
            return r.returncode, r.stdout.decode("utf-8", "replace"), r.stderr.decode("utf-8", "replace")
        except (subprocess.TimeoutExpired, OSError) as e:
            return 1, "", str(e)

    def _where(self, node, engine=None) -> str:
        """'Mac Studio', or 'This computer · RTX 5070 Ti' for a local card."""
        dev = engine.device_name if engine is not None else ""
        return f"{node.label} · {dev}" if node.kind == "local" and dev else node.label

    def _push_engine(self, node, engine, state: str, note: str = "") -> None:
        self._js("engineState", node.id, state, note, engine.device_name if engine else "")

    def _mac_engine_state(self) -> str:
        node = self._node(MAC_ID)
        states = [e.state for e in node.engine_objects()] if node else []
        for s in ("starting", "stopping", "running"):
            if s in states:
                return s
        return "stopped"

    # --- public API (the hub page) ------------------------------------------ #
    @_safe({})
    def theme(self) -> dict:
        return theme.get_theme()

    # --- is this the original? (official.py, LICENSE section 2) ------------- #
    @_safe({"kind": "modified", "ask": False, "label": ""})
    def official(self) -> dict:
        """The page's start: a modified copy asks for the agreement before anything else."""
        return official.view()

    @_safe({"ok": False})
    def official_agree(self) -> dict:
        return {"ok": official.accept()}

    # --- updates (updater.py: the newest signed GitHub Release) ------------- #
    @_safe({"state": "unknown", "why": "The update check failed."})
    def update_check(self, force=False) -> dict:
        return updater.check(force=bool(force))

    @_safe({"ok": False, "error": "Updating failed."})
    def update_apply(self) -> dict:
        return updater.apply()

    @_safe({"ok": False})
    def update_restart(self) -> dict:
        """Start the hub again once this one has closed (it closes right away)."""
        updater.restart_after_exit()
        w = self._window
        if w is not None:
            threading.Thread(target=w.destroy, daemon=True).start()
        return {"ok": True}

    @_safe({"ok": False})
    def official_quit(self) -> dict:
        w = self._window
        if w is not None:
            threading.Thread(target=w.destroy, daemon=True).start()
        return {"ok": True}

    @_safe({"online": False, "error": "status check failed"})
    def status(self) -> dict:
        """One ssh round trip: Mac up?, installed models, what's loaded, free
        memory, and whether ComfyUI answers there. No ssh Mac set up (MAC_SSH_HOST empty - any copy
        but one made for it): no ssh at all, and the page shows no Mac line."""
        if not str(_mac().get("host") or "").strip():
            return {"online": False, "no_mac": True, "comfy_state": "stopped",
                    "chat_open": _mutex_exists("Local\\BootlegClaudeSingleInstance")}
        code, out, err = self._ssh(
            "curl -s -m 3 localhost:11434/api/tags; echo; echo '@@SPLIT@@';"
            "curl -s -m 3 localhost:11434/api/ps; echo; echo '@@SPLIT@@';"
            "curl -s -m 2 -o /dev/null -w '%{http_code}' 127.0.0.1:8188/system_stats; echo; echo '@@SPLIT@@';"
            "memory_pressure 2>/dev/null | tail -1", timeout=15)
        comfy_state = self._mac_engine_state()
        st = {"online": code == 0 and "@@SPLIT@@" in out, "chat_open": _mutex_exists(
              "Local\\BootlegClaudeSingleInstance"), "comfy_state": comfy_state}
        if not st["online"]:
            st["error"] = (err or "no answer").strip()[:200]
            return st
        parts = out.split("@@SPLIT@@")
        try:
            tags = json.loads(parts[0].strip() or "{}").get("models") or []
        except ValueError:
            tags = []
        try:
            ps = json.loads(parts[1].strip() or "{}").get("models") or []
        except ValueError:
            ps = []
        # Aliases (dolphin-venice:24b == hf.co/...Dolphin...:Q8_0) share a digest:
        # count each actual model once, unfiltered if any of its names says so.
        by_digest: dict = {}
        for m in tags:
            by_digest.setdefault(m.get("digest") or m.get("name"), []).append(m.get("name") or "")
        st["models"] = len(by_digest)
        st["unfiltered"] = sum(1 for ns in by_digest.values() if any(
            n in _UNFILTERED or re.search(r"abliterat|uncensor|heretic|dolphin", n, re.I) for n in ns))
        st["loaded"] = [{"name": m.get("name"), "gb": round((m.get("size") or 0) / 1e9, 1)}
                        for m in ps]
        st["comfy_up"] = parts[2].strip() == "200"
        m = re.search(r"(\d+)%", parts[3] if len(parts) > 3 else "")
        st["mem_free_pct"] = int(m.group(1)) if m else None
        if st["comfy_up"] and comfy_state == "stopped":
            st["comfy_state"] = "running_elsewhere"
        return st

    @_safe(_FAIL)
    def open_chat(self) -> dict:
        if _mutex_exists("Local\\BootlegClaudeSingleInstance"):
            return {"ok": True, "already": True}
        py = osbits.venv_python(APP_DIR, windowed=True)
        subprocess.Popen([py, os.path.join(APP_DIR, "gui.py")], cwd=APP_DIR,
                         creationflags=0x00000008 | 0x00000200 if os.name == "nt" else 0)
        return {"ok": True}

    # --- the welcome panel (a fresh copy's first start; "Set up this computer" later) -------- #
    @_safe({"show": False})
    def first_run(self) -> dict:
        """What the welcome panel shows: this computer's ComfyUI (pictures) and Ollama (chat), and
        whether it is shared. show = a fresh copy (no nodes.json when the Suite started) not yet
        past the panel."""
        node = self._local_node()
        py = getattr(getattr(node, "transport", None), "python", None) if node is not None else None
        root = _comfy_root_of(py) if py and os.path.isfile(py) else None
        try:
            import host_link                                   # (its Ollama finder: app, PATH, the usual places)
            ollama = bool(host_link.ollama_installed())
        except Exception:  # noqa: BLE001
            ollama = False
        return {"show": _FRESH_INSTALL and not os.path.isfile(_FIRST_RUN_FILE), "comfy": bool(root),
                "comfy_root": root, "ollama": ollama,
                "os": "windows" if os.name == "nt" else "mac" if sys.platform == "darwin" else "linux",
                "share": bool(node is not None and node.cfg.get("share_on_network")),
                "local_id": node.id if node is not None else None}

    @_safe(_FAIL)
    def pick_comfy_folder(self) -> dict:
        """"ComfyUI is in another folder…": a folder dialog; its Python then runs this computer's ComfyUI
        and host helper (nodes.json "python" for This computer)."""
        node = self._local_node()
        if node is None or self._window is None:
            return dict(_FAIL)
        kind = getattr(getattr(webview, "FileDialog", None), "FOLDER", None)
        if kind is None:
            kind = getattr(webview, "FOLDER_DIALOG", 20)
        res = self._window.create_file_dialog(kind)
        if not res:
            return {"ok": False, "cancelled": True}
        folder = res[0] if isinstance(res, (list, tuple)) else res
        found = _comfy_python_in(folder)
        if not found:
            msg = ("That folder doesn't look like ComfyUI: pick the one with main.py in it (for the Windows "
                   "portable build, ComfyUI_windows_portable). ComfyUI needs its own Python next to it "
                   "(python_embeded, or a .venv folder inside it).")
            return {"ok": False, "message": msg, "error": msg}
        root, py = found
        node.cfg["python"] = py
        node.transport.python = py
        compute_nodes.save_node_field(node.id, "python", py)
        return {"ok": True, "comfy_root": root, "message": f"ComfyUI found at {root}."}

    # --- "Folders": where this computer keeps each kind of data -------------------------------- #
    def _local_folder_list(self) -> list:
        """[{key, label, what, path, exists}] for This computer. ComfyUI's folders come from its host
        helper (the owner's output folder, ComfyUI's own place); the rest are this app's."""
        node = self._local_node()
        cfg = {}
        if node is not None:
            try:
                r = node.run("config", timeout=30)
                cfg = r if isinstance(r, dict) and not r.get("error") else {}
            except Exception:  # noqa: BLE001
                cfg = {}
        comfy = cfg.get("comfy_root") or ""
        try:
            import host_link
            chat_models = host_link.ollama_models_dir()
        except Exception:  # noqa: BLE001
            chat_models = os.path.abspath(os.path.expanduser(
                os.environ.get("OLLAMA_MODELS") or os.path.join("~", ".ollama", "models")))
        # (the host helper says where models really are: its models folder - Host settings > Settings - or
        # ComfyUI's and Ollama's own)
        chat_models = cfg.get("chat_models") or chat_models
        home = (getattr(getattr(node, "transport", None), "home", None) if node is not None else None) \
            or os.path.join(os.path.expanduser("~"), "ai-host")
        rows = [
            ("pictures", "Pictures you make", "Everything ComfyUI makes here (sounds and music in its audio folder)",
             cfg.get("output_dir") or (os.path.join(comfy, "output") if comfy else "")),
            ("image_models", "Image models", "What Visual Builder and ComfyUI download (checkpoints, LoRAs, …)",
             cfg.get("image_models") or (os.path.join(comfy, "models") if comfy else "")),
            ("chat_models", "Chat models", "Ollama’s models (Bootleg Claude)", chat_models),
            ("chats", "Bootleg Claude chats", "Your saved conversations",
             os.path.abspath(os.environ.get("CONVERSATIONS_DIR") or os.path.join(APP_DIR, "conversations"))),
            ("comfyui", "ComfyUI itself", "The ComfyUI program this computer runs", comfy),
            ("host", "Sharing and host data", "Paired computers, the owner key, the line, downloads in progress",
             os.path.abspath(os.path.expanduser(home))),
            ("logs", "Logs", "What AI Suite and Bootleg Claude write down while they run", osbits.app_data_dir(create=False)),
            ("app", "AI Suite itself", "This app’s own folder", APP_DIR),
        ]
        return [{"key": k, "label": lab, "what": what, "path": p, "exists": bool(p) and os.path.isdir(p)}
                for k, lab, what, p in rows]

    @_safe({"folders": []})
    def local_folders(self) -> dict:
        """The "Folders" list for This computer (one look at its host helper's settings)."""
        return {"folders": self._local_folder_list()}

    @_safe(_FAIL)
    def open_local_folder(self, key) -> dict:
        """Show one of This computer's folders in the file manager (the path is looked up here again, never
        taken from the page)."""
        row = next((f for f in self._local_folder_list() if f["key"] == str(key)), None)
        if row is None or not row["exists"]:
            msg = "That folder isn’t there yet — it’s made the first time something is saved in it."
            return {"ok": False, "message": msg, "error": msg}
        if not osbits.open_folder(row["path"]):
            return {"ok": False, "message": "This computer couldn’t open its file manager.",
                    "error": "This computer couldn’t open its file manager."}
        return {"ok": True}

    # --- "In your browser…": the side panel for Edge, Chrome and the like (browser_ext/) --------- #
    @_safe(_FAIL)
    def browser_status(self) -> dict:
        """The browsers here and whether each may start this copy's helper (browser_host.py)."""
        import browser_setup
        r = browser_setup.status()
        r["ok"] = r["ready"]
        if not r["ready"]:
            r["message"] = r["error"] = "This copy is missing the browser extension’s files."
        return r

    @_safe(_FAIL)
    def browser_connect(self) -> dict:
        """Register the helper with every browser found here (the person pressed Connect)."""
        import browser_setup
        bad = [d for d in browser_setup.connect() if not d["ok"]]
        _log("browser: connected" + (f", not: {[d['id'] for d in bad]}" if bad else ""))
        r = self.browser_status()
        if bad:
            msg = f"Couldn’t connect {bad[0]['name']}: {bad[0].get('error') or 'it didn’t stay connected'}."
            r.update(ok=False, message=msg, error=msg)
        return r

    @_safe(_FAIL)
    def browser_disconnect(self) -> dict:
        import browser_setup
        browser_setup.disconnect()
        _log("browser: disconnected")
        return self.browser_status()

    @_safe(_FAIL)
    def browser_page(self, browser_id) -> dict:
        """Open a browser on its own extensions page."""
        import browser_setup
        if browser_setup.open_extensions_page(str(browser_id)):
            return {"ok": True}
        msg = "That browser couldn’t be opened. Open it yourself and go to its extensions page."
        return {"ok": False, "message": msg, "error": msg}

    @_safe(_FAIL)
    def browser_folder(self) -> dict:
        import browser_setup
        if osbits.open_folder(browser_setup.EXT_DIR):
            return {"ok": True}
        msg = "This computer couldn’t open its file manager."
        return {"ok": False, "message": msg, "error": msg}

    # --- "Give AI Suite to someone…": one install file made from this copy ---------------------- #
    @_safe(_FAIL)
    def export_info(self) -> dict:
        """What the panel shows first: this copy's version, the file's name, the install steps."""
        import make_package
        r = make_package.info()
        r["ok"] = True
        return r

    @_safe(_FAIL)
    def export_package(self, host_only=False, thumbs=False, ready="") -> dict:
        """The system's Save dialog (starting on the Desktop), then the install file is made there from
        this copy's own files - so it is always the version running now. make_package keeps out
        everything private and stops if one of this computer's details turns up in a file.
        ready: a system (offline.TARGETS) to make it ready to run on - its own Python and libraries go in,
        downloaded the first time for that system; the page hears how far it got (exportProgress)."""
        import make_package
        if self._window is None:
            return dict(_FAIL)
        host_only = bool(host_only)
        thumbs = bool(thumbs) and not host_only
        ready = str(ready or "") or None
        if ready:
            import offline
            if ready not in offline.TARGETS:
                return dict(_FAIL)
        home = os.path.expanduser("~")
        start = next((d for d in (os.path.join(home, "Desktop"), os.path.join(home, "Downloads"), home)
                      if os.path.isdir(d)), "")
        kind = getattr(getattr(webview, "FileDialog", None), "SAVE", None) or getattr(webview, "SAVE_DIALOG", 30)
        res = self._window.create_file_dialog(kind, directory=start,
                                              save_filename=make_package.file_name(host_only, ready=ready),
                                              file_types=("Zip file (*.zip)",))
        if not res:
            return {"ok": False, "cancelled": True}
        path = str(res[0] if isinstance(res, (list, tuple)) else res)
        if not path.lower().endswith(".zip"):
            path += ".zip"
        r = make_package.build(path, host_only=host_only, thumbs=thumbs, ready=ready,
                               progress=lambda t: self._js("exportProgress", t))
        if not r.get("ok"):
            r["message"] = r.get("error")
            _log(f"export failed: {r.get('error')}")
            return r
        self._last_export = r["folder"]
        r["size_mb"] = round(r["size"] / 1e6, 1)
        _log(f"export: {r['name']} ({r['size']} bytes, version {r['version']}) saved")
        return r

    @_safe(_FAIL)
    def copy_text(self, text) -> dict:
        """Put text on this computer's clipboard (the install steps), for when the page itself may not:
        clip on Windows, pbcopy on macOS, wl-copy / xclip / xsel on Linux."""
        text = str(text or "")[:20000]
        if not text:
            return dict(_FAIL)
        if osbits.IS_WIN:
            # (Windows line ends, and no BOM: clip would keep it as a character)
            tries = [(["clip"], text.replace("\r\n", "\n").replace("\n", "\r\n").encode("utf-16-le"))]
        elif osbits.IS_MAC:
            tries = [(["pbcopy"], text.encode("utf-8"))]
        else:
            tries = [(c, text.encode("utf-8")) for c in (["wl-copy"], ["xclip", "-selection", "clipboard"],
                                                         ["xsel", "--clipboard", "--input"])]
        for cmd, data in tries:
            try:
                p = subprocess.run(cmd, input=data, timeout=5, capture_output=True,
                                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                if p.returncode == 0:
                    return {"ok": True}
            except (OSError, subprocess.SubprocessError):
                continue
        msg = "Couldn’t copy them: select the instructions and copy them yourself."
        return {"ok": False, "message": msg, "error": msg}

    @_safe(_FAIL)
    def open_export_folder(self) -> dict:
        """Show the folder the install file was just saved in."""
        folder = getattr(self, "_last_export", None)
        if not folder or not osbits.open_folder(folder):
            msg = "This computer couldn’t open that folder."
            return {"ok": False, "message": msg, "error": msg}
        return {"ok": True}

    @_safe(_FAIL)
    def open_link(self, url) -> dict:
        """A web page (where to get ComfyUI / Ollama) in the system's browser."""
        url = str(url or "")
        if not url.startswith(("https://", "http://")):
            return dict(_FAIL)
        import webbrowser
        webbrowser.open(url)
        return {"ok": True}

    @_safe({"ok": True})
    def first_run_done(self) -> dict:
        """The welcome panel was answered: don't show it again on its own."""
        try:
            with open(_FIRST_RUN_FILE, "w", encoding="utf-8") as f:
                json.dump({"done": True, "at": int(time.time())}, f)
        except OSError as e:
            _log(f"first run marker: {e}")
        return {"ok": True}

    @_safe({"nodes": []})
    def nodes(self) -> dict:
        return {"nodes": [{"id": n.id, "label": n.label, "kind": n.kind} for n in list(self._nodes.values())]}

    # --- the target switcher ------------------------------------------------------- #
    @_safe({"selected": None, "targets": [], "share": False})
    def targets(self) -> dict:
        """Everything the switcher lists: This computer first, then ssh hosts, then paired
        LAN hosts. owner = this computer may open the host's settings."""
        nodes = compute_nodes.sync_nodes()
        order = {"local": 0, "ssh": 1, "http": 2}
        rows = []
        for n in sorted(nodes.values(), key=lambda n: (order.get(n.kind, 3), n.label.lower())):
            rows.append({"id": n.id, "label": n.label, "kind": n.kind, "role": n.role,
                         "owner": n.role == "owner",
                         "address": getattr(n.transport, "url", "") if n.kind == "http" else ""})
        return {"selected": compute_nodes.selected_id(), "targets": rows, "share": self._share_on()}

    @_safe(_FAIL)
    def select_target(self, node_id: str) -> dict:
        """The switcher's choice: what the ComfyUI and Visual Builder cards (and Bootleg Claude) use."""
        node = compute_nodes.set_selected(node_id or "")
        if node is None:
            msg = "That host isn't set up any more."
            return {"ok": False, "error": msg, "message": msg}
        return {"ok": True, "selected": node.id, "label": node.label, "kind": node.kind}

    @_safe({"hosts": [], "error": "Couldn't look for hosts just now."})
    def discover_hosts(self) -> dict:
        """One look around the network (about 1.5 s); nothing keeps listening afterwards."""
        return {"hosts": compute_nodes.discover(timeout=1.5), "error": None}

    @_safe(_FAIL)
    def pair_host(self, address: str, code: str, client_name: str = "") -> dict:
        """Pair with a host on the network (its owner made the 6-digit code) and make it the target."""
        try:
            node = compute_nodes.pair(address, code, (client_name or "").strip() or None)
        except compute_nodes.HostError as e:
            return {"ok": False, "error": str(e), "message": str(e)}
        compute_nodes.set_selected(node.id)
        return {"ok": True, "id": node.id, "label": node.label}

    @_safe(_FAIL)
    def forget_host(self, node_id: str) -> dict:
        """Remove a paired host from this computer: close its windows, let go of its engines
        (the ones started from here are stopped), then drop it from the list."""
        node = self._node(node_id)
        if node is None or node.kind != "http":
            msg = "Only hosts added from the network can be removed here."
            return {"ok": False, "error": msg, "message": msg}
        # Its places in line are left and its engines let go of on a thread of their own (a host that went to
        # sleep never holds up Remove); waited for briefly, so with a host that answers it is done by the reply.
        engines = [e for e in node.engine_objects() if e.state != "stopped" or e.started_here or e.lease]
        leaving = self._leave_lines(node, engines)
        self._close_node_windows(node)
        with self._lock:
            bw = self._builder_windows.get(node.id)
        if bw is not None:
            try:
                bw.destroy()
            except Exception:  # noqa: BLE001
                pass
        if leaving is not None:
            first = getattr(leaving, "first_round", None)
            if first is not None:
                first.wait(FORGET_WAIT)      # (only the first round: tries again later never hold up Remove)
            else:
                leaving.join(FORGET_WAIT)
        if not compute_nodes.forget(node.id):
            msg = "Couldn't remove it (nodes.json couldn't be saved)."
            return {"ok": False, "error": msg, "message": msg}
        with self._lock:                     # (its line's long-poll goes with it)
            fn = self._share_heard.pop(node.id, None)
            self._share_ready.pop(node.id, None)
            self._share_offered.pop(node.id, None)
        if fn is not None:
            node.share_client().watch.unlisten(fn)
            node.share_client().watch.stop()
        return {"ok": True, "selected": compute_nodes.selected_id()}

    def _leave_lines(self, node, engines=()):
        """Leave every line (and end every turn) this computer has on a LAN host, as the host last said and
        as its waiting rooms know it, then let go of `engines` there (forget_host). On a daemon thread (waited
        for briefly at exit): one LEAVE_CALL_S request per card and no look afterwards, so a host that stopped
        answering never holds up Remove. Its waiting rooms show "not in line" at once and close without
        leaving again. A leave - or an engine's let-go - that didn't reach the host is tried again a few times
        (LEAVE_RETRY_S, within LEAVE_RETRY_FOR), so its places don't hold up the line and its engine isn't kept
        running for this computer once it is back. The thread (its `first_round` Event is set once every card and
        engine was tried once: Remove waits for that only), or None when there is nothing to do."""
        with self._lock:
            heard = node.id in self._share_heard
            rooms = [w for w in self._waits.values() if w.node is node]
        sc = node.share_client() if (heard or rooms) else None
        cards = []
        if sc is not None:
            for c in list((sc.watch.last or {}).get("cards") or []):
                if not isinstance(c, dict) or not c.get("id"):
                    continue
                h = c.get("holder") if isinstance(c.get("holder"), dict) else {}
                if h.get("you") or any(isinstance(x, dict) and x.get("you") for x in c.get("line") or []):
                    cards.append(str(c["id"]))
            for w in rooms:
                if w.forget() and w.card and w.card not in cards:
                    cards.append(str(w.card))
        engines = list(engines)
        if not cards and not engines:
            return None
        first_round = threading.Event()

        def leave(todo) -> list:
            """One leave call per card; the cards whose leave didn't reach the host (no answer, or the host
            failing: 5xx) - a refusal or "no place there" (404) is an answer."""
            unreached = []
            for cid in todo:
                if self._closing:            # (no new host call once the Suite is closing: its lease lapses there)
                    unreached.append(cid)
                    continue
                r = sc._call("POST", "/v1/share/leave", {"card": cid}, timeout=LEAVE_CALL_S)
                if r.get("error") and r.get("status") != 404:
                    _log(f"leaving the line for {cid} on {node.id} (forgetting it): {r.get('status')} {r['error']}")
                    st = r.get("status")
                    if st is None or (isinstance(st, int) and st >= 500):
                        unreached.append(cid)
            return unreached

        def let_go(todo) -> list:
            """Each engine let go of; the ones whose let-go didn't reach the host (Engine.let_go_unreached)."""
            unreached = []
            for e in todo:
                if self._closing:            # (as for the leaves: the host lets that use lapse on its own)
                    unreached.append(e)
                    continue
                try:
                    e.stop(wait=True, timeout=90)
                except Exception:  # noqa: BLE001
                    _log(f"letting go of {node.id}/{getattr(e, 'device', None)} (forgetting it):\n{traceback.format_exc()}")
                if getattr(e, "let_go_unreached", False) is True:
                    unreached.append(e)
            return unreached

        def let_go_again(todo) -> list:
            out = []
            for e in todo:
                if self._closing:
                    out.append(e)
                    continue
                try:
                    if not e.let_go_again(timeout=LEAVE_CALL_S):
                        out.append(e)
                except Exception:  # noqa: BLE001
                    _log(f"letting go of {node.id}/{getattr(e, 'device', None)} again:\n{traceback.format_exc()}")
            return out

        def work():
            t0 = time.monotonic()
            todo, engs = list(cards), []
            try:
                todo = leave(cards)
                engs = let_go(engines)
            finally:
                first_round.set()
            for gap in LEAVE_RETRY_S:
                if not todo and not engs:
                    return
                # (a round's calls: LEAVE_CALL_S per card, and an engine's let-go is an agent call - 10 s more)
                need = LEAVE_CALL_S * max(1, len(todo)) + (LEAVE_CALL_S + 10.0) * len(engs)
                if (self._closing_ev.wait(gap) or self._closing
                        or time.monotonic() - t0 + need > LEAVE_RETRY_FOR or self._paired_again(node)):
                    break
                todo = leave(todo) if todo else []
                engs = let_go_again(engs) if engs else []
            if todo:
                _log(f"gave up leaving the line for {', '.join(todo)} on {node.id}: it couldn't be reached")
            if engs:
                _log(f"gave up letting go of {', '.join(str(getattr(e, 'device', '') or '?') for e in engs)} on "
                     f"{node.id}: it couldn't be reached (the host lets that use lapse on its own)")
        t = threading.Thread(target=work, daemon=True, name=f"leave-lines:{node.id}")
        t.first_round = first_round
        with self._lock:
            self._leaving = [x for x in self._leaving if x.is_alive()] + [t]
        t.start()
        return t

    @staticmethod
    def _paired_again(node) -> bool:
        """Is that removed pairing in the list again (the Remove couldn't be saved)? Its places are then that
        pairing's business, not a leftover to leave. Only the same key counts: pairing with that host again gives a
        new key (the host makes each pairing a computer of its own) and keeps the id, and the old key's places are
        nobody's - still left. (A pairing with no key: the same host.)"""
        hid = node.cfg.get("host_id")
        tok = node.cfg.get("token")
        try:
            nodes = list(compute_nodes.load_nodes().values())
        except Exception:  # noqa: BLE001
            return True
        if tok:
            return any(n.kind == "http" and n.cfg.get("token") == tok for n in nodes)
        return any(n.kind == "http" and (n.id == node.id or (hid and n.cfg.get("host_id") == hid)) for n in nodes)

    @_safe(_FAIL)
    def share_facts(self) -> dict:
        """What "Share this computer on my network" opens, for the box that explains it before it's turned on:
        the host server's HTTPS port, the first card-door port (ComfyUI's base port + the host's proxy_offset),
        the discovery port, and this computer's address on the network (None if it can't be told)."""
        port, base, offset = compute_nodes.HOST_PORT, 8188, 1000
        node = self._local_node()
        if node is not None:
            port = int(getattr(self._host_server(node), "port", None) or port)
            home = node.host_home()
            try:
                with open(os.path.join(home, "node.json"), encoding="utf-8") as f:
                    base = int((json.load(f) or {}).get("base_port") or base)
            except (OSError, ValueError, TypeError, AttributeError):
                pass
            try:
                with open(os.path.join(home, "host.json"), encoding="utf-8") as f:
                    offset = int(((json.load(f) or {}).get("settings") or {}).get("proxy_offset") or offset)
            except (OSError, ValueError, TypeError, AttributeError):
                pass
        addr = None
        try:
            import socket
            # (a UDP "connect" sends nothing: it only asks the system which address it would use)
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.connect(("10.254.254.254", 9))
                ip = s.getsockname()[0]
            import ipaddress
            if ipaddress.ip_address(ip).is_private and not ip.startswith("127."):
                addr = ip
        except (OSError, ValueError):
            pass
        return {"ok": True, "port": port, "doors_from": base + offset, "discovery": 47801, "address": addr}

    @_safe(_FAIL)
    def set_share(self, on) -> dict:
        """"Share this computer on my network": this computer's host server listens on the network
        (private networks only) while the Suite is open, so other computers can pair with it."""
        node = self._local_node()
        if node is None:
            msg = "This computer isn't set up as a host (nodes.json)."
            return {"ok": False, "error": msg, "message": msg}
        on = bool(on)
        node.cfg["share_on_network"] = on
        compute_nodes.save_node_field(node.id, "share_on_network", on)
        hs = self._host_server(node)
        restart = on and self._must_stop_first(hs, "0.0.0.0")
        if self._host_busy(node) or restart or not self._share_lock.acquire(blocking=False):
            # A stop of the host server is still under way, or one has to come first (it hands
            # back the engines it held for other computers: up to HOST_STOP_WAIT), or another
            # change is being made: this page call answers now; the rest runs on its own thread
            # and its outcome is pushed to the page (shareDone).
            threading.Thread(target=self._share_later, args=(node, hs), daemon=True).start()
            msg = ("Sharing this computer — it finishes in the background." if on
                   else "Stopping sharing — it finishes in the background.")
            return {"ok": True, "share": on, "pending": True, "message": msg}
        try:
            return self._apply_share(node, hs, on)
        finally:
            self._share_lock.release()

    @staticmethod
    def _must_stop_first(hs, want: str) -> bool:
        """Before this computer's host server answers with `want` (listen address): one this Suite
        started has to be stopped first - it listens the other way, or it ended on its own
        (crashed: the stop's sweep then ends the engines it still held)."""
        if getattr(hs, "proc", None) is None:
            return False
        return not hs.ours() or getattr(hs, "listen", None) != want

    def _host_busy(self, node) -> bool:
        """Is a stop of this computer's host server under way (on another thread)?"""
        with self._lock:
            t = self._host_stopping.get(node.id)
        return t is not None and t.is_alive() and t is not threading.current_thread()

    def _share_later(self, node, hs) -> None:
        """set_share's work once a stop under way has finished (on its own thread; one change at
        a time; the latest click wins). Its outcome goes to the page (shareDone)."""
        with self._share_lock:
            self._host_stopped(node)
            if self._closing:
                return
            on = bool(node.cfg.get("share_on_network"))
            try:
                r = self._apply_share(node, hs, on)
            except Exception:  # noqa: BLE001
                _log(f"changing sharing in the background:\n{traceback.format_exc()}")
                msg = "Couldn't change that."
                r = {"ok": False, "share": self._share_on(), "error": msg, "message": msg}
        self._js("shareDone", r)

    def _apply_share(self, node, hs, on: bool) -> dict:
        """set_share's work (no stop of the host server under way any more)."""
        self._host_stopped(node)             # (a stop asked for just before finishes first)
        with self._lock:
            admin_open = node.id in self._admin_windows
        want = "0.0.0.0" if on else "127.0.0.1"
        if not on and hs.ours() and not (admin_open and getattr(hs, "listen", None) == want):
            # Stopped (and, for the Host settings window, started again answering only this
            # computer) in the background: the server first hands back the engines it held for
            # other computers, which can take a while when one is still starting.
            self._stop_local_host_bg(node, hs, then_share=False if admin_open else None)
        elif on or (hs.ours() and admin_open):
            if self._must_stop_first(hs, want):
                # Started again with the other setting (or after it crashed): stopped properly
                # first (not ended after hosts_ui's short wait) and swept, so no engine it held
                # is left behind.
                self._stop_local_host(node, hs)
            ok, msg = hs.ensure(share=on)
            if not ok:
                if on:
                    node.cfg["share_on_network"] = False
                    compute_nodes.save_node_field(node.id, "share_on_network", False)
                return {"ok": False, "share": self._share_on(), "error": msg, "message": msg}
            if msg not in ("running", "started"):
                # A host server started outside AI Suite keeps its own network setting: its note
                # says so (e.g. it only answers this computer) instead of "This computer is shared".
                return {"ok": True, "share": on, "message": msg, "warn": True}
        elif hs.ours():
            self._stop_local_host_bg(node, hs)
        elif getattr(hs, "proc", None) is not None:
            # One this Suite started that ended on its own (crashed): the stop forgets it and
            # sweeps the engines it still held (nobody's live lease holds them any more); the
            # Host settings window gets one answering only this computer again.
            self._stop_local_host_bg(node, hs, then_share=False if admin_open else None)
        else:
            note = hs.outside_note(False)    # one started outside AI Suite may still be sharing
            if note:
                return {"ok": True, "share": on, "message": note, "warn": True}
        if on:
            msg = ("This computer is shared on your network while AI Suite is open. Other computers pair with "
                   "it using a code from Host settings › Computers. (If Windows asks about Python and networks, "
                   "allow private networks.)")
            self._owner_watch_on()           # the hub's strip (docs 7.2)
        else:
            msg = "This computer is no longer shared on your network."
            self._owner_watch_off()
        return {"ok": True, "share": on, "message": msg}

    @_safe(_FAIL)
    def host_settings(self, node_id=None) -> dict:
        """Open the host's own admin page (cards per service, chat and image models, paired
        computers, settings) in a window. This computer: its host server starts on demand and
        lives only while the Suite does. ssh hosts: started there if it isn't running."""
        node = self._node(node_id)
        if node is None:
            return {"ok": False, "message": "No host is selected."}
        if node.role != "owner" or node.kind == "http":
            return {"ok": False, "message": f"Only the owner of {node.label} can change its settings, on that computer."}
        key = ("admin", node.id)
        with self._lock:
            w = self._admin_windows.get(node.id)
        if w is not None:
            try:
                w.restore()
                w.show()
                return {"ok": True, "already": True}
            except Exception:  # noqa: BLE001 - closed under us
                with self._lock:
                    self._admin_windows.pop(node.id, None)
        with self._lock:
            if key in self._opening:
                return {"ok": True, "already": True}
            self._opening.add(key)
        later = False
        try:
            if self._closing:
                return {"ok": False, "message": "AI Suite is closing."}
            if node.kind == "local" and (self._host_busy(node) or self._share_lock.locked()):
                # This computer's host server is still stopping (it hands back the engines it held
                # for other computers first), or sharing is being changed: the page call answers
                # now and the window opens once that is done (hostSettingsDone tells the page).
                later = True
                threading.Thread(target=self._host_settings_later, args=(node, key), daemon=True).start()
                return {"ok": True, "pending": True,
                        "note": "The host settings open in a moment — this computer's host server is "
                                "finishing a stop first."}
            return self._open_host_settings(node)
        finally:
            if not later:
                with self._lock:
                    self._opening.discard(key)

    def _host_settings_later(self, node, key) -> None:
        """host_settings once a stop of this computer's host server has finished (own thread)."""
        try:
            with self._share_lock:
                self._host_stopped(node)
            r = self._open_host_settings(node)
        except Exception:  # noqa: BLE001
            _log(f"opening the host settings:\n{traceback.format_exc()}")
            r = {"ok": False, "message": "Couldn't open the host settings."}
        finally:
            with self._lock:
                self._opening.discard(key)
        self._js("hostSettingsDone", r)

    def _open_host_settings(self, node) -> dict:
        """Start (or find) the host's server and open its admin page in a window."""
        if self._closing:
            return {"ok": False, "message": "AI Suite is closing."}
        hs = self._host_server(node)
        note = ""
        if node.kind == "local":
            self._host_stopped(node)         # (a stop still under way finishes first)
            ok, msg = hs.ensure(share=self._share_on())
            if not ok:
                return {"ok": False, "message": msg}
            if msg not in ("running", "started"):
                note = msg
            if self._share_on():
                self._owner_watch_on()       # (the strip's long-poll, also after it gave up on a server that died)
        ok, url = hs.admin_url()
        if not ok:
            return {"ok": False, "message": url}
        if self._closing:
            return {"ok": False, "message": "AI Suite is closing."}
        win = webview.create_window(f"Host settings · {node.label}", url, width=1120, height=820,
                                    min_size=(760, 560), background_color="#1f1e1d")
        with self._lock:
            self._admin_windows[node.id] = win
        win.events.closed += lambda: self._admin_closed(node, win)
        return {"ok": True, "note": note}

    def _admin_closed(self, node, win) -> None:
        with self._lock:
            if self._admin_windows.get(node.id) is win:
                self._admin_windows.pop(node.id, None)
            hs = self._host_servers.get(node.id)
        if hs is None or self._closing:
            return
        if node.kind == "local":
            if not self._share_on():         # nothing else needs it: stop it (in the background)
                self._stop_local_host_bg(node, hs)
        else:
            threading.Thread(target=hs.close, daemon=True).start()   # the host keeps its server

    @_safe(_FAIL)
    def node_gpus(self, node_id=None, refresh: bool = False) -> dict:
        """A host's graphics cards as it has configured them (one host call, cached
        briefly — nothing polls). gpus = cards new apps may run on (the picker),
        all_gpus = every card with what the host uses it for, summary = one line of it."""
        node = self._node(node_id)
        if node is None:
            return {"ok": False, "error": f"No host called {node_id!r} is set up.", "gpus": [], "all_gpus": []}
        view = node.devices(refresh=bool(refresh))
        out = {"ok": not view.get("error"), "id": node.id, "label": node.label, "kind": node.kind,
               "device": node.device, "effective": node.effective_device(),
               "default": view.get("default"), "gpus": view.get("gpus") or [],
               "all_gpus": view.get("all_gpus") or [], "error": view.get("error"),
               "summary": compute_nodes.summarize_cards(view), "role": node.role,
               "can_download": bool(node.can_download),
               "engines": [{"device": e.device, "name": e.device_name, "state": e.state}
                           for e in node.engine_objects() if e.state != "stopped"]}
        sc = self._sharing(node)
        if sc is not None:
            # A LAN host that keeps a line for its cards: one look at it (docs 7.3; the long-poll
            # then runs only while this computer has a place in line or a turn there).
            out["share"] = compute_nodes.share_summary(sc.state())
        return out

    @_safe(_FAIL)
    def set_node_device(self, node_id: str, device_id=None) -> dict:
        """Pick the card new apps on this host run on ("" / null = the host's default).
        Only cards the host lets images run on can be picked."""
        node = self._node(node_id)
        if node is None:
            msg = f"No host called {node_id!r} is set up."
            return {"ok": False, "error": msg, "message": msg}
        did = device_id.strip() if isinstance(device_id, str) else None
        if did:
            view = node.devices()
            if view.get("error"):
                return {"ok": False, "error": view["error"], "message": view["error"]}
            if not any(d.get("id") == did for d in view.get("gpus") or []):
                rec = next((d for d in view.get("all_gpus") or [] if d.get("id") == did), None)
                if rec is None:
                    msg = f"That graphics card isn't on {node.label} any more."
                elif not rec.get("usable"):
                    what = "make images" if compute_nodes.chat_usable(rec) else "run AI"
                    msg = f"{rec.get('short') or rec.get('name')} can't {what} on {node.label}" + (
                        f": {rec['why']}" if rec.get("why") else ".")
                else:
                    msg = (f"{node.label} doesn't use {rec.get('short') or rec.get('name')} for images "
                           "— that's set on the host.")
                return {"ok": False, "error": msg, "message": msg}
        node.set_device(did or None)
        eff = node.effective_device()
        # Keep the hub's picker and that host's Visual Builder window in step with each other.
        self._js("deviceChanged", node.id, node.device or "")
        with self._lock:
            w = self._builder_windows.get(node.id)
        if w is not None:
            try:
                w.evaluate_js("window.VBNodeChanged && window.VBNodeChanged()")
            except Exception:  # noqa: BLE001
                pass
        return {"ok": True, "device": node.device_record(eff), "device_pref": node.device}

    @_safe(_FAIL)
    def open_comfy(self, node_id=None, device=None) -> dict:
        """ComfyUI tile: start ComfyUI on the target (or node_id), show the full UI here. device: that
        card instead of the picked one (the hub's "Open ComfyUI" on a turn, "Use the other card")."""
        node = self._node(node_id)
        if node is None:
            return {"ok": False, "message": "No host is set up for that (nodes.json)."}
        dev = device.strip() if isinstance(device, str) and device.strip() else None
        engine = node.engine(dev or node.effective_device())
        key = (node.id, engine.device or "", "comfy")
        if self._show_existing(key):
            return {"ok": True, "already": True}

        def title():
            e = engine.current()
            return f"ComfyUI · {node.label}" + (f" · {e.device_name}" if node.kind == "local" and e.device_name else "")
        return self._open_on_engine(node, engine, key, title, label="ComfyUI",
                                    reopen=lambda d: self.open_comfy(node.id, d))

    def _stop_targets(self, node) -> list:
        """The engines a Stop on this host stops: those a window here shows, those running or
        starting, and those let go of here but still running there for someone else."""
        with self._lock:
            shown = [e.current() for k, e in self._window_engine.items() if k[0] == node.id]
        out = []
        for e in shown + [e.current() for e in node.engine_objects()
                          if e.state in ("running", "starting") or (e.lingering() and node.kind != "http")]:
            if e not in out:
                out.append(e)
        return out

    def _ask_first(self, node, engines, port=None):
        """Before a Stop stops a host's engines for everyone: who else uses them, as a question
        ("Bootleg Claude is using it — stop it for everyone?"), or None when nobody else does (or
        the host can't say). LAN hosts: never asked — a Stop there only lets go of this
        computer's own use. port: a ComfyUI running there with no Engine here (the Mac's)."""
        if node.kind == "http":
            return None
        if port is not None:
            r = node.engines()
            row = next((x for x in r.get("engines") or [] if isinstance(x, dict)
                        and x.get("port") == port and x.get("kind", "comfy") == "comfy"), None)
            users = [u for u in (row or {}).get("users") or [] if isinstance(u, dict) and u.get("live") is not False]
        else:
            # This computer's host server holding an engine only to keep it ready (nobody on the
            # network uses it now) isn't someone using it.
            users, _known = node.others_using(engines, idle_host=lambda ports: self._host_idle(node, ports))
        phrase = compute_nodes.using_phrase(users)
        return f"{phrase[:1].upper()}{phrase[1:]} — stop it for everyone?" if phrase else None

    @_safe(_FAIL)
    def stop_comfy(self, node_id=None, confirmed: bool = False) -> dict:
        """ComfyUI tile's Stop: stop that host's ComfyUI for everyone — close every ComfyUI window
        of it here, stop its engines (also ones still running there for someone else after their
        windows closed), or, on an ssh host, a ComfyUI running there with no window here. When
        someone else uses it, the first press only asks: {"ok": false, "confirm": true,
        "message": "<who> is using it — stop it for everyone?"}; the page asks again with
        confirmed=true."""
        node = self._node(node_id)
        if node is None:
            return {"ok": False, "message": "No host is set up for that."}
        targets = self._stop_targets(node)
        port = compute_nodes.COMFY_BASE_PORT if not targets and node.kind == "ssh" else None
        if not confirmed and (targets or port is not None):
            q = self._ask_first(node, targets, port)
            if q:
                return {"ok": False, "confirm": True, "message": q}
        self._force_stop(node, targets)
        if targets:
            return {"ok": True}
        if port is not None:
            threading.Thread(target=self._stop_port, args=(node, port), daemon=True).start()
        else:
            self._push_engine(node, None, "stopped", "")
        return {"ok": True}

    @_safe(_FAIL)
    def stop_node(self, node_id=None, confirmed: bool = False) -> dict:
        """A Visual Builder card's Stop: close that host's app windows and stop its engines for
        everyone (asking first, as stop_comfy does, when someone else uses them)."""
        node = self._node(node_id)
        if node is None:
            return {"ok": False, "message": f"No host called {node_id!r} is set up."}
        targets = self._stop_targets(node)
        if not confirmed and targets:
            q = self._ask_first(node, targets)
            if q:
                return {"ok": False, "confirm": True, "message": q}
        self._force_stop(node, targets)
        return {"ok": True}

    def _force_stop(self, node, engines) -> None:
        """Close this host's engine windows here and stop `engines` for everyone: an engine a
        window shows is stopped when its last window closes; the rest at once."""
        with self._lock:
            keys = [k for k in self._engine_windows if k[0] == node.id]
            self._force_close.update(keys)
            shown = {id(e.current()) for k, e in self._window_engine.items() if k[0] == node.id}
        self._close_node_windows(node)
        for e in engines:
            if id(e.current()) not in shown:
                threading.Thread(target=self._stop_engine, args=(node, e, True), daemon=True).start()

    @_safe(_FAIL)
    def open_builder(self, node_id=None) -> dict:
        """The Visual Builder tile: the target's (or node_id's) catalog window (one per host)."""
        node = self._node(node_id)
        if node is None:
            return {"ok": False, "message": f"No host called {node_id!r} is set up."}
        with self._lock:
            win = self._builder_windows.get(node.id)
        if win is not None:
            try:
                win.restore()
                win.show()
                try:     # the catalog failed last time (host asleep?): try again (#14)
                    win.evaluate_js("if(!window.CAT && typeof load==='function') load()")
                except Exception:  # noqa: BLE001
                    pass
                return {"ok": True, "already": True}
            except Exception:  # noqa: BLE001 - it was closed under us
                with self._lock:
                    self._builder_windows.pop(node.id, None)
        import visual_builder
        with self._lock:
            if self._static is None:
                self._static = visual_builder.StaticServer()
        win = webview.create_window(
            f"Visual Builder · {node.label}",
            self._static.url("index.html?" + urllib.parse.urlencode({"node": node.id, "label": node.label})),
            js_api=visual_builder.VBApi(self, node), width=1280, height=880, min_size=(860, 600),
            background_color="#1f1e1d")
        with self._lock:
            self._builder_windows[node.id] = win
        _WINDOW_NODES[win.uid] = (self, node)
        win.events.closed += lambda: self._builder_closed(node.id, win)
        return {"ok": True}

    # --- GPU sharing: this computer as a guest of a LAN host (docs 7.3) ----------- #
    def _sharing(self, node):
        """The host's ShareClient when this computer is a guest of a LAN host that keeps a line for
        its cards (its hello lists "sharing"); None otherwise - this computer, ssh hosts, a LAN host's
        own key, hosts from before sharing: everything works as before."""
        if node is None or node.kind != "http" or node.role != "user":
            return None
        try:
            sc = node.share_client()
        except Exception:  # noqa: BLE001
            _log(f"sharing on {node.id}:\n{traceback.format_exc()}")
            return None
        if not sc.available():
            return None
        with self._lock:
            fresh = node.id not in self._share_heard
            if fresh:
                fn = self._share_heard[node.id] = functools.partial(self._on_share, node)
        if fresh:
            sc.watch.listen(fn)
        return sc

    def _on_share(self, node, ev) -> None:
        """The host's long-poll answered (or failed): the hub's lines, the host's Visual Builder
        window, its waiting rooms, and a your-turn alert."""
        if self._closing:
            return
        with self._lock:
            waits = [w for w in self._waits.values() if w.node is node]
        if "view" in ev:
            summ = compute_nodes.share_summary(ev["view"])
            self._js("shareState", node.id, summ)
            self._push_builder(node, "VBShare", summ)
            for w in waits:
                w.update(summ)
            self._turn_alerts(node, summ, waits)
            return
        host = (node.share_client().watch.last or {}).get("host") or node.label
        if ev.get("gone"):
            text = str(ev.get("error") or "")
        else:
            text = f"Lost touch with {host} — still trying." if ev.get("lost") else ""
        if ev.get("stopped"):
            # Failing for SHARE_GONE_S: the host stopped sharing (its closing notice, or "<host> stopped
            # sharing."). The long-poll has ended; the lines show that instead of a stale place.
            with self._lock:
                self._share_ready.pop(node.id, None)
                self._share_offered.pop(node.id, None)
            self._js("shareState", node.id, {"error": text, "gone": True})
            self._push_builder(node, "VBShare", {"gone": True, "error": text})
            for w in waits:
                w.host_gone(text, stopped=True)
            return
        if ev.get("gone") or ev.get("lost"):
            self._js("shareLost", node.id, text)
            for w in waits:
                # (gone: the host refused this computer - unpaired - and the long-poll has ended: nothing will
                # update the room any more, so it isn't in line there - it says why, as when sharing stopped)
                if ev.get("gone"):
                    w.host_gone(text)
                else:
                    w.lost_touch(text)

    def _push_builder(self, node, fn: str, arg) -> None:
        with self._lock:
            w = self._builder_windows.get(node.id)
        if w is None:
            return

        def go():
            try:
                w.evaluate_js(f"window.{fn} && window.{fn}({json.dumps(arg)})")
            except Exception:  # noqa: BLE001 - closed, or still loading
                pass
        threading.Thread(target=go, daemon=True).start()

    def _turn_alerts(self, node, summ, waits) -> None:
        """A card just became this computer's (docs 7.7 "your turn"): a waiting room for it opens its
        app by itself; otherwise a window of ours already on that card flashes (the host's overlay in
        it chimes), else the hub chimes and flashes. Never window.show() or the focus. Not for the first
        look at a host, nor for a turn this computer's own action on that card gave it (Reserve or Open on
        a free card) - a turn that comes from someone else's action still is news, also while an action of
        ours on the other card is under way. A turn counts from "ready" on, or from "active" when a saved
        picture started it before any look saw it ready.
        A window here (not a waiting room) on a card whose engine was seen gone (stopped for Gaming, or it
        crashed): on this computer's next turn there ComfyUI is started again if it isn't running, once per
        turn, and the window loads it (docs 8.13; the host may start it too) - also when the turn's first
        view already shows the engine back up."""
        cards = [c for c in summ.get("cards") or [] if isinstance(c, dict) and c.get("id")]
        ready = {c["id"] for c in cards
                 if (c.get("mine") or {}).get("turn") and c["mine"].get("state") in ("ready", "active")}
        offered = {c["id"] for c in cards if (c.get("mine") or {}).get("turn") and c["mine"].get("state") == "ready"}
        with self._lock:
            before = self._share_ready.get(node.id)
            was_offered = self._share_offered.get(node.id) or set()
            self._share_ready[node.id] = ready
            self._share_offered[node.id] = offered
            own = dict(self._share_own.get(node.id) or {})
            wins: dict = {}
            for k, w in self._engine_windows.items():
                if k[0] == node.id and k not in self._waits and w is not None:
                    wins.setdefault(k[1], []).append(w)
            for c in cards:
                k = (node.id, c["id"])
                if not wins.get(c["id"]):
                    self._seen_down.discard(k)
                    self._reloaded.discard(k)
                    continue
                if c.get("running"):
                    self._reloaded.discard(k)
                down = c.get("engine_known") and not c.get("running") and k not in self._reloaded
                if down or c.get("state") == "gaming":
                    self._seen_down.add(k)
            # (a ready turn: started if need be; an active one only once the engine is back - its own start
            # is the host's then)
            again = [c for c in cards if c["id"] in ready and (node.id, c["id"]) in self._seen_down
                     and (c["mine"].get("state") == "ready" or c.get("running"))]
        for c in again:
            self._restart_for_turn(node, c["id"], c)
        if before is None:
            return
        rooms = {w.card for w in waits}
        # (also a turn that was running here and is offered again, to start within its show-up time: the host restarted
        # mid-turn and the card waits for this computer - or a hand-back whose turn ended and came back between two looks)
        for cid in (ready - before) | ((offered - was_offered) & before):
            if cid in rooms or own.get("") or own.get(cid):
                continue
            card = next((c for c in cards if c["id"] == cid), {})
            # (no countdown in a toast - it would be stale while it shows, and the hub's line counts down live; the
            # host may start its picture engine first, and the show-up time waits for that)
            text = f"It's your turn on the {card.get('name') or cid}!" + (
                " Starting its picture engine…" if (card.get("mine") or {}).get("starting") else "")
            open_here = wins.get(cid) or []
            if not open_here:
                self._hub_chime()
            self._js("shareYourTurn", node.id, cid, text, not open_here)
            for w in open_here or [self._window]:
                _flash(w)

    def _hub_chime(self) -> None:
        """The hub's "your turn" chime: its page's WebAudio, or the system's notification sound when that
        can't play (no sound device, audio not allowed yet). Never brings the window forward."""
        played = None
        w = self._window
        if w is not None and not self._closing:
            try:
                played = w.evaluate_js("window.chime ? window.chime() : false")
            except Exception:  # noqa: BLE001
                played = None
        if played is not True:
            _chime_fallback()

    def _restart_for_turn(self, node, cid, card) -> None:
        """It's this computer's turn on a card a window here shows, and the host's engine for it went away
        (Gaming stopped it, or it crashed): start it if it isn't running, once for this turn, then load it
        again in those windows (a Visual Builder app is injected again once its page has loaded)."""
        mine = card.get("mine") or {}
        turn = mine.get("ready_by") or mine.get("started")
        k = (node.id, cid)
        with self._lock:
            if self._closing or k in self._restarting or (turn is not None and self._turn_starts.get(k) == turn):
                return
            self._turn_starts[k] = turn
            self._seen_down.discard(k)
            wins = [(key, w, self._window_engine.get(key)) for key, w in self._engine_windows.items()
                    if key[0] == node.id and key[1] == cid and key not in self._waits]
            wins = [x for x in wins if x[2] is not None]
            if not wins:
                return
            engine = wins[0][2].current()
            self._claim(engine, +1)
            self._restarting.add(k)          # (one at a time: what the views say meanwhile is about this one)

        def job():
            try:
                self._turn_restart(node, engine, wins)
            finally:
                with self._lock:
                    self._restarting.discard(k)
        threading.Thread(target=job, daemon=True).start()

    def _turn_restart(self, node, engine, wins) -> None:
        try:
            ok, msg = self._ensure_engine(node, engine)
        except Exception:  # noqa: BLE001
            _log(f"starting ComfyUI again for this computer's turn:\n{traceback.format_exc()}")
            ok, msg = False, "Something went wrong starting ComfyUI."
        finally:
            with self._lock:
                self._claim(engine, -1)
        real = engine.current()
        if not ok:
            _log(f"starting ComfyUI again for this computer's turn on {node.id}/{real.device}: {msg}")
            return
        loaded = 0
        for key, win, _e in wins:
            with self._lock:
                alive = self._engine_windows.get(key) is win and not self._closing
                if alive:
                    self._window_engine[key] = real
            if alive:
                try:
                    win.load_url(real.open_url or real.url)
                    loaded += 1
                except Exception:  # noqa: BLE001 - closed meanwhile
                    pass
        with self._lock:                     # (loaded again: what the views said meanwhile is old news)
            for key, _w, _e in wins:
                self._seen_down.discard((key[0], key[1]))
                if loaded:
                    self._reloaded.add((key[0], key[1]))
        if not loaded and not self._closing:
            threading.Thread(target=self._stop_engine, args=(node, real), daemon=True).start()

    @_safe({"ok": False, "share": None, "message": "Couldn't look at the line just now."})
    def share_state(self, node_id=None) -> dict:
        """One look at a LAN host's line for its cards (the hub's lines; {share: None} for hosts
        without one)."""
        node = self._node(node_id)
        sc = self._sharing(node)
        if sc is None:
            return {"ok": True, "share": None}
        r = sc.state()
        if r.get("error"):
            return {"ok": False, "share": None, "message": str(r["error"])}
        return {"ok": True, "share": compute_nodes.share_summary(r)}

    def _share_act(self, node_id, card, what) -> dict:
        node = self._node(node_id)
        sc = self._sharing(node)
        if sc is None:
            msg = "That host doesn't keep a line for its cards."
            return {"ok": False, "message": msg, "error": msg}
        self._own(node.id, +1, card)
        try:
            r = what(sc)
        finally:
            self._own(node.id, -1, card)
        last = sc.watch.last
        share = compute_nodes.share_summary(last) if last is not None else None
        if r.get("error"):
            return {"ok": False, "message": str(r["error"]), "error": str(r["error"]), "share": share}
        return {"ok": True, "share": share, "position": r.get("position")}

    def _own(self, node_id, delta: int, card=None) -> None:
        """Count this computer's own line actions in flight on a host's card (card None / "": any card
        there) - a turn their answer shows on that card is no news."""
        cid = str(card or "")
        with self._lock:
            per = self._share_own.setdefault(node_id, {})
            n = per.get(cid, 0) + delta
            if n > 0:
                per[cid] = n
            else:
                per.pop(cid, None)
            if not per:
                self._share_own.pop(node_id, None)

    @_safe(_FAIL)
    def share_join(self, node_id, card) -> dict:
        """Reserve this card: get in line for it (docs 7.3)."""
        return self._share_act(node_id, card, lambda sc: sc.join(str(card or "")))

    @_safe(_FAIL)
    def share_leave(self, node_id, card) -> dict:
        """Leave the line for that card (a waiting room for it then says so)."""
        return self._share_act(node_id, card, lambda sc: sc.leave(card=str(card or "")))

    @_safe(_FAIL)
    def share_done(self, node_id, card) -> dict:
        """I'm done: end this computer's turn on that card now."""
        return self._share_act(node_id, card, lambda sc: sc.done(str(card or "")))

    @_safe(_FAIL)
    def share_let_next(self, node_id, card) -> dict:
        """Let the next person go first (swap places with the one behind)."""
        return self._share_act(node_id, card, lambda sc: sc.let_next_go(card=str(card or "")))

    # --- GPU sharing: the owner's hub strip (docs 7.2) --------------------------------- #
    def _owner_call(self, method: str, path: str, body=None, timeout: float = 20.0) -> dict:
        """One request to this computer's own host server with the owner key, on loopback."""
        node = self._local_node()
        with self._lock:
            hs = self._host_servers.get(node.id) if node is not None else None
        if hs is None:
            return {"error": "This computer's host server isn't running."}
        tok = getattr(hs, "token", None)     # (known once it started: no wait on its lock during a stop)
        if not tok:
            ok, tok = hs.admin_token()
            if not ok:
                return {"error": str(tok)}
        return compute_nodes.HttpTransport(hs.base, tok, label="this computer's host server").call(
            method, path, body, timeout=timeout)

    def _owner_fetch(self, since, wait) -> dict:
        q = {"wait": int(wait)}
        if since is not None:
            q["since"] = int(since)
        return self._owner_call("GET", "/v1/share/state?" + urllib.parse.urlencode(q), timeout=float(wait) + 20)

    def _owner_watch_on(self) -> None:
        """The owner's long-poll (wait=50, loopback): only while this computer is shared."""
        with self._lock:
            w = self._owner_watch
            if w is None:
                w = self._owner_watch = compute_nodes.ShareWatch(
                    self._owner_fetch, lambda _v: self._share_on() and not self._closing,
                    "this computer's host server", compute_nodes.SHARE_OWNER_WAIT_S)
                w.listen(self._on_owner_share)
        w.ensure()

    def _owner_watch_off(self) -> None:
        with self._lock:
            w = self._owner_watch
        if w is not None:
            w.stop()
        self._js("ownerShareState", None)

    def _on_owner_share(self, ev) -> None:
        if self._closing:
            return
        if "view" in ev:
            self._js("ownerShareState", self._owner_strip(ev["view"], self._guard()))
        elif ev.get("stopped"):
            # Failing for SHARE_GONE_S: the strip says so (it doesn't vanish) and comes back with the next
            # answer - its Check again, the hub's next look, or the host server started again from here.
            self._js("ownerShareLost", "Lost touch with this computer's host server.", True)
        elif ev.get("gone"):
            self._js("ownerShareState", None)            # (a host server without a line: no strip)
        else:
            self._js("ownerShareLost", "Lost touch with this computer's host server — still trying."
                     if ev.get("lost") else "", False)

    def _owner_strip(self, view, guard) -> dict:
        """share_owner_summary for this computer's strip, each card also saying whether one of AI Suite's own windows
        here is on it (suite_window). "Close it" on a notice about the owner's own window holding a card's broken
        engine (offline_window) closes those windows, so it is offered only while there is one; the host's owner_window
        counts any program of his, also one outside AI Suite (the notice then says to close it there)."""
        out = compute_nodes.share_owner_summary(view, guard)
        for c in out.get("cards") or []:
            wins = self._owner_windows_on(str(c.get("id") or ""))
            with self._lock:                 # (one Close it already closing - _cold - isn't there any more)
                c["suite_window"] = any(k not in self._cold for k, _w in wins)
        return out

    def _guard(self):
        """Does this computer's host server tell games apart by itself (its game_guard option is built)? As
        last asked (None: not known)."""
        g = self._game_guard
        return g[1] if g else None

    def _ask_guard(self):
        """_guard, asked again when the strip loads (at most every 10 minutes): one look at its settings."""
        g = self._game_guard
        if g is not None and time.time() - g[0] < 600:
            return g[1]
        r = self._owner_call("GET", "/v1/share/settings", timeout=10)
        found = None
        for grp in r.get("schema") if isinstance(r.get("schema"), list) else []:
            items = grp.get("items") if isinstance(grp, dict) else None
            for it in items if isinstance(items, list) else []:
                if isinstance(it, dict) and it.get("key") == "game_guard":
                    found = it.get("active") is not False
        if r.get("error") or found is None:
            return g[1] if g else None
        self._game_guard = (time.time(), found)
        return found

    @_safe({"ok": False, "share": None})
    def owner_share(self) -> dict:
        """The owner's strip: one look at this computer's own line and turns (and its long-poll,
        while this computer is shared). {share: None} when it isn't shared."""
        if not self._share_on():
            return {"ok": True, "share": None}
        r = self._owner_fetch(None, 0)
        if r.get("error"):
            if r.get("status") in (401, 403, 404):
                return {"ok": True, "share": None}          # (an older host server: no line)
            return {"ok": False, "share": None, "message": str(r["error"])}
        self._owner_watch_on()
        with self._lock:
            w = self._owner_watch
        if w is not None:
            w.feed(r)
        return {"ok": True, "share": self._owner_strip(r, self._ask_guard())}

    @_safe(_FAIL)
    def owner_act(self, card, action, minutes=None) -> dict:
        """The strip's buttons: Use it now / Gaming / Give it back (Done gaming) / Pause / Resume on one card
        or "all" (POST /v1/share/owner on loopback with the owner key), and Check again on a card that isn't
        working (/v1/share/check-again). Gaming and Pause: until Done gaming / Resume, or for `minutes` ("For 2
        hours", "For 1 hour"). After Gaming, when the owner's own ComfyUI is open on that card: ask_close
        ("Close your ComfyUI on this card too?" - only ever closed on that click, docs 4.8 step 5)."""
        if action not in ("use_now", "gaming", "give_back", "pause", "resume", "check_again"):
            msg = "Unknown action."
            return {"ok": False, "message": msg, "error": msg}
        card = str(card or "")
        if action in ("pause", "resume") and not card:
            card = "all"
        mins = None
        if action in ("gaming", "pause"):
            try:
                mins = int(minutes) if minutes not in (None, "", False) else None
            except (TypeError, ValueError):
                mins = None
            if mins is not None and not 1 <= mins <= 24 * 60:
                mins = None
        if action == "check_again":
            r = self._owner_call("POST", "/v1/share/check-again", {"card": card}, timeout=30)
        else:
            body = {"card": card, "action": action}
            if action == "use_now":
                body.update(how="after_job", until="manual")
            elif action in ("gaming", "pause") and mins:
                body.update(until="minutes", minutes=mins)
            elif action in ("gaming", "pause"):
                body.update(until="manual")
            r = self._owner_call("POST", "/v1/share/owner", body, timeout=30)
        if r.get("error"):
            return {"ok": False, "message": str(r["error"]), "error": str(r["error"])}
        with self._lock:
            w = self._owner_watch
        # The card's name from a fresh look (the long-poll may not have seen the host's cards yet).
        v = self._owner_fetch(None, 0)
        view = v if not v.get("error") else ((w.last if w is not None else None) or {})
        name, row = card, {}
        for c in view.get("cards") or []:
            if isinstance(c, dict) and c.get("id") == card:
                name, row = c.get("name") or card, c
        affected = "; ".join(f"{a.get('name')}: {a.get('what')}" for a in r.get("affected") or []
                             if isinstance(a, dict) and a.get("name"))
        span = ""
        if mins:
            span = (f"{mins // 60} hour{'s' if mins // 60 != 1 else ''}" if mins % 60 == 0 else f"{mins} minutes")
        ok = True
        if action == "use_now":
            msg = f"The {name} is yours" + (f" once {r['waiting_for']} finishes" if r.get("waiting_for") else "") + "."
        elif action == "gaming" and mins:
            msg = f"Gaming on the {name} for {span} — nothing of anyone else's runs on it until then."
        elif action == "gaming":
            msg = f"Gaming on the {name} — nothing of anyone else's runs on it until you're done."
        elif action == "pause":
            msg = ("Sharing is paused" if card == "all" else f"Sharing on the {name} is paused") + (
                f" for {span}" if mins else "") + " — nobody new starts; turns already running finish."
        elif action == "resume":
            msg = "Sharing is on again." if card == "all" else f"The {name} is shared again."
        elif action == "check_again":
            ok = r.get("state") not in (None, "error")
            msg = f"The {name} works again." if ok else f"The {name} still isn't working."
        else:
            msg = f"The {name} is shared again."
        if affected:
            msg += f" {affected}."
        out = {"ok": ok, "message": msg, "share": None}
        if not ok:
            out["error"] = msg
        if not v.get("error"):
            if w is not None:
                w.feed(v)
            out["share"] = self._owner_strip(v, self._guard())
        if action == "gaming":
            here = self._owner_windows_on(card)
            if here:
                out["ask_close"] = {"card": card, "text": "Close your ComfyUI on this card too?",
                                    "windows": len(here)}
            elif row.get("owner_window"):
                out["message"] += (f" Your own ComfyUI is still open on the {name} outside AI Suite — close it "
                                   "there to free the card's memory.")
        return out

    def _owner_windows_on(self, card) -> list:
        """[(key, window)] of this Suite's own ComfyUI / app windows on this computer's card `card`."""
        node = self._local_node()
        if node is None or not card:
            return []
        with self._lock:
            out = []
            for k, w in self._engine_windows.items():
                if k[0] != node.id or k in self._waits:
                    continue
                e = self._window_engine.get(k)
                if k[1] == card or (e is not None and e.current().device == card):
                    out.append((k, w))
            return out

    @_safe(_FAIL)
    def owner_close_windows(self, card) -> dict:
        """The owner's yes to "Close your ComfyUI on this card too?" (Gaming, docs 4.8 step 5): this
        Suite's own windows on that card close, and its engine is let go of at once (no keep-ready), so
        the game gets the memory. Never done without that click."""
        wins = self._owner_windows_on(str(card or ""))
        if not wins:
            msg = "AI Suite has no ComfyUI window open on that card."
            return {"ok": False, "message": msg, "error": msg}
        with self._lock:
            self._cold.update(k for k, _w in wins)
        for _k, w in wins:
            try:
                w.destroy()
            except Exception:  # noqa: BLE001
                pass
        n = len(wins)
        return {"ok": True, "message": "Closed your ComfyUI window on it." if n == 1
                else f"Closed your {n} ComfyUI windows on it."}

    # --- engine windows (ComfyUI tile + Visual Builder apps) ------------------- #
    def _builder_closed(self, node_id, win) -> None:
        with self._lock:
            if self._builder_windows.get(node_id) is win:
                self._builder_windows.pop(node_id, None)
        _WINDOW_NODES.pop(win.uid, None)

    def _show_existing(self, key) -> bool:
        with self._lock:
            w = self._engine_windows.get(key)
        if w is None:
            return False
        try:
            w.restore()
            w.show()
            return True
        except Exception:  # noqa: BLE001 - it was closed under us
            with self._lock:
                if self._engine_windows.get(key) is w:
                    self._engine_windows.pop(key, None)
                    self._window_engine.pop(key, None)
            return False

    def _engine_in_use(self, engine, but=None) -> bool:
        """Does a window show this engine, or is one being opened on it? Compared
        through current(): an Engine that handed its card over to the card's own
        Engine (compute_nodes.Engine) counts as that one. but: a window key that doesn't
        count (a waiting room letting go of what it started for a turn that went) - or a
        set of them (that room and the other rooms here for the same card that aren't in
        line any more either: _Waiting._not_using)."""
        engine = engine.current()
        skip = but if isinstance(but, (set, frozenset)) else {but}
        with self._lock:
            return (any(n > 0 and e.current() is engine for e, n in self._claims.values())
                    or any(e.current() is engine for k, e in self._window_engine.items() if k not in skip))

    def _claim(self, engine, delta: int) -> None:
        """Count an open in flight on an engine (call with self._lock held)."""
        e, n = self._claims.get(id(engine), (engine, 0))
        n += delta
        if n > 0:
            self._claims[id(engine)] = [e, n]
        else:
            self._claims.pop(id(engine), None)

    def _close_node_windows(self, node) -> bool:
        with self._lock:
            wins = [w for k, w in self._engine_windows.items() if k[0] == node.id]
        for w in wins:
            try:
                w.destroy()
            except Exception:  # noqa: BLE001
                pass
        return bool(wins)

    def _ensure_engine(self, node, engine, label: str | None = None):
        """The engine running on its host and reachable here. (ok, message). label: how the
        host's list of who uses the engine names this use (the window's app)."""
        ssh = node.kind == "ssh"
        if node.kind == "local":
            self._cleanup_done.wait(90)      # never race the start-up orphan clean-up
        elif ssh:
            # ... nor the start-up let-go of a crashed session's leases there (it would let go of
            # the lease this open takes under the same name). No time limit: that thread always
            # finishes (its host calls have their own), and going ahead early would lose this
            # open's lease to it. When it couldn't reach the host, it is tried again first.
            self._named_cleanup.wait()
            self._named_enter(node)
        try:
            if self._closing:
                return False, "AI Suite is closing."
            if engine.state != "running":
                self._push_engine(node, engine, "starting", f"Starting ComfyUI on {self._where(node, engine)}…")
            first = engine
            ok, msg = engine.ensure(timeout=330, label=label)
            engine = engine.current()            # the card's own Engine, if this one handed over
            if ok and self._closing:             # finished starting after the Suite began closing (#11)
                engine.stop(wait=True, timeout=90)
                return False, "AI Suite is closing."
            sw = None if ok else (first.share_wait or engine.share_wait)
            # A LAN host's 409 with "sharing" is a place in line, not a failure: the tile says so.
            self._push_engine(node, engine, "running" if ok else "stopped",
                              "" if ok else self._share_wait_note(node, engine, sw) if sw else msg)
            return ok, msg
        finally:
            if ssh:
                with self._named_lock:
                    left = self._named_opens.get(node.id, 1) - 1
                    if left > 0:
                        self._named_opens[node.id] = left
                    else:
                        self._named_opens.pop(node.id, None)

    def _share_wait_note(self, node, engine, sw) -> str:
        """The tile's line while this computer waits in a LAN host's line (its engine-start said 409)."""
        cid = (sw or {}).get("card") or engine.device
        name = self._card_name(node, engine, cid)
        where = f"the {name}" if name and name != cid else "the card"   # (no view of the line yet: no raw id)
        pos = (sw or {}).get("position")
        if isinstance(pos, int) and pos > 0:
            return f"You're {compute_nodes.ordinal(pos)} in line for {where} — it opens by itself when it's your turn."
        return f"Waiting for {where} — it opens by itself when it's your turn."

    def _named_enter(self, node) -> None:
        """Before an open on an ssh host: if the start-up let-go of this computer's old leases
        there failed (the host couldn't be reached), try it again now — but only while this
        session holds nothing there and no other open is under way (the let-go goes by name, so
        it would take this session's own leases too). Then count this open as under way."""
        with self._named_lock:
            if (node.id in self._named_pending and not self._closing and not self._named_opens.get(node.id)
                    and not any(e.lease or e.state != "stopped" for e in node.engine_objects())):
                try:
                    r = node.release_named_leases()
                except Exception as e:  # noqa: BLE001
                    r = {"error": f"{type(e).__name__}: {e}"}
                if r.get("error"):
                    _log(f"let-go of old leases on {node.id} (again): {r['error']}")
                else:
                    self._named_pending.discard(node.id)
            self._named_opens[node.id] = self._named_opens.get(node.id, 0) + 1

    def _share_plan(self, sc, engine, app, needs_app: bool) -> dict:
        """Before opening on a LAN host that keeps a line (docs 7.4): join it first. {} = open as today
        (this computer's turn, a free card, "counts as me", or no say from the host); {"look": True}
        = open now while waiting (the engine runs and the host lets waiting people set a picture up:
        its overlay shows the place, Run saves the picture); {"wait": True} = the waiting room;
        {"error"} = the host said no (blocked, line full). needs_app: the window needs ComfyUI's own
        page (a Visual Builder app), not the host's waiting page."""
        card = engine.device
        if not card:
            return {}                        # (the host picks the card: its engine-start judges it)
        self._own(sc.node.id, +1, card)      # (a turn this join gives at once is no news)
        try:
            r = sc.join(card, app)
        finally:
            self._own(sc.node.id, -1, card)
        if r.get("error"):
            if r.get("status") in (403, 409, 429):
                return {"error": str(r["error"])}
            _log(f"joining the line for {card} on {sc.node.id}: {r.get('status')} {r['error']}")
            return {}
        tk = r.get("ticket") if isinstance(r.get("ticket"), dict) else None
        if tk is None or r.get("state") in ("active", "ready"):
            return {}
        info = {"ticket": tk.get("id"), "card": card, "state": r.get("state"), "position": r.get("position"),
                "eta": r.get("eta")}
        return self._look_or_wait(sc, info, bool(r.get("engine_running")))

    def _look_or_wait(self, sc, info, running: bool) -> dict:
        """A place in line (info) on a card: open now to look - only where waiting people may set a picture
        up (get_ready: Run saves it for the turn), the engine runs, and the card isn't one the owner is gaming
        on, paused or not working (its engine may still be stopping: the line's fresh view says so) - or the
        waiting room."""
        fresh = next((c for c in (sc.watch.last or {}).get("cards") or []
                      if isinstance(c, dict) and c.get("id") == info.get("card")), None) or {}
        held = fresh.get("state") in ("gaming", "paused", "error")
        if running and not held and sc.get_ready():
            return dict(info, look=True)
        return dict(info, wait=True)

    def _sharing_from_start(self, node, engine):
        """The open went ahead without knowing the host keeps a line (its hello didn't answer just then),
        and its engine-start answered with one ("sharing": a place in line, or 409 to wait): its ShareClient,
        listened to as _sharing does; None otherwise."""
        if node is None or node.kind != "http" or node.role != "user":
            return None
        e = engine.current()
        if not (engine.share_wait or e.share_wait or engine.share_brief or e.share_brief):
            return None
        try:
            sc = node.share_client()
        except Exception:  # noqa: BLE001
            _log(f"sharing on {node.id}:\n{traceback.format_exc()}")
            return None
        with self._lock:
            fresh = node.id not in self._share_heard
            if fresh:
                fn = self._share_heard[node.id] = functools.partial(self._on_share, node)
        if fresh:
            sc.watch.listen(fn)
        return sc

    def _plan_from_start(self, sc, engine) -> dict:
        """_share_plan's answer from an engine-start that found someone else's turn ({} when it is this
        computer's): one look at the line, then look or wait."""
        e = engine.current()
        brief = e.share_brief or engine.share_brief
        if not isinstance(brief, dict):
            return {}
        # (The line as it is now; its long-poll starts while a place or a turn is at stake - also this computer's
        # own turn on a free card, so the hub hears of it and a Gaming / Done gaming reloads the window.)
        sc.state()
        if brief.get("state") in (None, "active", "ready"):
            return {}
        info = {"ticket": brief.get("ticket"), "card": brief.get("card") or e.device, "state": brief.get("state"),
                "position": brief.get("position"), "eta": brief.get("eta")}
        return self._look_or_wait(sc, info, True)

    def _open_on_engine(self, node, engine, key, title_fn, on_loaded=None, label: str | None = None,
                        app: str | None = None, reopen=None) -> dict:
        """Open a window on a host's engine for this card. app: the app's name for a host's line;
        reopen(device): the same open on another card (a waiting room's "Use the other card")."""
        with self._lock:
            if key in self._opening:
                return {"ok": True, "already": True}
            self._opening.add(key)
            self._claim(engine, +1)
        keys, claimed = [key], engine
        opened = False
        fail = None
        try:
            if self._show_existing(key):     # another click opened it meanwhile
                opened = True
                return {"ok": True, "already": True}
            # A LAN host that keeps a line for its cards (docs 7.4): the line comes first.
            sc = self._sharing(node)
            plan = self._share_plan(sc, engine, app, on_loaded is not None) if sc is not None else {}
            if plan.get("error"):
                fail = plan["error"]
                return {"ok": False, "message": fail}
            if plan.get("wait"):
                r = self._open_waiting(node, sc, engine, key, plan, title_fn, on_loaded, label, app, reopen)
                opened = True
                return r
            ok, msg = self._ensure_engine(node, engine, label)
            real = engine.current()
            if real is not engine:
                # Opened without knowing the card (the host couldn't say which is its
                # default just then); the host's answer named a card that already has
                # an Engine here. Use that one, so both windows count against it.
                key = (key[0], real.device or "", key[2])
                with self._lock:
                    self._claim(real, +1)
                    self._claim(claimed, -1)
                    claimed, engine = real, real
                    busy = key in self._opening
                    if not busy:
                        self._opening.add(key)
                        keys.append(key)
                if busy or self._show_existing(key):   # this app is open (or opening) on it already
                    opened = True
                    return {"ok": True, "already": True}
            if sc is None:
                # The host's hello didn't answer just before (one dropped reply), but its engine-start said it
                # keeps a line for its cards: the line works as it would have (docs 7.4).
                sc = self._sharing_from_start(node, engine)
            if sc is not None and ok and not plan:
                # (No word from a join - none was asked, or its answer got lost: the engine-start's word on
                # this computer's place decides, as the join's would have.)
                plan = self._plan_from_start(sc, engine)
                if plan.get("wait"):
                    # (The use that start took isn't let go of here: a let-go is also Leave the line on that
                    # host. Nothing reaches the engine from the room, so the host lets it lapse by itself;
                    # the room's turn uses it, and closing the room lets go of it with the place.)
                    r = self._open_waiting(node, sc, engine.current(), key, plan, title_fn, on_loaded, label,
                                           app, reopen)
                    opened = True
                    if r.get("message"):
                        self._push_engine(node, engine.current(), "stopped", r["message"])
                    return r
            if not ok:
                sw = engine.share_wait or engine.current().share_wait
                if sw and sc is not None:
                    # engine-start answered 409 with "sharing": a place in line, not an error.
                    info = dict(sw, card=sw.get("card") or engine.current().device, wait=True)
                    r = self._open_waiting(node, sc, engine.current(), key, info, title_fn, on_loaded, label,
                                           app, reopen)
                    opened = True
                    if r.get("message"):     # (the tile says what the room says, never the 409's words)
                        self._push_engine(node, engine.current(), "stopped", r["message"])
                    return r
                fail = msg
                return {"ok": False, "message": msg}
            self._open_engine_window(node, engine, key, title_fn(), on_loaded)
            opened = True
            if plan.get("look"):
                card = self._card_name(node, engine, plan.get("card"))
                return {"ok": True, "looking": True,
                        "message": f"Opened — you're {compute_nodes.ordinal(plan.get('position') or 1)} in line "
                                   f"for the {card}. Pictures you run now are saved and start by themselves "
                                   "on your turn."}
            return {"ok": True}
        finally:
            with self._lock:
                for k in keys:
                    self._opening.discard(k)
                self._claim(claimed, -1)
            engine = engine.current()
            if not opened and not self._closing and (engine.state == "running" or engine.started_here
                                                     or engine.lease):
                # Started but no window came of it (or it came up on the host but this
                # computer couldn't reach it): don't leave it running for nothing.
                threading.Thread(target=self._stop_engine, args=(node, engine),
                                 kwargs={"note": fail}, daemon=True).start()

    def _open_engine_window(self, node, engine, key, title: str, on_loaded=None):
        # open_url: on a LAN host, the engine proxy's key hand-over address (it sets the key as a
        # cookie and redirects to ComfyUI); elsewhere just the engine's address.
        win = webview.create_window(
            title, engine.open_url or engine.url, width=1440, height=920, min_size=(900, 600),
            background_color="#202020")
        with self._lock:
            self._engine_windows[key] = win
            self._window_engine[key] = engine
            self._force_close.discard(key)   # a Stop's mark on an earlier window with this key
        _WINDOW_NODES[win.uid] = (self, node)
        win.events.closed += lambda: self._engine_window_closed(key, win)
        if on_loaded is not None:
            win.events.loaded += lambda: threading.Thread(
                target=on_loaded, args=(win,), daemon=True).start()
        self._note_once(win, engine)
        return win

    def _note_once(self, win, engine) -> None:
        """The host server's word on sharing this card (e.g. "Sara has the RTX 5070 Ti; your pictures
        go first." - the answer to the agent's poke), shown once as a toast when the window loads.
        (Taken, so a later window on the same engine, with no new start, doesn't repeat it.)"""
        note, engine.sharing_note = engine.sharing_note, None
        if note:
            shown = []

            def tell():
                if not shown:
                    shown.append(True)
                    threading.Thread(target=self._toast, args=(win, note), daemon=True).start()
            win.events.loaded += tell

    def _card_name(self, node, engine, card=None) -> str:
        """A card's short name ("RTX 5070 Ti") from the host's last view of it."""
        cid = card or engine.device
        try:
            for c in ((node.share_client().watch.last or {}).get("cards") or []) if node.kind == "http" else []:
                if isinstance(c, dict) and c.get("id") == cid and c.get("name"):
                    return str(c["name"])
        except Exception:  # noqa: BLE001
            pass
        rec = node.device_record(cid) if cid and node._view else None
        return engine.device_name or compute_nodes.short_gpu_name((rec or {}).get("name")) or str(cid or "card")

    def _open_waiting(self, node, sc, engine, key, info, title_fn, on_loaded, label, app, reopen) -> dict:
        """The waiting room (docs 7.4): the window opens on vb_ui/wait.html (js_api WaitApi) and is
        registered as this key's window, so its card's engine counts as in use here; it turns into the
        app by itself on this computer's turn. Nothing is started meanwhile, and the open's own slot
        and claim are given back by the caller."""
        import visual_builder
        with self._lock:
            if self._static is None:
                self._static = visual_builder.StaticServer()
        w = _Waiting(self, node, sc, engine, key, info, title_fn, on_loaded, label, app, reopen)
        q = urllib.parse.urlencode({"host": node.label, "card": w.card_name(), "app": w.app_title,
                                    "kind": w.kind})
        win = webview.create_window(w.window_title(), self._static.url("wait.html?" + q),
                                    js_api=visual_builder.WaitApi(self, w), width=1440, height=920,
                                    min_size=(900, 600), background_color="#1f1e1d")
        w.win = win
        with self._lock:
            self._engine_windows[key] = win
            self._window_engine[key] = engine
            self._waits[key] = w
            self._force_close.discard(key)
        _WINDOW_NODES[win.uid] = (self, node)
        win.events.closed += lambda: self._engine_window_closed(key, win)
        if "text" in info or sc.watch.last is None:
            sc.state()                       # (engine-start's 409 put it in line: the line as it is now)
        w._pin(True)
        if sc.watch.last is not None:
            w.update(compute_nodes.share_summary(sc.watch.last))
        m = w.model()
        if m.get("position") and m.get("pause_why"):
            # (a card "Who can use my cards" keeps from this computer now: the host's why, no estimate - and nothing
            # opens by itself meanwhile)
            msg = (f"You're {m['ordinal']} in line for the {m['card_name']}. {m['pause_why']} — your place in line "
                   "is kept.")
        elif m.get("position") and compute_nodes.share_eta_text(m.get("eta")) == "you're next":
            msg = f"You're next for the {m['card_name']}. {w.opens_text()}"
        elif m.get("position"):
            msg = (f"You're {m['ordinal']} in line for the {m['card_name']}, "
                   f"{m.get('eta_text') or _eta_long(m.get('eta'))}. {w.opens_text()}")
        else:
            msg = f"Waiting for the {m['card_name']}. {w.opens_text()}"
        return {"ok": True, "waiting": True, "message": msg, "position": m.get("position"), "eta": m.get("eta")}

    def _wait_opened(self, w, engine) -> bool:
        """It's this computer's turn and the engine answers: the waiting room's window loads the app
        (its app is injected when it has loaded, as for any app window). False when the window had
        closed meanwhile (the engine is then let go of)."""
        win, key = w.win, w.key
        with self._lock:
            alive = self._engine_windows.get(key) is win and not self._closing
            if alive:
                self._window_engine[key] = engine
                self._waits.pop(key, None)
        if not alive:
            if not self._closing:
                threading.Thread(target=self._stop_engine, args=(w.node, engine), daemon=True).start()
            return False
        if w.on_loaded is not None:
            on_loaded = w.on_loaded
            win.events.loaded += lambda: threading.Thread(target=on_loaded, args=(win,), daemon=True).start()
        self._note_once(win, engine)
        try:
            win.set_title(w.title_fn())
        except Exception:  # noqa: BLE001
            pass
        win.load_url(engine.open_url or engine.url)
        return True

    def _open_template_app(self, node, name: str, title: str, outputs: list, app, device=None) -> dict:
        """Visual Builder: open one template as a simple App Mode app on the host's
        engine for the card the user picked (or the host's default; device: that card)."""
        engine = node.engine(device or node.effective_device())
        key = (node.id, engine.device or "", "app:" + name)
        if self._show_existing(key):
            return {"ok": True, "already": True}
        with open(os.path.join(APP_DIR, "vb_app.js"), encoding="utf-8") as f:
            vb_js = f.read()
        # (A LAN host's door may answer with its waiting page instead of ComfyUI - the turn went just before the app's
        # first load, End turn -: the app isn't opened there (it would fail after a minute with "Couldn't open…").
        # That page reloads into ComfyUI by itself when the turn is back, and the window's next load injects again.)
        call = ("(document.querySelector('meta[name=\"aihost-waiting\"]') ? Promise.resolve('waiting') : "
                "VB.openTemplateAsApp(%s, %s, %s, %s).then(() => 'ok', e => 'error: ' + e))" % (
                    json.dumps(name), json.dumps(outputs), json.dumps(app), json.dumps(title)))

        def loaded(win, result):
            # pywebview hands a Promise's result only to this callback, on the UI
            # thread: never call back into the window from here (it would wait on
            # the very thread it runs on). ("waiting": the door's waiting page - nothing to do yet.)
            if isinstance(result, str) and result.startswith("error:"):
                threading.Thread(target=self._app_failed, args=(win, title, result, node.label),
                                 daemon=True).start()

        def inject(win):
            try:
                win.evaluate_js(vb_js)
                win.evaluate_js(call, lambda r: loaded(win, r))
            except Exception:  # noqa: BLE001 - window closed while loading
                pass

        def title_fn():
            e = engine.current()
            t = f"{title} · Visual Builder · {node.label}"
            return t + (f" · {e.device_name}" if node.kind == "local" and e.device_name else "")

        return self._open_on_engine(node, engine, key, title_fn, on_loaded=inject,
                                    label=f"Visual Builder · {title}", app=title,
                                    reopen=lambda d: self._open_template_app(node, name, title, outputs, app, d))

    def _app_failed(self, win, title: str, result: str, where: str) -> None:
        """The app didn't load in its window (template missing, connection lost,
        a bad graph): the window may still show whatever ComfyUI restored at start-up,
        under this app's name. Say so in the window and its title, and keep it on
        screen until dismissed."""
        detail = result[len("error:"):].strip()
        _log(f"app {title!r} on {where} didn't open: {detail}")
        detail = re.sub(r"^[A-Za-z]*Error:\s*", "", detail)          # "TypeError: ..." -> "..."
        if re.search(r"failed to fetch|networkerror|load failed", detail, re.I):
            detail = "the connection to ComfyUI dropped"
        detail = (detail or "it didn't load")[:200].rstrip(". ")
        text = (f"Couldn't open {title} here: {detail}. This window may be showing a different app — "
                "close it and press Open in Visual Builder again.")
        try:
            win.evaluate_js(_BANNER_JS + "(" + json.dumps(text) + ")")
        except Exception:  # noqa: BLE001 - window gone
            pass
        try:
            win.set_title(f"Couldn't open {title} · Visual Builder · {where}")
        except Exception:  # noqa: BLE001
            pass

    def _engine_window_closed(self, key, win) -> None:
        engine = None
        wait = None
        with self._lock:
            force = key in self._force_close
            self._force_close.discard(key)
            cold = key in self._cold
            self._cold.discard(key)
            if self._engine_windows.get(key) is win:
                self._engine_windows.pop(key, None)
                engine = self._window_engine.pop(key, None)
                wait = self._waits.pop(key, None)
        _WINDOW_NODES.pop(win.uid, None)
        if wait is not None:
            # A waiting room closed: it leaves the line (docs 7.4). Its card's engine was never started
            # for it (a start under way lets go by itself once it ends).
            wait.closed()
            e = engine.current() if engine is not None else None
            if e is not None and e.state == "stopped" and not e.lease and not e.started_here:
                engine = None
        if engine is not None and not self._closing:
            note = "Closed for your game — the card's memory is free again." if cold else None
            threading.Thread(target=self._stop_engine, args=(engine.node, engine, force, note), daemon=True).start()

    def _keep_warm_s(self, node, engine=None) -> int:
        """Seconds the host keeps an engine ready after the last window here closes: only on this
        computer, only while it is shared on the network, never on a card the owner is gaming on (the
        strip's view says so), and never while a full-screen program (a game) is up — then the card is
        let go of at once."""
        if node.kind != "local" or not self._share_on():
            return 0
        if engine is not None and self._owner_gaming_on(engine.current().device):
            return 0
        if compute_nodes.fullscreen_app() is not False:
            return 0
        return compute_nodes.share_keep_warm_s(node)

    def _owner_gaming_on(self, card) -> bool:
        """Does this computer's own line show the owner gaming on that card (or finishing a guest's last
        picture before gaming)? The strip's long-poll view; one look when it has none (never a timer)."""
        if not card:
            return False
        with self._lock:
            w = self._owner_watch
        view = w.last if w is not None else None
        if not isinstance(view, dict):
            v = self._owner_fetch(None, 0)
            view = v if isinstance(v, dict) and not v.get("error") else {}
        for c in view.get("cards") or []:
            if isinstance(c, dict) and c.get("id") == card:
                hold = c.get("hold") if isinstance(c.get("hold"), dict) else {}
                return c.get("state") == "gaming" or hold.get("kind") == "gaming"
        return False

    def _warm_ended(self, engine) -> None:
        """An engine kept ready after its last window closed: the time ran out (the host was
        asked to stop it unless someone uses it by then)."""
        node = engine.node
        if self._closing or engine.state != "stopped" or self._engine_in_use(engine):
            return
        if any(e is not engine and e.state == "running" for e in node.engine_objects()):
            return
        if engine.lingering():
            self._push_engine(node, engine, "running_elsewhere", self._lingering_note(node, engine))
        else:
            self._push_engine(node, engine, "stopped", "Stopped — the graphics card is free again.")

    def _host_idle(self, node, ports) -> dict:
        """{port: when its keep-ready time ends (or None)} for those of `ports` this computer's host
        server holds with no other computer using them now — it only keeps them ready (or is about
        to let them go). {} when it holds none of them, isn't running from this Suite, or can't be
        asked: its lease then counts as another computer's use. One call to it, nothing else."""
        if node.kind != "local":
            return {}
        with self._lock:
            hs = self._host_servers.get(node.id)
        if hs is None or not hs.ours() or not getattr(hs, "token", None):
            return {}
        want = set()
        for p in ports or []:
            try:
                want.add(int(p))
            except (TypeError, ValueError):
                pass
        r = compute_nodes.HttpTransport(hs.base, hs.token, label="this computer's host server").call(
            "POST", "/v1/agent", {"args": ["engines"]}, timeout=10)
        rows = r.get("engines") if isinstance(r, dict) else None
        out = {}
        for row in rows if isinstance(rows, list) else []:
            if not isinstance(row, dict) or row.get("port") not in want or not row.get("host_holds"):
                continue
            # Every computer's use counts, "you" too: the Suite never takes a ref through its own host
            # server (nor does the admin page), so a "you" ref is another computer using the owner key
            # (a laptop over the network) — its work would stop for everyone without a question.
            guests = [g for g in row.get("guests") or [] if isinstance(g, dict)]
            if not guests:
                out[int(row["port"])] = row.get("host_warm_until")
        return out

    def _lingering_note(self, node, engine) -> str:
        rel = engine.released or {}
        users = [u for u in rel.get("still_used_by") or [] if isinstance(u, dict)]
        warm = rel.get("warm_until")
        host_ready = False
        if node.kind == "local" and engine.port and any(compute_nodes._host_user(u) for u in users):
            # This computer's host server holds it: for another computer, or only kept ready.
            idle = self._host_idle(node, [engine.port])
            if int(engine.port) in idle:
                users = [u for u in users if not compute_nodes._host_user(u)]
                host_ready = True
                try:
                    warm = max(float(warm or 0), float(idle[int(engine.port)] or 0)) or None
                except (TypeError, ValueError):
                    pass
        phrase = compute_nodes.using_phrase(users)
        if phrase:
            return f"Closed here — {phrase}, so it keeps running."
        if rel.get("not_ours"):
            return "Closed here — it was already running before AI Suite opened it, so it keeps running."
        mins = 0
        try:
            mins = max(1, round((float(warm) - time.time()) / 60))
        except (TypeError, ValueError):
            pass
        if mins:
            return (f"Closed — kept ready {mins} more min" + ("s" if mins != 1 else "")
                    + " in case someone on your network needs it.")
        if host_ready:
            return "Closed — kept ready a few minutes in case someone on your network needs it."
        where = self._where(node, engine)
        if rel.get("still_running"):
            return f"Closed here — it's still running on {where} for another program, so it wasn't stopped."
        if rel.get("unknown"):
            return f"Closed here — {where} didn't say whether it stopped."
        return "Closed here — it may still be running there."

    def _stop_engine(self, node, engine, force: bool = False, note: str | None = None, but=None) -> None:
        """Let go of an engine no window uses any more (the last window closed): the host stops
        it unless someone else still uses it (kept ready a few minutes while this computer is
        shared). force: stop it for everyone (the Stop buttons). `note`: why it is being let go
        of after a failed open — shown instead of the usual "Stopped — …". but: a waiting room's
        window key, which doesn't count as using it (its turn went while the engine started)."""
        engine = engine.current()
        if self._engine_in_use(engine, but):
            return
        if not note:
            self._push_engine(node, engine, "stopping", f"Stopping ComfyUI on {self._where(node, engine)}…")
        keep = 0 if force or note else self._keep_warm_s(node, engine)
        engine.on_warm_end = self._warm_ended
        stopped = engine.stop(wait=True, guard=lambda: not self._engine_in_use(engine, but), force=force,
                              keep_warm=keep)
        if not stopped:                      # a new window claimed it meanwhile
            self._push_engine(node, engine, engine.state, "")
            return
        if engine.stop_error:
            # The host left it running (couldn't check or kill the process) or couldn't
            # be asked: say so rather than "the card is free". It is still on the books,
            # so Stop (or closing AI Suite) tries again.
            self._push_engine(node, engine, engine.state if engine.state == "running" else "stopped",
                              f"Couldn't stop ComfyUI on {self._where(node, engine)}: {engine.stop_error}")
            return
        others = [e for e in node.engine_objects() if e is not engine and e.state == "running"]
        if others:                           # another card on this host is still in use
            self._push_engine(node, others[0], "running", "")
            return
        if engine.lingering() and node.kind != "http":
            # Let go of here; the host keeps it for someone else (or ready for a while). Stop
            # (which asks first) still stops it for everyone.
            self._push_engine(node, engine, "running_elsewhere", note or self._lingering_note(node, engine))
            return
        if note:
            pass                             # keep the reason the open failed on screen
        elif node.kind == "http" and (engine.released or {}).get("lapses"):
            # The host didn't take the let-go just now: this computer's use of it there runs out
            # on its own, and the host stops it then unless someone else uses it.
            note = f"Closed here — {node.label} stops it in a few minutes unless someone else is using it."
        elif node.kind == "http" and (engine.released or {}).get("not_ours") and not engine.adopted:
            note = f"Closed here — it keeps running on {node.label} for the others using it."
        elif node.kind == "http" and engine.adopted:
            note = f"Closed here — it keeps running on {node.label} (it was already running there)."
        elif node.kind == "http":
            note = f"Stopped on {node.label}."
        elif node.kind == "ssh":
            note = "Stopped — its memory is back with the chat models."
        else:
            note = "Stopped — the graphics card is free again."
        self._push_engine(node, engine, "stopped", note)

    def _stop_port(self, node, port: int) -> None:
        """Stop a ComfyUI found running on a host with no window here (the host
        only stops it if that port really is ComfyUI's main.py)."""
        self._js("engineState", node.id, "stopping", f"Stopping ComfyUI on {node.label}…", "")
        r = node.run("engine-stop", "--port", str(port), timeout=60)
        refused = compute_nodes.stop_refusal(r, port)
        if r.get("error"):
            self._js("engineState", node.id, "stopped", r["error"], "")
        elif refused:                        # the host left it alone, and said why
            self._js("engineState", node.id, "running_elsewhere", f"Not stopped: {refused}", "")
        else:
            self._js("engineState", node.id, "stopped",
                     "Stopped — its memory is back with the chat models." if node.kind == "ssh" else "Stopped.", "")

    # --- model downloads requested inside a window go to its host (#8, #15) ----- #
    def _route_model_download(self, node, win, url: str, fname: str = "") -> None:
        def work():
            name = fname or urllib.parse.unquote(os.path.basename(urllib.parse.urlsplit(url or "").path)) \
                or "that model"
            if not (url or "").lower().startswith(("http://", "https://")):
                self._toast(win, f"{name} is a model file — models download to {node.label}. "
                                 "Use Visual Builder › Models to get it.", True)
                return
            if not node.can_download:
                self._toast(win, f"{name} is a model file, and the owner of {node.label} has turned off "
                                 "downloads from other computers. Ask the owner to add it there.", True)
                return
            self._toast(win, f"Sending {name} to {node.label}…")
            extra = [fname] if fname and fname.lower().endswith(_MODEL_EXTS) else []
            r = node.run("add", url, "auto", *extra, timeout=90)
            if r.get("error"):
                self._toast(win, f"Couldn't download {name} to {node.label}: {r['error']}", True)
            elif r.get("job"):
                self._toast(win, f"Downloading {name} to {node.label} — see Visual Builder › Models")
                self._tell_builder(node, r["job"], name)
            else:
                msg = r.get("message") or ""
                self._toast(win, f"{name} is already on {node.label}." if (not msg or "already installed" in msg) else msg)
        threading.Thread(target=work, daemon=True).start()

    def _toast(self, win, text: str, bad: bool = False) -> None:
        try:
            win.evaluate_js(_TOAST_JS + "(" + json.dumps(text) + "," + ("true" if bad else "false") + ")")
        except Exception:  # noqa: BLE001 - window gone
            pass

    def _tell_builder(self, node, job_id: str, label: str) -> None:
        """If that host's Visual Builder window is open, let it show the job in its
        download tray (only when the page offers the VBTrackJob hook)."""
        with self._lock:
            w = self._builder_windows.get(node.id)
        if w is not None:
            try:
                w.evaluate_js("window.VBTrackJob && window.VBTrackJob(%s, %s)"
                              % (json.dumps(job_id), json.dumps(label)))
            except Exception:  # noqa: BLE001
                pass

    # --- start-up and shut-down ------------------------------------------------- #
    def _start_local_cleanup(self) -> None:
        """Stop ComfyUI engines a crashed Suite left running on this computer, and
        ssh tunnels to host engines it left behind. Runs once, in the background;
        local starts and new tunnels wait for it."""
        try:
            compute_nodes.start_orphan_tunnel_sweep(list(self._nodes.values()))
        except Exception:  # noqa: BLE001
            _log(f"orphan tunnel sweep not started:\n{traceback.format_exc()}")

        def named():
            # ssh hosts: let go of the leases a crashed session left there by name (they would
            # keep its ComfyUI running for up to 12 hours). Opens there wait for this.
            # One that couldn't reach the host is marked: tried again before the first open there,
            # and at exit.
            try:
                for n in list(self._nodes.values()):
                    if n.kind != "ssh" or self._closing:
                        continue
                    try:
                        r = n.release_named_leases()
                    except Exception:  # noqa: BLE001
                        _log(f"start-up let-go of old leases on {n.id} failed:\n{traceback.format_exc()}")
                        r = {"error": "failed"}
                    if r.get("error"):
                        _log(f"start-up let-go of old leases on {n.id}: {r['error']}")
                        with self._named_lock:
                            self._named_pending.add(n.id)
            except Exception:  # noqa: BLE001
                _log(f"start-up let-go of old leases failed:\n{traceback.format_exc()}")
            finally:
                self._named_cleanup.set()
        threading.Thread(target=named, daemon=True).start()

        def work():
            try:
                for n in list(self._nodes.values()):
                    if n.kind == "local":
                        self._sweep_local_comfy(n, "start-up clean-up")
            except Exception:  # noqa: BLE001
                _log(f"start-up clean-up failed:\n{traceback.format_exc()}")
            finally:
                self._cleanup_done.set()
            # "Share this computer on my network" was left on: share it again while the Suite is open.
            try:
                n = self._local_node()
                if n is not None and self._share_on() and not self._closing:
                    ok, msg = self._host_server(n).ensure(share=True)
                    if not ok or msg not in ("running", "started"):
                        _log(f"sharing this computer at start-up: {msg}")
                        self._js("shareProblem", msg)
                    if ok:
                        self._owner_watch_on()       # the hub's strip (docs 7.2)
            except Exception:  # noqa: BLE001
                _log(f"sharing at start-up failed:\n{traceback.format_exc()}")
        threading.Thread(target=work, daemon=True).start()

    def _sweep_local_comfy(self, n, why: str) -> None:
        """Stop the ComfyUI engines recorded on a local host (orphans of a crash, or a start
        whose answer timed out) — a forced stop, whoever holds a lease: no ComfyUI lease can
        outlive the Suite. `engine-stop --all --kind comfy` stops ComfyUI engines plus chat
        engines whose client process has gone (orphans), never Bootleg Claude's live private
        Ollama (its lease belongs to a running process; Bootleg Claude lets go of it on close)."""
        r = n.run("engine-stop", "--all", "--kind", "comfy", timeout=90)
        refused = compute_nodes.stop_refusal(r)
        if refused:
            _log(f"{why} on {n.id}: {refused}")

    def _on_closing(self):
        self._closing = True
        self._closing_ev.set()
        # From here on hosts only get the clean-up's calls: a download or install
        # clicked now is refused rather than started behind the exit sweep.
        compute_nodes.begin_shutdown()
        with self._lock:
            wins = (list(self._engine_windows.values()) + list(self._builder_windows.values())
                    + list(self._admin_windows.values()))
        for w in wins:
            try:
                w.destroy()
            except Exception:  # noqa: BLE001
                pass
        return True

    def _shutdown(self) -> None:
        """After the hub closed: stop every engine started this session. Local ones
        are waited for (even one still starting) so nothing is left on this PC."""
        self._closing = True
        self._closing_ev.set()
        compute_nodes.begin_shutdown()
        # The long-polls end (daemon threads; nothing waits for them), and the waiting rooms closed
        # with the hub have left their lines (a few seconds at most).
        with self._lock:
            watches = [self._owner_watch] + [n.share_client().watch for n in list(self._nodes.values())
                                             if n.id in self._share_heard]
            leaving = list(self._leaving)
        for w in watches:
            if w is not None:
                w.stop()
        for t in leaving:
            t.join(5)
        # Host calls that only read (a first catalog build can take minutes) are cut
        # short so this process can end; calls that change things are waited for below.
        compute_nodes.abort_calls()
        local, remote = [], []
        # A copy: page calls still running on pywebview's threads may add or drop hosts
        # (sync_nodes, forget) while this loops, and an error here would skip the stops.
        # Each engine's lease is let go of (no keep-warm); the local sweep below then stops
        # whatever still runs on this computer, so nothing outlives the Suite.
        nodes = list(self._nodes.values())
        for n in nodes:
            for e in n.engine_objects():
                if e.started_here or e.state != "stopped" or e.lease:
                    t = threading.Thread(target=e.stop, kwargs={"wait": True, "timeout": 200}, daemon=True)
                    t.start()
                    (local if n.kind == "local" else remote).append(t)
        for t in local:
            t.join(260)
        for t in remote:
            t.join(45)
        # ssh hosts: a lease this session still holds there (its let-go failed or hasn't
        # finished) is let go of by name, so it doesn't keep that ComfyUI running for 12 hours;
        # so are a crashed session's, where the start-up let-go never got through.
        late = []
        pending = set(self._named_pending)   # (no lock: a retry may still hold it on a slow host)
        for n in nodes:
            if n.kind == "ssh" and (n.id in pending or any(e.lease for e in n.engine_objects())):
                t = threading.Thread(target=n.release_named_leases, daemon=True)
                t.start()
                late.append(t)
        for t in late:
            t.join(30)
        # A download or install asked for just before closing may still be checking
        # the file: let it finish making its job, so the sweep below finds and pauses
        # it (one made after the sweep would download onto this PC with the Suite gone).
        spawners = ("install", "add")
        if not compute_nodes.wait_calls(spawners, kinds=("local",), timeout=60):
            # Still not done: cut it short. Nearly all of that time goes on asking the
            # network about the file, before any download worker exists.
            _log("shutdown: a local download request was still running after 60 s; stopping it")
            compute_nodes.abort_calls(spawners, kinds=("local",), skip=())
            compute_nodes.wait_calls(spawners, kinds=("local",), timeout=10)
        # This computer's host server (Host settings / sharing) goes first: it stops the
        # engines other computers started through it. ssh hosts keep theirs; only our
        # tunnels to them close.
        with self._lock:
            servers = list(self._host_servers.values())
        for hs in servers:
            try:
                if isinstance(hs, hosts_ui.LocalHostServer):
                    # Time to hand back what it held for other computers (the forced local sweep
                    # below then catches anything left).
                    hs.stop(timeout=HOST_STOP_WAIT)
                else:
                    hs.close()
            except Exception:  # noqa: BLE001
                _log(f"shutdown: host server:\n{traceback.format_exc()}")
        # Nothing may keep running on this PC after the Suite closes: stop any
        # engine still recorded on a local host (e.g. a start whose answer timed
        # out) and pause local downloads (their .part files resume next time).
        for n in list(self._nodes.values()):
            if n.kind != "local":
                continue
            try:
                self._sweep_local_comfy(n, "shutdown sweep")
                for j in (n.run("jobs", timeout=30).get("jobs") or []):
                    if j.get("state") in ("queued", "running"):
                        n.run("cancel", j["id"], timeout=30)
            except Exception:  # noqa: BLE001
                _log(f"shutdown sweep on {n.id} failed:\n{traceback.format_exc()}")
        for n in list(self._nodes.values()):
            if n.kind == "ssh":
                try:
                    n.transport.close_tunnels()
                except Exception:  # noqa: BLE001
                    pass


class _Waiting:
    """A waiting room (docs/gpu-sharing.md 7.4): an app window (a Visual Builder app, or the ComfyUI
    tile) on a LAN host whose card isn't this computer's yet. It shows vb_ui/wait.html (js_api:
    visual_builder.WaitApi): the place in line, the estimate, who is using the card, the owner's
    message. The host's long-poll (ShareClient.watch, pinned while this is open) feeds it. When the
    card is this computer's: a chime, the taskbar button flashes (never the focus), the engine starts
    and the window loads the app. Closing it leaves the line."""

    def __init__(self, suite, node, sc, engine, key, info, title_fn, on_loaded, label, app, reopen):
        self.suite, self.node, self.sc, self.engine, self.key = suite, node, sc, engine, key
        self.info = dict(info or {})
        self.card = self.info.get("card") or engine.device
        self.title_fn, self.on_loaded, self.label, self.reopen = title_fn, on_loaded, label, reopen
        self.kind = "app" if on_loaded is not None else "comfy"
        self.app_title = str(app or "ComfyUI")
        self.win = None
        self.lock = threading.Lock()
        self.stage = "waiting"               # waiting | starting | error | left | opened | gone
        self.error = ""
        self.lost = ""
        self.summ = None                     # the host's newest share_summary
        self.seq = 0                         # pushes are numbered: the page keeps the newest
        self.pinned = False                  # holds one pin on the host's long-poll (while it has a place)
        self.going = False                   # a start (_go) is under way: one at a time
        self.unreached = False               # its turn's start couldn't reach the host: the host's next view that still
        #                                      offers the turn starts it again (update())
        self.waited_restart = False          # since then, the host said it stopped sharing (its closing notice just
        #                                      before a restart) and the room kept waiting for it once (host_gone)

    # --- what the page shows -------------------------------------------------------- #
    def card_name(self) -> str:
        return self.suite._card_name(self.node, self.engine, self.card)

    def window_title(self) -> str:
        where = f"{self.app_title} · Visual Builder" if self.kind == "app" else "ComfyUI"
        return f"Waiting for the {self.card_name()} · {where} · {self.node.label}"

    def opens_text(self) -> str:
        return ("Your app opens by itself when it's your turn." if self.kind == "app"
                else "ComfyUI opens by itself when it's your turn.")

    def _card(self, s):
        if not s or s.get("error"):
            return None
        return next((c for c in s.get("cards") or [] if c.get("id") == self.card), None)

    def model(self) -> dict:
        with self.lock:
            s, stage, err, lost, seq = self.summ, self.stage, self.error, self.lost, self.seq
            unreached = self.unreached and stage == "waiting"
        c = self._card(s) or {}
        mine = c.get("mine")
        pos = eta = None
        if mine and not mine.get("turn"):
            pos, eta = mine.get("position"), mine.get("eta")
        elif s is None and stage == "waiting":          # (the join's answer, until the host's view arrives)
            pos, eta = self.info.get("position"), self.info.get("eta")
        other = None
        if stage == "waiting" and s and self.reopen is not None:
            view = self.node._view[1] if self.node._view else {}
            allowed = {d.get("id") for d in view.get("gpus") or []}
            o = next((x for x in s.get("cards") or [] if x.get("id") and x.get("id") != self.card
                      and x.get("free_now") and x.get("id") in allowed), None)
            if o is not None:
                other = {"id": o["id"], "name": o.get("name") or o["id"]}
        note = c.get("note") or {}
        closing = (s or {}).get("closing") or ""
        if not note and closing:
            note = {"text": closing, "kind": "closing", "closing": True}
        paused = bool(c.get("paused")) or bool((s or {}).get("paused")) or c.get("state") == "paused"
        # Each thing said once: closing words that are also why it isn't in line any more; a pause notice under
        # the paused line (it quotes the owner's message, which has a box of its own).
        if note.get("text") and (note.get("text") == lost or (paused and note.get("kind") == "card_paused"
                                                               and not note.get("closing"))):
            note = {}
        # (no estimate for this place on a card it can't go to now - the host's reason, when it gives one: "you have the
        # other card - one card each…" - instead of "no estimate yet")
        why = (mine or {}).get("eta_why") if eta is None and pos else ""
        return {"seq": seq, "stage": stage, "kind": self.kind, "host": (s or {}).get("host") or self.node.label,
                "card": self.card, "card_name": c.get("name") or self.card_name(), "app": self.app_title,
                "position": pos, "ordinal": compute_nodes.ordinal(pos) if pos else "",
                "eta": eta, "eta_text": (why or _eta_long(eta)) if pos else "", "eta_why": why or "",
                # (start_unreached: its turn's start couldn't reach the host - the host's last view still offers it -: it
                # starts again by itself once the host answers)
                "my_turn": bool(mine and mine.get("turn")), "start_unreached": unreached, "state": c.get("state"),
                "text": c.get("text") or "", "ends_at": c.get("ends_at"), "waiting": c.get("waiting") or 0,
                "now": (s or {}).get("now"), "message": (s or {}).get("message") or "",
                "note": note.get("text") or "", "note_kind": note.get("kind"), "note_closing": bool(note.get("closing")),
                "note_why": note.get("why") if isinstance(note.get("why"), str) else None,
                "saved": (mine or {}).get("saved") or 0, "saved_minutes": (mine or {}).get("saved_minutes"),
                "hand_back": bool((mine or {}).get("hand_back")), "paused": paused,
                # (missed its turn with nobody else waiting: the place is kept - "Take my turn")
                "parked": bool((mine or {}).get("parked")) and not (mine or {}).get("turn"),
                # (the host's why for a card it doesn't share with this computer now: "Nobody right now", or
                # "Only my VIPs" for a non-VIP - instead of "paused by the owner")
                "pause_why": c.get("pause_why") or "",
                # (the host starts the card's engine for this turn: "Starting its picture engine…")
                "starting": bool((mine or {}).get("starting")),
                # ("leave" / "removed" / "done" / "ended" - the owner ended its turn -, or an older host's true: why it
                # isn't in line any more)
                "you_left": c.get("you_left") or False,
                "other": other, "error": err, "lost": lost, "opens": self.opens_text()}

    def _pin(self, on: bool) -> None:
        """The host's long-poll runs while this room has a place in line (or is getting one): exactly
        one pin while it does, none once it shows "not in line any more", opened or closed."""
        with self.lock:
            if self.pinned == on:
                return
            self.pinned = on
        self.sc.watch.pin(+1 if on else -1)

    def _push(self) -> None:
        win = self.win
        if win is None:
            return
        m = self.model()

        def go():
            try:
                win.evaluate_js("window.waitUpdate && window.waitUpdate(%s)" % json.dumps(m))
            except Exception:  # noqa: BLE001 - closed, or turned into the app
                pass
        threading.Thread(target=go, daemon=True).start()

    # --- the host's long-poll ------------------------------------------------------------ #
    def update(self, summ) -> None:
        go = False
        with self.lock:
            if self.stage in ("opened", "gone"):
                return
            self.summ, self.lost, self.unreached = summ, "", False
            self.waited_restart = False
            c = self._card(summ)
            mine = (c or {}).get("mine")
            if mine and mine.get("turn") and mine.get("state") in ("ready", "active"):
                if self.stage in ("waiting", "left"):
                    # (a start still under way - its turn went and came back meanwhile - carries on: one at a time)
                    self.stage, go = "starting", not self.going
                    self.going = True
            elif self.stage == "starting" and not (mine and mine.get("turn")):
                # (its turn went while the engine starts - the owner ended it, "Who can use my cards" took it back, it
                # was missed: the page says where it stands now, never "Starting the app…" under "The owner ended your
                # turn"; the start under way doesn't open the app, and lets go of what it started - _go)
                self.stage = "waiting" if mine is not None else "left"
            elif mine is None and self.stage == "waiting":
                self.stage = "left"          # dropped from the line (away, removed): the page says why
            elif mine is not None and not mine.get("turn") and self.stage == "left":
                self.stage = "waiting"
            elif self.stage == "error" and not (mine and mine.get("turn")):
                # (its turn went meanwhile - missed, bumped, ended: "the app didn't start" isn't news any more; the
                # page says where it stands now - its place ("You missed your turn…"), or why it isn't in line)
                self.stage, self.error = ("waiting" if mine is not None else "left"), ""
            self.seq += 1
            stage = self.stage
        if stage in ("waiting", "starting"):
            self._pin(True)
        elif stage == "left":
            self._pin(False)
        self._push()
        if go:
            threading.Thread(target=self._go, daemon=True).start()

    def lost_touch(self, text: str) -> None:
        with self.lock:
            if self.stage in ("opened", "gone"):
                return
            self.lost = text
            self.seq += 1
        self._push()

    def host_gone(self, text: str, stopped: bool = False) -> None:
        """The host stopped sharing (its long-poll gave up): this room isn't in line any more. It says
        why, keeps no pin, and offers Get back in line (for when the host is back). The host's last view
        (whose turn it was, its notices) is old news now: not shown any more.
        stopped: the host said so itself (its closing notice, or failing for SHARE_GONE_S). A room whose turn's start
        couldn't reach the host keeps waiting once more instead: a restarting host sends its closing notice and cuts
        the start together, and the restarted host still holds the turn for this computer. Its long-poll is started
        again (with its usual backoff) - the host's next view starts the turn, or the long-poll's next give-up ends
        the wait here. Once only, so a host that is really gone (or refuses this computer) never keeps it waiting."""
        again = False
        with self.lock:
            if self.stage in ("opened", "gone", "starting"):
                return
            if stopped and self.stage == "waiting" and self.unreached and not self.waited_restart:
                self.waited_restart = again = True
                self.seq += 1
        if again:
            self._push()
            if not self.suite._closing:
                ensure = getattr(self.sc.watch, "ensure", None)
                if ensure is not None:
                    ensure()
            return
        with self.lock:
            if self.stage in ("opened", "gone", "starting"):
                return
            if self.stage == "waiting":
                self.stage = "left"
            self.lost = text
            self.summ = None
            self.seq += 1
        self._pin(False)
        self._push()

    def forget(self) -> bool:
        """Its host is being removed (forget_host leaves the line for it): "not in line" at once, and its
        window then closes without leaving again. True when it had a place to give up."""
        with self.lock:
            if self.stage in ("opened", "gone", "left"):
                return False
            self.stage = "left"
            self.seq += 1
        self._pin(False)
        self._push()
        return True

    # --- your turn --------------------------------------------------------------------------- #
    def _alert(self) -> None:
        """A chime (the page's WebAudio; the system sound when that can't play) and the taskbar button
        flashes. Never brings the window forward."""
        played = None
        try:
            played = self.win.evaluate_js("window.chime ? window.chime() : false")
        except Exception:  # noqa: BLE001
            played = None
        if played is not True:
            _chime_fallback()
        _flash(self.win)

    def _go(self) -> None:
        suite, node, engine = self.suite, self.node, self.engine
        alert = threading.Thread(target=self._alert, daemon=True)
        t0 = time.monotonic()
        alert.start()
        with suite._lock:
            suite._claim(engine, +1)
        try:
            ok, msg = suite._ensure_engine(node, engine, self.label)
        except Exception:  # noqa: BLE001
            _log(f"waiting room: starting the engine:\n{traceback.format_exc()}")
            ok, msg = False, "Something went wrong starting ComfyUI."
        finally:
            with suite._lock:
                suite._claim(engine, -1)
        real = engine.current()
        # (the start failed only because the host gave no answer - its Suite restarting, asleep a moment -: not "the
        # app didn't start" with Try again; the room waits in its place, says it lost touch, and the host's next view
        # that still offers the turn starts it again - update()'s waiting -> starting. No timer.)
        unreached = not ok and bool(getattr(real, "start_unreached", False) or getattr(engine, "start_unreached", False))
        with self.lock:
            gone, went = self._turn_went()
            # (ok: the engine answers - the app loads once the chime has played; the room stays "starting" meanwhile,
            # one start at a time (going), so a view that says the turn went then - End turn just before the app loads -
            # is heard: looked at again after the chime, never the app on a turn that isn't this computer's)
            if gone or went or not ok:
                self.going = False
            if not (gone or went or ok):
                if engine.share_wait or real.share_wait:
                    self.stage = "waiting"   # not this computer's turn after all (the host moved on)
                elif unreached:
                    self.stage, self.error, self.lost, self.unreached = "waiting", "", str(msg or ""), True
                else:
                    self.stage, self.error = "error", str(msg or "ComfyUI didn't start.")
                self.seq += 1
            left = not gone and self.stage == "left"
        if left:
            self._pin(False)
        if gone or went:
            # (the window closed meanwhile, or the turn went and the room isn't in line any more - the owner ended it:
            # let go of what was started - the room's claim on it ended above, and the room itself doesn't count as
            # using it, nor does another room here for that card that is out of line too; another window here on that
            # engine keeps it. Still in line - taken back by "Who can use my cards", missed and moved back -: the host
            # would take a let-go as giving up the place, so the engine stays the room's for its next turn, as after a
            # start that failed.)
            if ok and not suite._closing and (gone or left):
                self._let_go(real)
            if went:
                self._push()
            return
        if not ok:
            self._push()
            if unreached:
                # (the host's long-poll brings its next view - pinned while the room waits; one that ended meanwhile -
                # the host said it stopped sharing just before it restarted - looks again, with its usual backoff,
                # until the host answers or it gives up: then the room says it isn't in line any more)
                ensure = getattr(self.sc.watch, "ensure", None)
                if ensure is not None and not suite._closing:
                    ensure()
            return
        alert.join(3)                         # (the chime plays before the page is replaced)
        rest = 0.7 - (time.monotonic() - t0)
        if rest > 0:
            time.sleep(rest)
        with self.lock:
            self.going = False
            gone, went = self._turn_went()
            if not (gone or went):
                self.stage = "opened"        # (from here closed() leaves the line to the app's close)
            left = not gone and self.stage == "left"
        if left:
            self._pin(False)
        if gone or went:
            # (the turn went during the chime - End turn just before the app loads -: the app isn't loaded, and what was
            # started is let go of as above. The window closed meanwhile: its close let go of it - _engine_window_closed
            # - and left the line.)
            if not suite._closing and left:
                self._let_go(real)
            if went:
                self._push()
            return
        suite._wait_opened(self, real)
        self._pin(False)

    def _turn_went(self):
        """(Under self.lock, after the engine's start and again after the chime) (gone, went): the window closed, or
        its turn went meanwhile - missed, bumped, taken back, the owner ended it (update() put the room back in its
        place or out of line), or Remove took it out of line -, so the app isn't opened on a turn that isn't this
        computer's, and "the app didn't start" isn't news either. A turn that went settles the room where the host's
        newest view says it stands."""
        gone = self.stage == "gone"
        mine = (self._card(self.summ) or {}).get("mine") if self.summ is not None else {"turn": True}
        went = not gone and (self.stage != "starting" or not (mine and mine.get("turn")))
        if went:
            if self.stage == "starting":
                self.stage = "waiting" if mine is not None else "left"
            self.error = ""
            self.seq += 1
        return gone, went

    def _not_using(self):
        """The window keys that don't count as using the engine when this room lets go of what it started: its own -
        and any other waiting room here for the same card that isn't in line any more either (two rooms for one card,
        Flux Dev and SDXL, whose turn the owner ended: each one's let-go would otherwise count the other's window and
        the engine would stay). Its own key alone as itself."""
        suite = self.suite
        with suite._lock:
            others = {k for k, r in suite._waits.items()
                      if r is not self and r.node is self.node and r.card == self.card and r.stage in ("left", "gone")}
        return frozenset(others | {self.key}) if others else self.key

    def _let_go(self, real) -> None:
        """Let go of the engine this room started for a turn that went (another room here that let go of it first:
        nothing left to let go of)."""
        if getattr(real, "state", None) in ("stopped", "stopping") and not getattr(real, "lease", None):
            return
        threading.Thread(target=self.suite._stop_engine, args=(self.node, real), kwargs={"but": self._not_using()},
                         daemon=True).start()

    # --- the page's buttons (WaitApi) ----------------------------------------------------------- #
    def _refuse(self) -> dict:
        msg = "This window isn't waiting any more."
        return {"ok": False, "error": msg}

    def _destroy(self) -> None:
        try:
            self.win.destroy()
        except Exception:  # noqa: BLE001
            pass

    def leave(self) -> dict:
        with self.lock:
            if self.stage not in ("waiting", "error", "left"):
                return self._refuse()
            was, self.stage = self.stage, "gone"
        if was != "left":
            r = self.sc.leave(card=self.card)
            if r.get("error") and r.get("status") != 404:
                with self.lock:
                    self.stage = was
                    self.seq += 1
                self._push()
                return {"ok": False, "error": str(r["error"])}
        self._pin(False)
        self._destroy()
        return {"ok": True}

    def let_next_go(self) -> dict:
        with self.lock:
            if self.stage != "waiting":
                return self._refuse()
        r = self.sc.let_next_go(card=self.card)
        if r.get("error"):
            return {"ok": False, "error": str(r["error"])}
        return {"ok": True, "position": r.get("position")}

    def rejoin(self) -> dict:
        with self.lock:
            if self.stage != "left":
                return self._refuse()
        r = self.sc.join(self.card, self.app_title)
        if r.get("error"):
            return {"ok": False, "error": str(r["error"])}
        last = self.sc.watch.last
        if last is not None:
            self.update(compute_nodes.share_summary(last))
        return {"ok": True}

    def take_turn(self) -> dict:
        """"Take my turn": this computer missed its turn and its place was kept (nobody else waited) - it is
        back, so the host offers it the card again (a join on the place it has)."""
        with self.lock:
            if self.stage != "waiting":
                return self._refuse()
        r = self.sc.join(self.card, self.app_title)
        if r.get("error"):
            return {"ok": False, "error": str(r["error"])}
        last = self.sc.watch.last
        if last is not None:
            self.update(compute_nodes.share_summary(last))
        return {"ok": True}

    def use_other(self, card_id=None) -> dict:
        """"Use the RTX 4050 instead (free now)": leave this line and open the same app on that card
        (a window of its own; this one closes)."""
        m = self.model()
        other = m.get("other")
        if self.stage != "waiting" or not other or (card_id and card_id != other["id"]):
            msg = "That card isn't free any more."
            return {"ok": False, "error": msg}
        with self.lock:
            if self.stage != "waiting":
                return self._refuse()
            self.stage = "gone"
        self.sc.leave(card=self.card)
        self._pin(False)
        self._destroy()
        reopen, dev = self.reopen, other["id"]
        threading.Thread(target=reopen, args=(dev,), daemon=True).start()
        return {"ok": True}

    def try_again(self) -> dict:
        with self.lock:
            if self.stage != "error" or self.going:
                return self._refuse()
            self.stage, self.error, self.going = "starting", "", True
            self.seq += 1
        self._push()
        threading.Thread(target=self._go, daemon=True).start()
        return {"ok": True}

    def closed(self) -> None:
        """The window closed (the user, or AI Suite closing): leave the line unless it already did, or
        another window here still uses that place (a second app waiting for the same card, or one
        opened to look while waiting)."""
        with self.lock:
            was, self.stage = self.stage, "gone"
        if was in ("opened", "gone"):
            return
        self._pin(False)
        if was == "left":
            return
        sc, card = self.sc, self.card
        with self.suite._lock:
            others = [k for k in self.suite._engine_windows
                      if k != self.key and k[0] == self.node.id and k[1] == card]
        if others:
            return

        def leave():
            r = sc.leave(card=card)
            if r.get("error") and r.get("status") != 404:
                _log(f"leaving the line for {card} on {self.node.id}: {r['error']}")
        t = threading.Thread(target=leave, daemon=True)
        with self.suite._lock:
            self.suite._leaving = [x for x in self.suite._leaving if x.is_alive()] + [t]
        t.start()


def _install_download_routing() -> bool:
    """Model links clicked inside our windows download onto that window's host,
    not into this PC's Downloads folder; other downloads (generated images,
    videos, workflows) can be saved here as usual. Patches pywebview's
    WebView2 handlers before any window exists."""
    try:
        webview.settings["ALLOW_DOWNLOADS"] = True
    except Exception:  # noqa: BLE001
        _log(f"ALLOW_DOWNLOADS not set:\n{traceback.format_exc()}")
    try:
        from webview.platforms import winforms as _wf
        EC = _wf.Chromium.EdgeChrome
    except Exception:  # noqa: BLE001 - not the WebView2 backend: nothing to patch
        _log(f"download routing not installed:\n{traceback.format_exc()}")
        return False
    if getattr(EC, "_suite_patched", False):
        return True
    orig_new, orig_dl = EC.on_new_window_request, EC.on_download_starting

    def _owner(self):
        return _WINDOW_NODES.get(getattr(self.pywebview_window, "uid", None))

    def on_new_window_request(self, sender, args):
        try:
            owner = _owner(self)
            url = str(args.get_Uri())
            if owner is not None and _is_model_link(url):
                args.set_Handled(True)
                owner[0]._route_model_download(owner[1], self.pywebview_window, url)
                return
        except Exception:  # noqa: BLE001
            _log(f"new-window routing:\n{traceback.format_exc()}")
        return orig_new(self, sender, args)

    def on_download_starting(self, sender, args):
        try:
            owner = _owner(self)
            if owner is not None:
                try:
                    url = str(args.DownloadOperation.Uri)
                except Exception:  # noqa: BLE001
                    url = ""
                fname = os.path.basename(str(args.ResultFilePath or ""))
                if _is_model_link(url) or fname.lower().endswith(_MODEL_EXTS):
                    args.Cancel = True
                    owner[0]._route_model_download(owner[1], self.pywebview_window, url, fname)
                    return
        except Exception:  # noqa: BLE001
            _log(f"download routing:\n{traceback.format_exc()}")
        return orig_dl(self, sender, args)

    EC.on_new_window_request = on_new_window_request
    EC.on_download_starting = on_download_starting
    EC._suite_patched = True
    return True


def _themes_js() -> str:
    """Reuse Bootleg Claude's palettes so the Suite wears the same theme."""
    import gui
    m = re.search(r"const THEME_VARS=.*?\n(const THEMES=\{.*?\n\};)", gui.HTML, re.S)
    head = re.search(r"const THEME_VARS=\[.*?\];", gui.HTML, re.S)
    return (head.group(0) if head else "const THEME_VARS=[];") + "\n" + (m.group(1) if m else "const THEMES={};")


HTML = r"""
<meta charset="utf-8">
<style>
  :root{--bg:#1f1e1d;--panel:#262523;--panel2:#2f2e2b;--line:#3a3835;--ink:#ecece9;
    --muted:#a6a29b;--faint:#7c7871;--accent:#d97757;--accent-ink:#fff;--ok:#5fb87a;
    --bad:#e0665f;--gate-line:#c9924e;--sans:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif}
  *{box-sizing:border-box}
  html,body{margin:0;height:100%;background:var(--bg);color:var(--ink);font-family:var(--sans)}
  body{display:flex;flex-direction:column;padding:26px 28px 18px}
  .head{display:flex;align-items:baseline;gap:10px}
  .head h1{margin:0;font-size:22px;font-weight:650;letter-spacing:.2px}
  .head .sub{color:var(--muted);font-size:13px}
  .mac{margin-left:auto;display:flex;align-items:center;gap:7px;color:var(--muted);font-size:12.5px}
  .dot{width:9px;height:9px;border-radius:50%;background:var(--bad)}
  .dot.ok{background:var(--ok)}
  .target{display:flex;align-items:center;gap:10px;flex-wrap:wrap;margin-top:18px}
  .using{display:flex;align-items:center;gap:8px;font-size:13.5px;color:var(--muted)}
  .using select{background:var(--panel2);color:var(--ink);border:1px solid var(--line);border-radius:10px;
    padding:8px 10px;font-size:14px;font-weight:600;font-family:var(--sans);outline:none;min-width:220px}
  .share{display:flex;align-items:center;gap:6px;font-size:12.5px;color:var(--muted);cursor:pointer}
  .summary{margin-top:8px;color:var(--muted);font-size:12.5px;display:flex;align-items:center;gap:8px;min-height:24px}
  .summary .bad{color:var(--bad)}
  .link.armed{border-color:var(--bad);color:var(--bad)}
  .ghost.armed{border-color:var(--bad);color:var(--bad)}
  .modal{position:fixed;inset:0;background:#0009;display:none;align-items:center;justify-content:center;z-index:50}
  .modal.show{display:flex}
  .dlg{background:var(--panel);border:1px solid var(--line);border-radius:16px;padding:22px 24px;width:520px;
    max-width:92vw;max-height:88vh;overflow:auto;display:flex;flex-direction:column;gap:10px}
  .dlg h3{margin:0;font-size:17px}
  .dlg .note{color:var(--muted);font-size:12.5px;line-height:1.5}
  .dlg .sec{font-size:12px;color:var(--faint);text-transform:uppercase;letter-spacing:.06em;margin-top:6px;
    display:flex;align-items:center;gap:8px}
  .dlg input{background:var(--panel2);color:var(--ink);border:1px solid var(--line);border-radius:9px;
    padding:9px 11px;font-size:14px;font-family:var(--sans);outline:none}
  .dlg input:focus{border-color:var(--accent)}
  .found{display:flex;flex-direction:column;gap:6px}
  .host{display:flex;align-items:center;gap:10px;padding:9px 11px;border:1px solid var(--line);border-radius:10px;
    cursor:pointer;font-size:13px}
  .host:hover,.host.on{border-color:var(--accent)}
  .host .hn{font-weight:600}
  .host .ha{color:var(--faint);font-size:12px;margin-left:auto}
  .dlg .err{color:var(--bad);font-size:12.5px;min-height:1em}
  .cards{display:grid;grid-template-columns:repeat(3,1fr);gap:16px;margin-top:16px;flex:1}
  .card{background:var(--panel);border:1px solid var(--line);border-radius:16px;padding:20px;
    display:flex;flex-direction:column;gap:10px;transition:border-color .15s,transform .15s;min-width:0}
  .card:hover{border-color:var(--accent);transform:translateY(-1px)}
  .ic{font-size:30px;line-height:1}
  .card h2{margin:0;font-size:17px;font-weight:650;line-height:1.3}
  .card h2 .where{font-weight:500;color:var(--muted)}
  .card .what{color:var(--muted);font-size:13px;line-height:1.45}
  .card .facts{color:var(--faint);font-size:12px;line-height:1.5;flex:1}
  .gpus{display:flex;flex-direction:column;gap:3px;margin-top:6px}
  .gpu{font-size:11.5px;color:var(--muted);line-height:1.35}
  .gpu.off{color:var(--faint)}
  .gpu b{color:var(--ink);font-weight:600}
  .pick{display:flex;align-items:center;gap:6px}
  .pick select{flex:1;min-width:0;background:var(--panel2);color:var(--ink);border:1px solid var(--line);
    border-radius:9px;padding:7px 9px;font-size:12.5px;font-family:var(--sans);outline:none}
  .pick select:disabled{opacity:.6}
  .link{background:transparent;border:1px solid var(--line);color:var(--muted);border-radius:8px;
    padding:6px 9px;font-size:12px;font-weight:500}
  .row{display:flex;align-items:center;gap:10px;flex-wrap:wrap}
  button{font-family:var(--sans);font-size:13.5px;font-weight:600;border-radius:10px;cursor:pointer;
    padding:9px 18px;border:1px solid transparent}
  .go{background:var(--accent);color:var(--accent-ink)}
  .go:disabled{opacity:.55;cursor:default}
  .ghost{background:transparent;color:var(--ink);border-color:var(--line);font-weight:500}
  .state{font-size:12.5px;color:var(--muted);min-width:0}
  .state.on{color:var(--ok)}
  .state.bad{color:var(--bad)}
  .spin{display:inline-block;width:12px;height:12px;border:2px solid var(--line);
    border-top-color:var(--accent);border-radius:50%;animation:sp .7s linear infinite;
    vertical-align:-2px;margin-right:6px}
  @keyframes sp{to{transform:rotate(360deg)}}
  .foot{margin-top:16px;color:var(--faint);font-size:12px;line-height:1.5}
  /* "Give AI Suite to someone…" */
  .dlg input[type=radio],.dlg input[type=checkbox]{padding:0;margin:0;flex:none;accent-color:var(--accent);cursor:pointer}
  /* "Share this computer on my network": what it turns on, before it does */
  .shlist{margin:0;padding-left:18px;display:flex;flex-direction:column;gap:6px}
  .shlist li{color:var(--muted);font-size:12.5px;line-height:1.5}
  .shlist b{color:var(--ink);font-weight:600}
  .shlist .mono{font-family:Consolas,"SF Mono",Menlo,monospace;font-size:12px;color:var(--ink)}
  .xchk{display:flex;gap:9px;align-items:flex-start;cursor:pointer}
  .xchk input{margin-top:3px !important}
  .xhow{background:var(--panel2);border:1px solid var(--line);border-radius:10px;padding:10px 12px;margin:0;
    font-family:Consolas,"SF Mono",Menlo,monospace;font-size:12px;line-height:1.55;white-space:pre-wrap;
    word-break:break-word;color:var(--ink);max-height:230px;overflow:auto;user-select:text}
  .xdone{color:var(--ok) !important;word-break:break-all}
  .xsys{display:flex;align-items:center;gap:8px;margin:-2px 0 0 34px;flex-wrap:wrap}
  .xsys select{background:var(--panel2);color:var(--ink);border:1px solid var(--line);border-radius:9px;
    padding:7px 9px;font-size:13px;font-family:var(--sans);outline:none;max-width:100%}
  .xsys .note{flex:1;min-width:200px}
  /* GPU sharing: a LAN host's line for each card (docs/gpu-sharing.md 7.3) and the owner's strip (7.2) */
  .shr{display:flex;flex-direction:column;gap:6px;font-size:12px;min-width:0}
  .shr:empty{display:none}
  .sl{display:flex;align-items:center;gap:6px;flex-wrap:wrap;color:var(--muted);line-height:1.4}
  .sl b{color:var(--ink);font-weight:600}
  .sl .you{color:var(--accent);font-weight:600}
  .sl.turn{color:var(--ok)}
  .sb{background:transparent;border:1px solid var(--line);color:var(--ink);border-radius:7px;padding:3px 9px;
    font-size:11.5px;font-weight:500}
  .sb.go{background:var(--accent);border-color:var(--accent);color:var(--accent-ink)}
  .sb:disabled{opacity:.55;cursor:default}
  .sn{font-size:11.5px;color:var(--faint);line-height:1.4}
  .sn.lost{color:var(--bad)}
  .smsg{font-size:11.5px;color:var(--faint);line-height:1.4;overflow-wrap:anywhere}
  .strip{margin-top:4px;display:flex;flex-direction:column;gap:5px;font-size:12.5px;color:var(--muted)}
  .strip .sr{display:flex;align-items:center;gap:6px;flex-wrap:wrap}
  .strip .sr b{color:var(--ink);font-weight:600}
  .strip .ask{display:flex;align-items:center;gap:8px;flex-wrap:wrap;padding:6px 10px;border-radius:9px;
    background:var(--panel);border:1px solid var(--gate-line);color:var(--ink)}
  .strip .lost{color:var(--bad)}
</style>
<div class="head">
  <h1>AI Suite</h1><span class="sub">Local AI use in your LAN</span>
  <div class="mac"><span class="dot" id="dot"></span><span id="macTxt">checking the Mac…</span></div>
</div>
<div class="target">
  <label class="using">Using
    <select id="target" onchange="pickTarget(this)" title="Which computer runs your AI: this one, or a host">
      <option value="">…</option></select></label>
  <button class="link" id="hostBtn" onclick="hostSettings()" style="display:none"
    title="The host's own settings: which graphics card does what, its models, paired computers">Host settings</button>
  <button class="link" id="foldersBtn" onclick="openFolders()" style="display:none"
    title="Where this computer keeps pictures, models, chats and the rest">Folders</button>
  <label class="share" id="shareBox" style="display:none"
    title="Let other computers on your home network use this computer's graphics cards while AI Suite is open">
    <input type="checkbox" id="share" onchange="setShare(this)"> Share this computer on my network</label>
  <button class="link" id="forgetBtn" onclick="forgetHost(this)" style="display:none"
    title="Remove this host from this computer's list">Remove this host</button>
  <span class="state" id="targetState"></span>
</div>
<div class="summary"><span id="summary"></span>
  <button class="link" onclick="loadGpus(true)" title="Check the graphics cards again">↻</button></div>
<div class="strip" id="shareStrip" style="display:none" aria-live="polite"></div>
<div class="cards">
  <div class="card">
    <div class="ic">💬</div>
    <h2>Bootleg Claude</h2>
    <div class="what">Chat with local AI models — tools, files, web search, effort scale.</div>
    <div class="facts" id="chatFacts">…</div>
    <div class="row"><button class="go" id="chatBtn" onclick="openChat()">Open</button>
      <button class="ghost" id="webBtn" onclick="openBrowserDlg()" title="A side panel in Edge or Chrome: your model reads the page and does things on it">In your browser…</button>
      <span class="state" id="chatState"></span></div>
  </div>
  <div class="card">
    <div class="ic">🎨</div>
    <h2>ComfyUI <span class="where" id="comfyWhere"></span></h2>
    <div class="what">The full image studio — every node and setting. For when you want to learn the details.</div>
    <div class="facts" id="comfyFacts"></div>
    <div class="shr" id="comfyShare"></div>
    <div class="row"><button class="go" id="comfyBtn" onclick="openComfy()">Open</button>
      <button class="ghost" id="comfyStop" onclick="stopComfy()" style="display:none">Stop</button>
      <span class="state" id="comfyState"></span></div>
  </div>
  <div class="card">
    <div class="ic">🧩</div>
    <h2>Visual Builder <span class="where" id="vbWhere"></span></h2>
    <div class="what" id="vbWhat">Pick what you want to make — images, photo edits, video, music, 3D. It downloads what's needed and opens a simple app.</div>
    <div class="pick"><select id="gpuPick" onchange="pickGpu(this)" title="Which graphics card new apps run on">
        <option value="">Checking graphics cards…</option></select></div>
    <div class="facts">250+ ready-made apps from ComfyUI's templates, nothing that needs a sign-in or payment.
      <div class="gpus" id="gpuCards"></div></div>
    <div class="shr" id="vbShare"></div>
    <div class="row"><button class="go" id="vbBtn" onclick="openBuilder()">Open</button>
      <button class="ghost" id="vbStop" onclick="stopNode()" style="display:none">Stop</button>
      <span class="state" id="vbState"></span></div>
  </div>
</div>
<div class="foot" id="foot">Apps on this computer start when you open them and stop when you close them — nothing keeps running after AI Suite closes.
  <button class="link" onclick="loadWelcome(true)" title="ComfyUI and Ollama on this computer, sharing it, or using another computer's cards">Set up this computer…</button>
  <button class="link" onclick="openExport()" title="Save one install file of this version, with instructions, to hand to someone">Give AI Suite to someone…</button>
  <div id="officialLine" style="margin-top:6px"></div>
  <div style="margin-top:4px"><span id="updLine"></span>
    <button class="link" id="updBtn" onclick="openUpdate(true)" title="Ask GitHub for the newest official version">Check for updates</button></div></div>
<div class="modal" id="updateDlg" onclick="if(event.target===this && !UPD_BUSY)closeUpdate()">
  <div class="dlg" role="dialog" aria-label="Update AI Suite" style="width:560px">
    <h3 id="upTitle">Updates</h3>
    <div class="note" id="upText"></div>
    <pre class="note" id="upNotes" style="white-space:pre-wrap;max-height:220px;overflow:auto;margin:0;display:none"></pre>
    <div class="row" style="justify-content:flex-end;gap:8px;margin-top:6px">
      <button class="ghost" id="upClose" onclick="closeUpdate()">Close</button>
      <button class="go" id="upGo" onclick="updateGo()" style="display:none">Update now</button></div>
  </div></div>
<div class="modal" id="officialDlg" style="z-index:90">
  <div class="dlg" role="alertdialog" aria-modal="true" aria-labelledby="ofTitle" style="width:560px">
    <h3 id="ofTitle">This isn’t the original AI Suite</h3>
    <div class="note" id="ofText"></div>
    <div class="note">The original is free for anyone to use, and published only at <b id="ofUrl"></b>.</div>
    <div class="row" style="justify-content:flex-end;gap:8px;margin-top:6px">
      <button class="ghost" onclick="officialQuit()">Quit</button>
      <button class="go" id="ofAgree" onclick="officialAgree()">I understand this isn’t the original</button></div>
  </div></div>
<div class="modal" id="exportDlg" onclick="if(event.target===this)closeExport()">
  <div class="dlg" role="dialog" aria-label="Give AI Suite to someone" style="width:620px">
    <h3>Give AI Suite to someone</h3>
    <div class="note">Saves one install file made from this copy — the version you’re running now,
      <b id="xVer">…</b> — to hand over on a USB stick, by email or in a shared folder. It works on Windows,
      macOS and Linux. Nothing private goes in: no chats, settings, keys, models, or the hosts on your network.</div>
    <div class="sec">What to give</div>
    <div class="found">
      <label class="host on"><input type="radio" name="xKind" value="full" checked onchange="fillExport()">
        <span class="hn">The whole app</span><span class="ha">chat, pictures, Visual Builder, sharing</span></label>
      <label class="host"><input type="radio" name="xKind" value="host" onchange="fillExport()">
        <span class="hn">Only lending a computer’s cards</span><span class="ha">no app, just “Start host”</span></label>
    </div>
    <div class="sec">How they’ll install it</div>
    <div class="found">
      <label class="host on"><input type="radio" name="xHowTo" value="ready" checked onchange="fillExport()">
        <span class="hn">Ready to run</span><span class="ha">nothing to install, no internet · one system</span></label>
      <div class="xsys" id="xSysRow"><select id="xSys" onchange="fillExport()" aria-label="Which system it's for"></select>
        <span class="note" id="xSysNote"></span></div>
      <label class="host"><input type="radio" name="xHowTo" value="small" onchange="fillExport()">
        <span class="hn">Small file</span><span class="ha">they need Python and internet the first time · any system</span></label>
    </div>
    <label class="note xchk" id="xThumbsRow"><input type="checkbox" id="xThumbs">
      <span>Also put in Visual Builder’s template pictures (<span id="xThumbsMb"></span> MB more). Without them its
        templates show without pictures.</span></label>
    <div class="sec">What they do with <span id="xName" style="text-transform:none;letter-spacing:0"></span></div>
    <pre class="xhow" id="xHow"></pre>
    <div class="note xdone" id="xDone" style="display:none"></div>
    <div class="err" id="xMsg"></div>
    <div class="row"><button class="go" id="xSave" onclick="exportSave()">Save install file…</button>
      <button class="ghost" id="xCopy" onclick="copyHow()">Copy instructions</button>
      <button class="ghost" id="xShow" onclick="exportShow()" style="display:none">Show in folder</button>
      <div style="flex:1"></div><button class="ghost" onclick="closeExport()">Close</button></div>
  </div>
</div>
<div class="modal" id="browserDlg" onclick="if(event.target===this)closeBrowserDlg()">
  <div class="dlg" role="dialog" aria-label="AI Suite in your browser" style="width:620px">
    <h3>AI Suite in your browser</h3>
    <div class="note">A side panel next to any page. Point at something or say what you want, and the model you have loaded
      does it: clicking, typing, choosing, reading. It asks first before anything that sends, buys or deletes.</div>
    <div class="sec">1 · Connect</div>
    <div class="found" id="brList"></div>
    <div class="row"><button class="go" id="brConnect" onclick="browserConnect()">Connect</button>
      <button class="ghost" id="brOff" onclick="browserOff(this)" style="display:none">Disconnect</button>
      <span class="state" id="brState"></span></div>
    <div class="sec">2 · Add the extension (once per browser)</div>
    <ol class="shlist">
      <li>Open the browser’s extensions page: <span id="brPages"></span></li>
      <li>Turn on <b>Developer mode</b> there.</li>
      <li>Press <b>Load unpacked</b> and choose this folder:
        <div class="row" style="margin-top:6px"><span class="mono" id="brFolder" style="overflow-wrap:anywhere"></span>
          <button class="link" id="brCopy" onclick="browserCopy()">Copy</button>
          <button class="link" onclick="browserFolder()">Show in folder</button></div></li>
    </ol>
    <div class="sec">3 · Use it</div>
    <div class="note">Press the AI Suite button in the browser’s toolbar (or Alt+Shift+A). Keep this app’s folder where it is: the
      browser starts the helper from it. The helper only runs while the side panel is open.</div>
    <div class="err" id="brMsg"></div>
    <div class="row"><div style="flex:1"></div><button class="ghost" onclick="closeBrowserDlg()">Close</button></div>
  </div>
</div>
<div class="modal" id="foldersDlg" onclick="if(event.target===this)closeFolders()">
  <div class="dlg" role="dialog" aria-label="Folders on this computer" style="width:620px">
    <h3>Folders on this computer</h3>
    <div class="note">Where each kind of data is kept here. Open shows it in your file manager.</div>
    <div class="found" id="folderList"></div>
    <div class="err" id="folderMsg"></div>
    <div class="row"><button class="ghost" onclick="closeFolders()">Close</button></div>
  </div>
</div>
<div class="modal" id="shareDlg" onclick="if(event.target===this)shareCancel()">
  <div class="dlg" role="alertdialog" aria-modal="true" aria-labelledby="shTitle" style="width:620px">
    <h3 id="shTitle">Share this computer on your network?</h3>
    <div class="note">While AI Suite is open, other computers on your home or office network can pair with this one
      and use its graphics cards and AI models. This is exactly what that turns on.</div>
    <div class="sec">What it opens</div>
    <ul class="shlist">
      <li><b>Encrypted HTTPS connections on port <span class="mono" id="shPort">47800</span></b>. Until now the host
        server only answers this computer. Shared, it also answers other computers<span id="shAddr"></span>.
        Everything is encrypted (TLS 1.2 or newer, this computer’s own certificate), and plain http from the
        network is refused.</li>
      <li><b>One more HTTPS port per picture engine</b>, from <span class="mono" id="shDoors">9188</span> up, while
        ComfyUI runs here for someone. Each one wants a paired computer’s key.</li>
      <li><b>Discovery on UDP port <span class="mono" id="shDisc">47801</span></b>. It answers “who’s a host?” with
        this computer’s name, system, version and public security code. Nothing secret.</li>
      <li>Only addresses on private networks get an answer (192.168.x.x, 10.x.x.x and the like). Anything from the
        internet is refused, even if your router forwards a port.</li>
    </ul>
    <div class="sec">Who can use it</div>
    <ul class="shlist">
      <li><b>Only computers you pair.</b> You make a 6-digit code in Host settings › Computers. Each computer gets
        its own key, and you can remove it there any time. Before pairing, a computer can only see this computer’s
        name, system and version.</li>
      <li><b>Paired computers can</b> make pictures on your cards (taking turns), chat with your chat models, and
        download image models here (you can turn that off in Host settings › Settings). They share this computer’s
        Bootleg Claude axioms, dogmas and look, and can change them. ComfyUI’s page also shows them what ComfyUI
        has made on a card, your pictures included.</li>
      <li><b>They can’t</b> browse your files, read your chats, change this host’s settings, or add or remove chat
        models.</li>
    </ul>
    <div class="sec">On this computer</div>
    <ul class="shlist">
      <li>If your system asks whether Python may accept network connections, allow it. On Windows, tick
        <b>Private networks</b> only.</li>
      <li>It stops when you untick the box or close AI Suite.</li>
    </ul>
    <div class="row" style="justify-content:flex-end;gap:8px;margin-top:6px">
      <button class="ghost" onclick="shareCancel()">Cancel</button>
      <button class="go" id="shGo" onclick="shareGo()">Share this computer</button></div>
  </div>
</div>
<div class="modal" id="welcomeDlg">
  <div class="dlg" role="dialog" aria-label="Welcome to AI Suite">
    <h3>Welcome to AI Suite</h3>
    <div class="note">Make pictures and chat with AI on this computer's graphics cards, or on another computer's on
      your network. Pick what fits — you can change any of it later (the switcher at the top, Host settings).</div>
    <div class="sec">This computer</div>
    <div class="note" id="wComfy"></div>
    <div class="note" id="wOllama"></div>
    <div class="sec">How will you use it?</div>
    <div class="found">
      <div class="host" onclick="welcomeUse()"><span class="hn">Use another computer’s cards</span>
        <span class="ha">pair with a host on your network</span></div>
      <div class="host" onclick="welcomeShare()"><span class="hn">Share this computer’s cards</span>
        <span class="ha">others on your network can use them</span></div>
      <div class="host" onclick="welcomeDone()"><span class="hn">Just this computer for now</span></div>
    </div>
    <div class="err" id="wMsg"></div>
  </div>
</div>
<div class="modal" id="addDlg" onclick="if(event.target===this)closeAdd()">
  <div class="dlg" role="dialog" aria-label="Add a host on my network">
    <h3>Add a host on my network</h3>
    <div class="note">A host is another computer running AI Suite with “Share this computer on my network” ticked.
      On that computer open <b>Host settings › Computers</b> and make a pairing code.</div>
    <div class="sec">Hosts found <button class="link" id="scanBtn" onclick="scan()">Look again</button></div>
    <div class="found" id="found"></div>
    <div class="sec">Or type its address</div>
    <input id="addr" placeholder="192.168.1.20 or studio.local" spellcheck="false" autocomplete="off">
    <div class="sec">Pairing code</div>
    <input id="code" placeholder="6 digits, e.g. 123456" inputmode="numeric" maxlength="9" autocomplete="off">
    <div class="err" id="addMsg"></div>
    <div class="row"><button class="go" id="pairBtn" onclick="doPair()">Add host</button>
      <button class="ghost" onclick="closeAdd()">Cancel</button></div>
  </div>
</div>
<script>
__THEMES__
function byId(i){ return document.getElementById(i); }
function api(){ return window.pywebview && window.pywebview.api; }
function applyTheme(t){
  const p=Object.assign({}, THEMES[t.name]||{}, t.custom||{});
  THEME_VARS.forEach(function(k){ if(p[k]) document.documentElement.style.setProperty('--'+k, p[k]); });
}
function setState(el, state, note, runningText){
  // A note on a running engine is a problem worth reading (e.g. a stop that didn't happen).
  el.className='state'+(state==='running' ? (note ? ' bad' : ' on') : '');
  el.textContent='';
  if(state==='starting' || state==='stopping'){
    const s=document.createElement('span'); s.className='spin'; el.appendChild(s);
    el.appendChild(document.createTextNode(note||''));
  } else if(state==='running') el.textContent=note||runningText;
  else el.textContent=note||'';
}
// ---- the target (the switcher's choice) ----
let SEL=null, TARGETS=[], SHARE=false;
function T(id){ return TARGETS.find(function(t){ return t.id===(id||SEL); }) || null; }
function tLabel(id){ const t=T(id); return t ? t.label : 'the host'; }
// Mid-sentence: "on this computer", "on Mac Studio".
function onWhere(id){ const t=T(id); return !t ? 'the host' : t.kind==='local' ? 'this computer' : t.label; }
function loadTargets(then){
  api().targets().then(function(r){
    TARGETS=(r && r.targets) || []; SHARE=!!(r && r.share);
    const had=SEL; SEL=(r && r.selected) || (TARGETS[0] && TARGETS[0].id) || null;
    if(SHARE) loadOwner(); else OWNER=null;
    fillTargets(); renderTarget();
    if(had!==SEL || then==='gpus') loadGpus();
    if(typeof then==='function') then();
  });
}
function fillTargets(){
  const s=byId('target'); s.innerHTML='';
  TARGETS.forEach(function(t){
    const o=new Option(t.kind==='local' ? 'This computer' : t.label+(t.kind==='http' ? ' — on my network' : ''), t.id);
    if(t.address) o.title=t.address;
    s.add(o);
  });
  const sep=new Option('──────────', ''); sep.disabled=true; s.add(sep);
  s.add(new Option('Add a host on my network…', '__add__'));
  s.value=SEL||'';
}
function pickTarget(sel){
  const v=sel.value;
  if(v==='__add__'){ sel.value=SEL||''; openAdd(); return; }
  if(!v || v===SEL) return;
  sel.disabled=true;
  api().select_target(v).then(function(r){
    sel.disabled=false;
    if(!r || !r.ok){ sel.value=SEL||''; note('bad', (r && (r.message||r.error)) || 'Couldn\'t switch.'); return; }
    SEL=r.selected; note('', '');
    renderTarget(); loadGpus();
  });
}
function note(kind, text){ const s=byId('targetState'); s.className='state'+(kind==='bad' ? ' bad' : kind==='ok' ? ' on' : ''); s.textContent=text||''; }
function renderTarget(){
  const t=T(); if(!t) return;
  byId('hostBtn').style.display = t.owner && t.kind!=='http' ? '' : 'none';
  byId('shareBox').style.display = t.kind==='local' ? '' : 'none';
  byId('foldersBtn').style.display = t.kind==='local' ? '' : 'none';
  byId('share').checked=SHARE;
  const f=byId('forgetBtn'); f.style.display = t.kind==='http' ? '' : 'none'; disarm(f);
  const w='· '+(t.kind==='local' ? 'This computer' : t.label);
  byId('comfyWhere').textContent=w; byId('vbWhere').textContent=w;
  byId('comfyFacts').textContent = t.kind==='ssh'
    ? 'Runs on '+t.label+'\'s graphics. Closing its window shuts it down there (unless something else there still uses it), so the chat models get the memory back.'
    : t.kind==='local' ? 'Runs on this computer\'s graphics card (pick it on the Visual Builder card). Closing its window stops it, unless another computer on your network is using it.'
    : 'Runs on '+t.label+'\'s graphics card, through your network. Closing its window stops it there (unless it was already running).';
  byId('vbWhat').textContent='Pick what you want to make — images, photo edits, video, music, 3D. It downloads what\'s needed to '
    +onWhere()+' and opens a simple app.';
  byId('foot').textContent = t.kind==='local'
    ? 'Apps on this computer start when you open them and stop when you close them — nothing keeps running after AI Suite closes.'
    : 'Apps run on '+t.label+'; this computer only shows them. Closing a window stops what it started there.';
  const e=ENG[SEL]||{state:'stopped', note:'', dev:''};
  showEngine(e.state, e.note, e.dev);
  chatFacts();
  renderShare(); renderStrip();
}
// ---- engines: one state per host, shown for the selected one ----
const ENG={};
let comfy='stopped';
function showEngine(state, note, dev){
  comfy=state;
  const t=T(), where=t ? (t.kind==='local' ? 'this computer' : t.label) : 'the host';
  const b=byId('comfyBtn');
  b.disabled = state==='starting' || state==='stopping';
  b.textContent = state==='running' ? 'Show' : 'Open';
  byId('comfyStop').style.display = (state==='running' || state==='running_elsewhere') ? '' : 'none';
  byId('vbStop').style.display = state==='running' ? '' : 'none';
  const run='Running on '+(dev && t && t.kind==='local' ? dev : where);
  // A Stop waiting for its second press keeps its question on screen.
  const cAsk=byId('comfyStop')._armed, vAsk=byId('vbStop')._armed;
  if(!cAsk) setState(byId('comfyState'), state, note, run);
  if(!vAsk) setState(byId('vbState'), state, note, run);
  if(state==='running_elsewhere' && !cAsk) byId('comfyState').textContent=note||'Running on '+where+' (not open here)';
}
// Pushed from Python whenever an engine starts or stops.
function engineState(nodeId, state, note, dev){
  ENG[nodeId]={state:state, note:note||'', dev:dev||''};
  if(nodeId===SEL) showEngine(state, note, dev);
}
function openChat(){
  const b=byId('chatBtn'); b.disabled=true;
  api().open_chat().then(function(r){
    b.disabled=false;
    byId('chatState').textContent = r && r.already ? 'Already open — check your taskbar' : 'Opening…';
    setTimeout(refresh, 2500);
  });
}
function openComfy(card){
  const id=SEL, before=(ENG[id]||{state:'stopped', note:'', dev:''});
  if(comfy!=='running') engineState(id, 'starting', 'Starting ComfyUI on '+onWhere(id)+'…', '');
  api().open_comfy(id, card||null).then(function(r){
    if(r && r.ok===false) engineState(id, 'stopped', r.message || r.error || 'Couldn\'t open ComfyUI.', '');
    // In line for the card (a LAN host that shares its cards): its window waits, then opens ComfyUI by itself.
    else if(r && r.waiting) engineState(id, before.state==='starting' ? 'stopped' : before.state, r.message||'', before.dev);
    else if(r && r.looking) engineState(id, 'running', r.message||'', (ENG[id]||{}).dev||'');
    else if(r && r.already && (ENG[id]||{}).state!=='running') engineState(id, 'running', '', (ENG[id]||{}).dev||'');
    setTimeout(refresh, 1000);
  });
}
// Stop stops ComfyUI for everyone. When someone else uses it, the first press only asks
// ("Bootleg Claude is using it — stop it for everyone?"); pressing again within 8 s stops it.
function disarmStop(b){ clearTimeout(b._t); b._armed=0; b.classList.remove('armed'); b.textContent='Stop'; }
function askStop(b, call, stateId){
  const id=SEL;
  if(b._armed){
    if(Date.now()-b._armed<500) return;
    const asked=b._for; disarmStop(b);
    if(asked===id){ call(id, true); return; }
    // The question was about the host picked before: ask about this one instead.
  }
  b.disabled=true;
  call(id, false).then(function(r){
    b.disabled=false;
    if(id!==SEL) return;
    const s=byId(stateId);
    if(r && r.confirm){
      b._armed=Date.now(); b._for=id; b.classList.add('armed'); b.textContent='Stop for everyone';
      s.className='state bad'; s.textContent=r.message||'Someone else is using it — stop it for everyone?';
      b._t=setTimeout(function(){
        disarmStop(b); const e=ENG[SEL]||{state:'stopped', note:'', dev:''}; showEngine(e.state, e.note, e.dev);
      }, 8000);
    } else if(r && r.ok===false){ s.className='state bad'; s.textContent=r.message||r.error||'Couldn\'t stop it.'; }
  });
}
function stopComfy(){ askStop(byId('comfyStop'), function(id, yes){ return api().stop_comfy(id, yes); }, 'comfyState'); }
function stopNode(){ askStop(byId('vbStop'), function(id, yes){ return api().stop_node(id, yes); }, 'vbState'); }
function openBuilder(){
  const id=SEL, b=byId('vbBtn'), s=byId('vbState'); b.disabled=true;
  api().open_builder(id).then(function(r){ b.disabled=false;
    if(id!==SEL) return;
    if(r && r.ok===false){ s.className='state bad'; s.textContent=r.message||r.error||'Couldn\'t open it.'; }
    else if(r && r.already && comfy!=='running'){ s.className='state'; s.textContent='Already open — check your taskbar'; } });
}
// ---- Host settings, sharing, removing a host ----
function hostSettings(){
  const id=SEL, b=byId('hostBtn'); b.disabled=true;
  const s=byId('targetState'); s.className='state'; s.innerHTML='';
  const sp=document.createElement('span'); sp.className='spin'; s.appendChild(sp);
  s.appendChild(document.createTextNode('Opening the settings of '+onWhere(id)+'…'));
  api().host_settings(id).then(function(r){
    b.disabled=false;
    if(!r || r.ok===false) note('bad', (r && (r.message||r.error)) || 'Couldn\'t open the host settings.');
    else note('', r.note || '');
  });
}
// Pushed from Python when host settings that had to wait (a stop still under way) are open, or couldn't be.
function hostSettingsDone(r){
  if(!r || r.ok===false) note('bad', (r && (r.message||r.error)) || 'Couldn\'t open the host settings.');
  else note('', r.note || '');
}
function setShare(box){
  // (Turning sharing on first shows what it opens; it starts only from that box's "Share this computer".)
  if(box.checked){ box.checked=false; askShare(); return; }
  applyShare(box, false);
}
function applyShare(box, want){
  box.checked=want; box.disabled=true;
  note('', want ? 'Sharing this computer…' : 'Stopping sharing…');
  api().set_share(want).then(function(r){ box.disabled=false; shareDone(r); });
}
// "Share this computer on my network": the box saying what it turns on (this computer's own ports and
// address), with Cancel; `then` runs after it was turned on (the welcome's "Share this computer's cards").
let SHARE_THEN=null;
function askShare(then){
  SHARE_THEN=then || null;
  byId('shGo').disabled=false;
  byId('shareDlg').classList.add('show');
  byId('shGo').focus();
  api().share_facts().then(function(f){
    if(!f || f.ok===false) return;
    byId('shPort').textContent=f.port; byId('shDoors').textContent=f.doors_from; byId('shDisc').textContent=f.discovery;
    const a=byId('shAddr'); a.textContent='';
    if(f.address){
      a.appendChild(document.createTextNode(', at '));
      const m=document.createElement('span'); m.className='mono'; m.textContent='https://'+f.address+':'+f.port; a.appendChild(m);
    }
  });
}
function shareCancel(){ SHARE_THEN=null; byId('shareDlg').classList.remove('show'); }
function shareGo(){
  const then=SHARE_THEN; SHARE_THEN=null;
  byId('shGo').disabled=true; byId('shareDlg').classList.remove('show');
  applyShare(byId('share'), true);
  if(then) then();
}
document.addEventListener('keydown', function(e){
  if(e.key==='Escape' && byId('shareDlg').classList.contains('show')) shareCancel();
});
// The answer to a click, or (pushed from Python) the outcome of a change that finished in the background.
function shareDone(r){
  SHARE=!!(r && r.share); byId('share').checked=SHARE;
  if(SHARE && !(r && r.pending)) loadOwner(); else if(!SHARE){ OWNER=null; renderStrip(); }
  if(T() && T().kind!=='local') return;
  if(!r || r.ok===false) note('bad', (r && (r.message||r.error)) || 'Couldn\'t change that.');
  else note(r.warn ? 'bad' : (SHARE && !r.pending) ? 'ok' : '', r.message || '');
}
// Pushed from Python when sharing couldn't be turned back on at start-up.
function shareProblem(msg){ if(T() && T().kind==='local') note('bad', 'Couldn\'t share this computer: '+msg); }
function disarm(b){ clearTimeout(b._t); b._armed=0; b.classList.remove('armed'); b.textContent='Remove this host'; }
function forgetHost(b){
  const id=SEL, t=T(id); if(!t) return;
  if(!b._armed){
    b._armed=Date.now(); b.classList.add('armed'); b.textContent='Remove '+t.label+'?';
    b._t=setTimeout(function(){ disarm(b); }, 4000); return;
  }
  if(Date.now()-b._armed<500) return;
  disarm(b); b.disabled=true;
  api().forget_host(id).then(function(r){
    b.disabled=false;
    if(!r || r.ok===false){ note('bad', (r && (r.message||r.error)) || 'Couldn\'t remove it.'); return; }
    note('', t.label+' was removed. Add it again any time with a new code.');
    loadTargets('gpus');
  });
}
// ---- "Folders": where This computer keeps each kind of data ----
function openFolders(){
  const box=byId('folderList'); box.textContent=''; byId('folderMsg').textContent='';
  const w=document.createElement('div'); w.className='note'; w.textContent='Looking…'; box.appendChild(w);
  byId('foldersDlg').classList.add('show');
  api().local_folders().then(function(r){
    box.textContent='';
    ((r && r.folders) || []).forEach(function(f){
      const row=document.createElement('div'); row.className='host'; row.style.cursor='default';
      row.style.alignItems='flex-start';
      const txt=document.createElement('div'); txt.style.minWidth='0'; txt.style.flex='1';
      const n=document.createElement('div'); n.className='hn'; n.textContent=f.label;
      const what=document.createElement('div'); what.className='note'; what.textContent=f.what;
      const p=document.createElement('div'); p.className='ha'; p.style.marginLeft='0'; p.style.wordBreak='break-all';
      p.textContent=f.path ? f.path+(f.exists ? '' : '  (not made yet)') : 'Not set up on this computer';
      txt.appendChild(n); txt.appendChild(what); txt.appendChild(p);
      const b=document.createElement('button'); b.className='ghost'; b.textContent='Open'; b.disabled=!f.exists;
      b.onclick=function(){ byId('folderMsg').textContent='';
        api().open_local_folder(f.key).then(function(x){ if(!x || x.ok===false) byId('folderMsg').textContent=(x && (x.message||x.error)) || 'Couldn’t open it.'; }); };
      row.appendChild(txt); row.appendChild(b); box.appendChild(row);
    });
    if(!box.children.length) box.textContent='Couldn’t read this computer’s folders.';
  });
}
function closeFolders(){ byId('foldersDlg').classList.remove('show'); }
// ---- "Give AI Suite to someone…": one install file made from this copy, with how to install it ----
let XINFO=null;
function openExport(){
  XINFO=null; byId('xMsg').textContent=''; byId('xDone').style.display='none'; byId('xShow').style.display='none';
  byId('xVer').textContent='…'; byId('xHow').textContent='Reading this copy…'; byId('xSave').disabled=true;
  byId('exportDlg').classList.add('show');
  api().export_info().then(function(r){
    if(!r || r.ok===false){ byId('xHow').textContent=''; byId('xMsg').textContent=(r && (r.message||r.error)) || 'Couldn’t read this copy.'; return; }
    XINFO=r;
    const sel=byId('xSys'); sel.textContent='';
    (r.ready||[]).forEach(function(t){
      const o=document.createElement('option'); o.value=t.key; o.textContent=t.label+(t.mine ? ' (like this computer)' : '');
      sel.appendChild(o);
    });
    if(!(r.ready||[]).length){ document.querySelector('input[name="xHowTo"][value="small"]').checked=true; }
    fillExport();
  });
}
// The system the ready-to-run file is for ('' = the small file that needs Python).
function xReady(){
  const c=document.querySelector('input[name="xHowTo"]:checked');
  return (c && c.value==='ready') ? (byId('xSys').value||'') : '';
}
// Called from Python while a ready-to-run file is made (downloads the first time, then packing).
function exportProgress(t){
  const b=byId('xSave'); if(!b.disabled) return;
  b.textContent=''; const s=document.createElement('span'); s.className='spin'; b.appendChild(s);
  b.appendChild(document.createTextNode(t));
}
function xHost(){ const c=document.querySelector('input[name="xKind"]:checked'); return !!c && c.value==='host'; }
function fillExport(){
  document.querySelectorAll('#exportDlg .host').forEach(function(h){ h.classList.toggle('on', !!h.querySelector('input:checked')); });
  if(!XINFO) return;
  const host=xHost(), ready=xReady();
  const ch=((XINFO.choices||{})[ready]||{})[host ? 'host' : 'full'];
  byId('xSysRow').style.display=ready || document.querySelector('input[name="xHowTo"][value="ready"]').checked ? '' : 'none';
  const t=(XINFO.ready||[]).find(function(x){ return x.key===ready; });
  byId('xSysNote').textContent = !t ? '' :
    'About '+(host ? t.host_mb : t.mb)+' MB. '+(t.here ? 'Everything for it is on this computer already.'
      : 'The first time, this computer downloads its Python and libraries (needs internet), then keeps them.');
  byId('xVer').textContent=host ? XINFO.host_version : XINFO.version;
  byId('xName').textContent=ch ? ch.name : (host ? XINFO.host_name : XINFO.name);
  byId('xThumbsRow').style.display=(!host && XINFO.thumbs) ? '' : 'none';
  byId('xThumbsMb').textContent=XINFO.thumbs_mb;
  byId('xHow').textContent=ch ? ch.steps : (host ? XINFO.host_instructions : XINFO.instructions);
  byId('xDone').style.display='none'; byId('xShow').style.display='none';
  byId('xSave').disabled=!XINFO.complete;
  byId('xMsg').textContent=XINFO.complete ? '' : 'This copy is missing files, so it can’t make an install file: '+(XINFO.missing||[]).join(', ');
}
function exportSave(){
  const b=byId('xSave'); if(b.disabled) return;
  b.disabled=true; b.innerHTML='<span class="spin"></span>Saving…';
  byId('xMsg').textContent=''; byId('xDone').style.display='none'; byId('xShow').style.display='none';
  api().export_package(xHost(), byId('xThumbs').checked, xReady()).then(function(r){
    b.disabled=false; b.textContent='Save install file…';
    if(!r || r.cancelled) return;
    if(r.ok===false){ byId('xMsg').textContent=r.message||r.error||'Couldn’t make the install file.'; return; }
    const d=byId('xDone');
    d.textContent='Saved '+r.name+' ('+r.size_mb+' MB) in '+r.folder+'. Hand over that one file with the instructions above.';
    d.style.display='';
    byId('xName').textContent=r.name; byId('xHow').textContent=r.instructions;
    byId('xShow').style.display='';
  });
}
function exportShow(){
  api().open_export_folder().then(function(r){
    if(!r || r.ok===false) byId('xMsg').textContent=(r && (r.message||r.error)) || 'Couldn’t open the folder.'; });
}
function copyHow(){
  const t=byId('xHow').textContent, b=byId('xCopy');
  const ok=function(){ b.textContent='Copied'; setTimeout(function(){ b.textContent='Copy instructions'; }, 1600); };
  // (the window's own clipboard may be refused: then this computer's clipboard tool, through Python)
  const fallback=function(){
    api().copy_text(t).then(function(r){
      if(r && r.ok) ok(); else byId('xMsg').textContent=(r && (r.message||r.error)) || 'Couldn’t copy them: select the instructions and copy them yourself.';
    });
  };
  try{ if(navigator.clipboard && navigator.clipboard.writeText){ navigator.clipboard.writeText(t).then(ok, fallback); return; } }
  catch(e){}
  fallback();
}
function closeExport(){ byId('exportDlg').classList.remove('show'); }
// ---- "In your browser…": the side panel for Edge, Chrome and the like (browser_setup.py) ----
function brErr(r, or_){ byId('brMsg').textContent = r && r.ok ? '' : (r && (r.message||r.error)) || or_; }
function fillBrowser(r){
  if(!r || !r.ok){ brErr(r, 'Couldn’t look at your browsers.'); return; }
  brErr(r);
  const l=byId('brList'), pages=byId('brPages'); l.textContent=''; pages.textContent='';
  let on=0, have=0;
  r.browsers.forEach(function(b){
    const d=document.createElement('div'); d.className='host'; d.style.cursor='default';
    const n=document.createElement('span'); n.className='hn'; n.textContent=b.name;
    const a=document.createElement('span'); a.className='ha';
    a.textContent=b.connected ? 'Connected' : b.elsewhere ? 'Connected to another copy of AI Suite' : 'Not connected';
    if(b.connected){ if(b.installed) on++; a.style.color='var(--ok)'; }
    d.appendChild(n); d.appendChild(a); l.appendChild(d);
    if(!b.installed) return;
    have++;
    const k=document.createElement('button'); k.className='link'; k.style.marginRight='6px'; k.textContent=b.name;
    k.onclick=function(){ api().browser_page(b.id).then(function(x){ brErr(x, 'Couldn’t open '+b.name+'.'); }); };
    pages.appendChild(k);
  });
  if(!have){
    const d=document.createElement('div'); d.className='note';
    d.textContent='No browser this works with was found here. It needs Edge, Chrome, Brave, Vivaldi or Chromium.';
    l.appendChild(d);
  }
  byId('brConnect').style.display = have ? '' : 'none';
  byId('brConnect').textContent = on && on>=have ? 'Connect again' : 'Connect';
  byId('brConnect').className = on && on>=have ? 'ghost' : 'go';
  byId('brOff').style.display = on ? '' : 'none';
  byId('brFolder').textContent=r.folder;
}
function openBrowserDlg(){
  byId('brState').textContent=''; byId('brMsg').textContent='';
  byId('browserDlg').classList.add('show');
  api().browser_status().then(fillBrowser);
}
function browserConnect(){
  const b=byId('brConnect'); b.disabled=true; byId('brState').textContent='Connecting…';
  api().browser_connect().then(function(r){
    b.disabled=false; byId('brState').textContent = r && r.ok ? 'Connected. Now step 2.' : ''; fillBrowser(r);
  });
}
function browserOff(b){
  b.disabled=true;
  api().browser_disconnect().then(function(r){ b.disabled=false; byId('brState').textContent = r && r.ok ? 'Disconnected. Remove the extension in the browser too if you’re done with it.' : ''; fillBrowser(r); });
}
function browserFolder(){ api().browser_folder().then(function(r){ brErr(r, 'Couldn’t open the folder.'); }); }
function browserCopy(){
  const b=byId('brCopy');
  api().copy_text(byId('brFolder').textContent).then(function(r){ if(r && r.ok){ b.textContent='Copied'; setTimeout(function(){ b.textContent='Copy'; }, 1500); } else brErr(r, 'Couldn’t copy it.'); });
}
function closeBrowserDlg(){ byId('browserDlg').classList.remove('show'); }
// ---- the welcome panel (a fresh copy's first start; "Set up this computer…" opens it again) ----
let WELCOME=null;
function wLink(text, fn){ const b=document.createElement('button'); b.className='link'; b.textContent=text; b.onclick=fn; return b; }
function fillWelcome(r){
  const c=byId('wComfy'); c.textContent='';
  if(r.comfy){
    c.appendChild(document.createTextNode('Pictures (ComfyUI): ready — '+r.comfy_root+'. '));
    c.appendChild(wLink('Use another folder…', welcomePick));
  } else {
    c.appendChild(document.createTextNode('Pictures (ComfyUI): not on this computer — only needed to make pictures here or share its card. '));
    c.appendChild(wLink(r.os==='windows' ? 'Get ComfyUI (portable)' : 'Get ComfyUI', function(){
      api().open_link(r.os==='windows' ? 'https://github.com/comfyanonymous/ComfyUI/releases'
                                       : 'https://github.com/comfyanonymous/ComfyUI#manual-install-windows-linux'); }));
    c.appendChild(document.createTextNode(' · '));
    c.appendChild(wLink('It’s in another folder…', welcomePick));
  }
  const o=byId('wOllama'); o.textContent='';
  if(r.ollama) o.textContent='Chat (Ollama): ready.';
  else {
    o.appendChild(document.createTextNode('Chat (Ollama): not on this computer — only needed to chat here or share chat. '));
    o.appendChild(wLink('Get Ollama', function(){ api().open_link('https://ollama.com/download'); }));
  }
}
function loadWelcome(force){
  api().first_run().then(function(r){
    if(!r || (!r.show && !force)) return;
    WELCOME=r; byId('wMsg').textContent=''; fillWelcome(r); byId('welcomeDlg').classList.add('show');
  });
}
function welcomePick(){
  byId('wMsg').textContent='';
  api().pick_comfy_folder().then(function(r){
    if(r && r.ok){ WELCOME.comfy=true; WELCOME.comfy_root=r.comfy_root; fillWelcome(WELCOME); loadGpus(); }
    else if(r && !r.cancelled) byId('wMsg').textContent=r.message||r.error||'Couldn’t use that folder.';
  });
}
function welcomeClose(){ api().first_run_done(); byId('welcomeDlg').classList.remove('show'); }
function welcomeDone(){ welcomeClose(); }
function welcomeUse(){ welcomeClose(); openAdd(); }
function welcomeShare(){
  // (sharing is for This computer: switch to it first, tick "Share this computer on my network", then open
  // its Host settings - which card does what, its models, pairing codes for the other computers)
  const lid=WELCOME && WELCOME.local_id;
  welcomeClose();
  const go=function(){ if(!byId('share').checked) askShare(hostSettings); else hostSettings(); };
  if(lid && SEL!==lid) api().select_target(lid).then(function(){ loadTargets(go); }); else go();
}
// ---- "Add a host on my network…" ----
let PICKED=null;
function openAdd(){
  byId('addMsg').textContent=''; byId('code').value=''; PICKED=null;
  byId('addDlg').classList.add('show'); scan();
  setTimeout(function(){ byId('code').focus(); }, 50);
}
function closeAdd(){ byId('addDlg').classList.remove('show'); }
function scan(){
  const box=byId('found'), b=byId('scanBtn'); box.innerHTML=''; b.disabled=true;
  const w=document.createElement('div'); w.className='note';
  const sp=document.createElement('span'); sp.className='spin'; w.appendChild(sp);
  w.appendChild(document.createTextNode('Looking for hosts on your network…')); box.appendChild(w);
  api().discover_hosts().then(function(r){
    b.disabled=false; box.innerHTML='';
    const hosts=(r && r.hosts) || [];
    if(!hosts.length){
      const n=document.createElement('div'); n.className='note';
      n.textContent=(r && r.error) || 'No hosts answered. Check that the other computer has AI Suite open with sharing ticked — or type its address below.';
      box.appendChild(n); return;
    }
    hosts.forEach(function(h){
      const row=document.createElement('div'); row.className='host';
      const n=document.createElement('span'); n.className='hn'; n.textContent=h.name; row.appendChild(n);
      if(h.paired){ const p=document.createElement('span'); p.className='note'; p.textContent='already added'; row.appendChild(p); }
      const a=document.createElement('span'); a.className='ha'; a.textContent=(h.os ? h.os+' · ' : '')+h.address; row.appendChild(a);
      row.onclick=function(){
        Array.prototype.forEach.call(box.children, function(c){ c.classList.remove('on'); });
        row.classList.add('on'); PICKED=h; byId('addr').value=h.url.replace(/^http:\/\//,'');
        byId('code').focus();
      };
      box.appendChild(row);
    });
    if(hosts.length===1 && !byId('addr').value) box.firstChild.onclick();
  });
}
function doPair(){
  const addr=byId('addr').value.trim(), code=byId('code').value.trim(), m=byId('addMsg'), b=byId('pairBtn');
  if(!addr){ m.textContent='Pick a host above, or type its address.'; return; }
  if(!/^\d{6}$/.test(code.replace(/[\s-]/g,''))){ m.textContent='Type the 6-digit code from the host\'s settings (Clients).'; return; }
  b.disabled=true; m.textContent='';
  api().pair_host(addr, code, '').then(function(r){
    b.disabled=false;
    if(!r || r.ok===false){ m.textContent=(r && (r.message||r.error)) || 'Couldn\'t add it.'; return; }
    closeAdd(); note('ok', 'Added '+r.label+' — new apps run there now.');
    loadTargets('gpus');
  });
}
document.addEventListener('keydown', function(e){
  if(!byId('addDlg').classList.contains('show')) return;
  if(e.key==='Escape') closeAdd();
  else if(e.key==='Enter' && (e.target===byId('code') || e.target===byId('addr'))) doPair();
});
// ---- the hosts' graphics cards (asked once when the hub opens, or on ↻) ----
// Images run on ComfyUI's PyTorch (usable), chat on Ollama (llm_usable): a card can do one and
// not the other. Hosts from before chat engines only say usable, which then stands for both.
function chatOk(d){ return d.llm_usable===undefined ? !!d.usable : !!d.llm_usable; }
function cardLine(d, r){
  const img=!!d.usable, chat=chatOk(d);
  const line=document.createElement('div'); line.className='gpu'+(img || chat ? '' : ' off');
  const b=document.createElement('b'); b.textContent=d.label||d.name||d.id; line.appendChild(b);
  const uses=(d.assigned||[]).filter(function(a){ return a==='image' ? img : a==='llm' ? chat : true; })
    .map(function(a){ return a==='image' ? 'images' : a==='llm' ? 'chat' : a; });
  let what = !(img || chat) ? 'can\'t run AI here' : (uses.length ? 'used for '+uses.join(' + ') : 'not used for AI');
  if(img && d.id===r.default) what+=' · default';
  line.appendChild(document.createTextNode(' — '+what));
  const why=[], two=!img && !chat && d.why && d.llm_why && d.llm_why!==d.why;
  if(!img && d.why) why.push((chat || two ? 'Images: ' : '')+d.why);
  if(!chat && d.llm_why && d.llm_why!==d.why) why.push((img || two ? 'Chat: ' : '')+d.llm_why);
  if(why.length) line.title=why.join('\n'); else if(d.why) line.title=d.why;
  return line;
}
function fillCards(boxId, r){
  const box=byId(boxId); if(!box) return; box.innerHTML='';
  if(!r || r.error){
    const e=document.createElement('div'); e.className='gpu off';
    e.textContent=(r && r.error) || 'Couldn\'t check its graphics cards.'; box.appendChild(e); return;
  }
  (r.all_gpus||[]).forEach(function(d){ box.appendChild(cardLine(d, r)); });
}
function fillPicker(sel, r){
  sel.innerHTML='';
  if(!r || r.error || !(r.gpus||[]).length){
    sel.add(new Option(r && !r.error ? 'No usable graphics card' : 'Graphics cards unknown', ''));
    sel.disabled=true; return;
  }
  const def=(r.all_gpus||[]).find(function(d){ return d.id===r.default; });
  sel.add(new Option('Automatic'+(def ? ' ('+(def.short||def.label)+')' : ''), ''));
  (r.all_gpus||[]).forEach(function(d){
    const ok=(r.gpus||[]).some(function(g){ return g.id===d.id; });
    const o=new Option((d.label||d.name)+(ok ? '' : !d.usable ? (chatOk(d) ? ' — can\'t make images' : ' — can\'t run AI') : ' — not used for images'), d.id);
    o.disabled=!ok; if(d.why) o.title=d.why;
    sel.add(o);
  });
  sel.value = r.device && (r.gpus||[]).some(function(g){ return g.id===r.device; }) ? r.device : '';
  sel.disabled=false;
}
let gpuSeq=0, GPU=null;
function loadGpus(refresh){
  const id=SEL; if(!id) return;
  const seq=++gpuSeq, sel=byId('gpuPick'); sel.disabled=true;
  const sm=byId('summary'); sm.className=''; sm.innerHTML='';
  const sp=document.createElement('span'); sp.className='spin'; sm.appendChild(sp);
  sm.appendChild(document.createTextNode('Checking the graphics cards on '+onWhere(id)+'…'));
  api().node_gpus(id, !!refresh).then(function(r){
    if(seq!==gpuSeq || id!==SEL) return;        // the target changed meanwhile
    GPU=r;
    SHV[id]=(r && r.share) || null; delete SHLOST[id];
    renderShare();
    fillPicker(sel, r);
    fillCards('gpuCards', r);
    sm.innerHTML='';
    if(!r || r.error){ sm.className='bad'; sm.textContent=(r && r.error) || 'Couldn\'t check its graphics cards.'; return; }
    let text=r.summary || 'No graphics cards found';
    if(r.role==='user') text+=' · paired'+(r.can_download===false ? ' · its owner has turned off downloads from other computers' : '');
    sm.textContent=text;
    chatFacts();
  });
}
// Pushed from Python when a card was picked (here or in a Visual Builder window).
function deviceChanged(id, dev){
  if(id!==SEL) return;
  const sel=byId('gpuPick');
  if(Array.prototype.some.call(sel.options, function(o){ return o.value===dev && !o.disabled; })) sel.value=dev;
}
function pickGpu(sel){
  const id=SEL, s=byId('vbState');
  sel.disabled=true;
  api().set_node_device(id, sel.value || null).then(function(r){
    sel.disabled=false;
    if(!r || !r.ok){ s.className='state bad'; s.textContent=(r && (r.message||r.error)) || 'Couldn\'t change the card.'; loadGpus(); return; }
    s.className='state'; s.textContent='New apps will run on '+(r.device ? (r.device.short||r.device.label) : 'the default card')+'.';
  });
}
// ---- GPU sharing (docs/gpu-sharing.md 7.2-7.3) ----
// SHV[node id]: a LAN host's line for its cards (share_summary): from node_gpus, then pushed by the
// host's long-poll, which runs only while this computer has a place in line or a turn there.
// OWNER: this computer's own line while it is shared (the owner's strip), pushed by its long-poll.
// Countdowns are redrawn here against the host's clock (no host call).
const SHV={}, SHLOST={}, SEEN={}, OWWIN={}, CLOSEASK={};
let OWNER=null, OWNERLOST='', OWNERGONE=false, ownerLookAt=0, shTimer=0;
function skewOf(s){ return s && typeof s.now==='number' ? s.now-Date.now()/1000 : 0; }
function secsLeft(t, s){ return t==null ? null : Math.max(0, Number(t)-(Date.now()/1000+skewOf(s))); }
function leftText(t, s){ const x=secsLeft(t, s); return x==null ? '' : x<60 ? 'less than a minute left' : Math.ceil(x/60)+' min left'; }
function clockText(t, s){ const x=Math.round(secsLeft(t, s)||0); return Math.floor(x/60)+':'+String(x%60).padStart(2,'0'); }
// "It's your turn": a short two-note chime. True when it plays; false when audio can't play here yet
// (nothing is scheduled then, and AI Suite plays the system's notification sound instead).
function chime(){
  try{
    const C=window.AudioContext||window.webkitAudioContext; if(!C) return false;
    const ctx=chime.ctx||(chime.ctx=new C());
    if(ctx.state!=='running'){ try{ ctx.resume(); }catch(e){} return false; }
    const t=ctx.currentTime;
    [[784,0],[1175,0.17]].forEach(function(p){
      const o=ctx.createOscillator(), g=ctx.createGain(); o.type='sine'; o.frequency.value=p[0];
      g.gain.setValueAtTime(0.0001,t+p[1]); g.gain.exponentialRampToValueAtTime(0.2,t+p[1]+0.02);
      g.gain.exponentialRampToValueAtTime(0.0001,t+p[1]+0.4); o.connect(g); g.connect(ctx.destination);
      o.start(t+p[1]); o.stop(t+p[1]+0.45);
    });
    return ctx.state==='running';
  }catch(e){ return false; }
}
function sb(text, cls, fn, title){
  const b=document.createElement('button'); b.className='sb'+(cls ? ' '+cls : ''); b.textContent=text;
  if(title) b.title=title; b.onclick=function(){ fn(b); }; return b;
}
function shAct(method, nodeId, card, b){
  b.disabled=true;
  api()[method](nodeId, card).then(function(r){
    b.disabled=false;
    if(r && r.share) SHV[nodeId]=r.share;
    if(nodeId!==SEL) return;
    renderShare();
    if(!r || r.ok===false) note('bad', (r && (r.message||r.error)) || 'Couldn\'t do that just now.');
  });
}
// Where a turn the owner takes back (or gives to someone else) comes back in the line: "first", or "2nd in line" behind
// older hand-backs (back_position / back_ord from share_summary; a summary without them: first).
function backWhere(m){
  return m && Number(m.back_position)>1 && m.back_ord ? m.back_ord+' in line' : 'first';
}
// One line per picture card of a LAN host: "RTX 5070 Ti · Dad's turn · 6 min left · 1 waiting",
// with Reserve this card / Leave the line ("You're 2nd · about 10–20 min") / I'm done.
function guestLine(c, s, nodeId, where){
  const m=c.mine, box=document.createElement('div');
  const row=document.createElement('div'); row.className='sl'+(m ? (m.turn ? ' turn' : ' me') : ''); box.appendChild(row);
  const b=document.createElement('b'); b.textContent=c.name; row.appendChild(b);
  let t;
  // (starting: the host is starting its picture engine for this turn - the time to show up waits for it)
  if(m && m.turn && m.state==='ready' && m.starting) t='It\'s your turn! Starting its picture engine…';
  // (ready_by null: the turn waits for this computer's own start - no countdown)
  else if(m && m.turn && m.state==='ready') t='It\'s your turn! '+(m.ready_by!=null ? 'Start within '+clockText(m.ready_by, s) : 'Open it to start your turn.');
  // (bumping: the owner needs the card - Gaming, Use it now - and this computer is first when it's back; "given": he
  // gave the card to someone else, and this computer is first after their turn. Behind older hand-backs - back_position
  // above 1 -: "then you're 2nd in line when it's back")
  // (problem: the card stopped working - not one of the owner's actions - and the turn is paused, its time owed)
  else if(m && m.turn && m.state==='draining') t=m.bump_why==='given' ? 'the owner gave it to someone else · finishing your last picture, then you\'re '+backWhere(m)+' after their turn'
    : m.bumping ? 'the owner needs it · finishing your last picture, then you\'re '+backWhere(m)+' when it\'s back'
    : m.problem ? 'the card stopped working — your turn is paused; time is owed' : 'finishing your last picture';
  // (clock_paused: its engine starts fresh mid-turn - restarting -, or an owner picture runs on the card: no countdown)
  else if(m && m.turn && m.clock_paused) t='your turn · '+(m.restarting ? 'starting fresh — your clock is paused' : 'your clock is paused');
  else if(m && m.turn) t='your turn'+(c.ends_at!=null ? ' · '+leftText(c.ends_at, s) : '');
  else {
    t=c.text+(c.ends_at!=null ? ' · '+leftText(c.ends_at, s) : '');
    if(c.waiting) t+=' · '+c.waiting+' waiting';
    // (paused while someone's turn still runs: the owner's pause, or the host's why - "Only my VIPs")
    if(c.paused && c.state!=='paused') t+=' · '+(c.pause_text || 'sharing is paused (your place is kept)');
  }
  row.appendChild(document.createTextNode('· '+t));
  if(m && !m.turn){
    const y=document.createElement('span'); y.className='you';
    // parked: it missed its turn with nobody else waiting - the place is kept until "Take my turn". A card the
    // host doesn't share with this computer now (paused, "Only my VIPs"): its why is above, and no estimate.
    if(m.parked) y.textContent='You missed your turn — your place is kept';
    else if(c.state==='paused' || c.pause_why) y.textContent='You\'re '+m.ordinal+' · your place is kept';
    else y.textContent=m.eta_text==='you\'re next' ? 'You\'re next' : 'You\'re '+m.ordinal+' · '+m.eta_text;
    row.appendChild(y);
    if(m.parked) row.appendChild(sb('Take my turn', 'go', function(x){ shAct('share_join', nodeId, c.id, x); },
      'The card is offered to you again'));
    row.appendChild(sb('Leave the line', '', function(x){ shAct('share_leave', nodeId, c.id, x); }));
  } else if(m && m.turn){
    if(m.state==='ready'){
      if(where==='comfy') row.appendChild(sb('Open ComfyUI', 'go', function(){ openComfy(c.id); }));
      else row.appendChild(sb('Open Visual Builder', 'go', function(){ openBuilder(); }));
    }
    if(m.state!=='draining') row.appendChild(sb('I\'m done', '', function(x){ shAct('share_done', nodeId, c.id, x); },
      'End your turn now, so the next person gets the card'));
  } else if(s.counts_as_me){
    row.appendChild(document.createTextNode('· you go first (you count as the owner)'));
  } else if(s.pictures && !s.blocked && c.state!=='error'){
    row.appendChild(sb('Reserve this card', '', function(x){ shAct('share_join', nodeId, c.id, x); },
      'Get in line for this card; AI Suite chimes when it\'s your turn'));
  }
  // The host's latest word on this card ("joined" only repeats the place shown just above; a closing
  // notice is shown once under all the cards; a pause notice only repeats "paused" and the owner's message).
  if(c.note && c.note.text && c.note.kind!=='joined' && c.note.text!==s.closing
     && !(c.paused && c.note.kind==='card_paused' && !c.note.closing)
     && !(m && m.parked && c.note.kind==='missed')){
    const n=document.createElement('div'); n.className='sn'; n.textContent=c.note.text; box.appendChild(n);
  }
  return box;
}
function renderShare(){
  const t=T(), s=t ? SHV[t.id] : null;
  ['comfyShare','vbShare'].forEach(function(id){
    const box=byId(id); if(!box) return; box.innerHTML='';
    if(!t || t.kind!=='http' || !s) return;
    if(s.error){
      // (gone: the host stopped sharing - its own words, or "STUDIO-PC stopped sharing.")
      const e=document.createElement('div'); e.className='sn lost'; e.textContent=s.gone ? s.error : 'Couldn\'t see the line for its cards: '+s.error;
      box.appendChild(e); return;
    }
    (s.cards||[]).forEach(function(c){ box.appendChild(guestLine(c, s, t.id, id==='comfyShare' ? 'comfy' : 'vb')); });
    if(s.closing){ const n=document.createElement('div'); n.className='sn'; n.textContent=s.closing; box.appendChild(n); }
    if(SHLOST[t.id]){ const l=document.createElement('div'); l.className='sn lost'; l.textContent=SHLOST[t.id]; box.appendChild(l); }
    if(s.message){ const m=document.createElement('div'); m.className='smsg'; m.textContent='From the owner: “'+s.message+'”'; box.appendChild(m); }
  });
  shTick();
}
// Redraws while a countdown is on screen: every second for "start within", every 20 s for "min left".
function shTick(){
  clearTimeout(shTimer);
  const t=T(), s=t ? SHV[t.id] : null; let every=0;
  if(t && t.kind==='http' && s && !s.error) (s.cards||[]).forEach(function(c){
    if(c.mine && c.mine.turn && c.mine.state==='ready' && !c.mine.starting && c.mine.ready_by!=null) every=1000;
    else if(c.ends_at!=null && !every) every=20000;
  });
  if(!every && t && t.kind==='local' && SHARE && OWNER && !OWNER.error
     && (OWNER.cards||[]).some(function(c){ return c.ends_at!=null; })) every=20000;
  if(every) shTimer=setTimeout(function(){ renderShare(); renderStrip(); }, every);
}
// Pushed from Python: a LAN host's line changed / it can't be reached / it's this computer's turn.
function shareState(nodeId, s){ SHV[nodeId]=s; delete SHLOST[nodeId]; if(nodeId===SEL) renderShare(); }
function shareLost(nodeId, text){ if(text) SHLOST[nodeId]=text; else delete SHLOST[nodeId]; if(nodeId===SEL) renderShare(); }
// (The hub's chime already played: AI Suite asks chime() and falls back to the system sound.)
function shareYourTurn(nodeId, cardId, text, rang){ note('ok', text); }
// The owner's strip (7.2), while this computer is shared: one row per picture card with Use it now /
// Gaming / Give it back, then Sharing settings; the owner's notices below it, each shown once and held
// back while a card is gaming. It never brings the window forward.
function loadOwner(){
  if(!SHARE){ OWNER=null; OWNERGONE=false; renderStrip(); return; }
  api().owner_share().then(function(r){
    if(r && r.ok!==false){ OWNER=r.share||null; OWNERLOST=''; OWNERGONE=false; }
    renderStrip();
  });
}
function ownerShareState(s){ OWNER=s||null; OWNERLOST=''; OWNERGONE=false; renderStrip(); }
// gone: the strip's long-poll gave up (this computer's host server didn't answer for 10 minutes). The strip
// says so instead of vanishing, and comes back with the next answer: its Check again, or one look when the
// hub gets the focus (at most every 15 s; never a timer).
function ownerShareLost(text, gone){ OWNERLOST=text||''; OWNERGONE=!!gone; renderStrip(); }
window.addEventListener('focus', function(){
  if(!OWNERGONE || !SHARE || Date.now()-ownerLookAt<15000) return;
  ownerLookAt=Date.now(); loadOwner();
});
// Gaming ▾ on a card asks how long (until Done gaming / for 2 hours, as Host settings does); after
// Gaming, "Close your ComfyUI on this card too?" when this computer's own ComfyUI is open on it.
let GAMEASK=null, GAMEASK_T=0, ASKCLOSE=null, PAUSEASK=false, PAUSEASK_T=0;
function gameAsk(card){ GAMEASK=card; clearTimeout(GAMEASK_T); GAMEASK_T=setTimeout(function(){ GAMEASK=null; renderStrip(); }, 10000); renderStrip(); }
// Pause ▾ asks how long (for 1 hour / until Resume), as Host settings does.
function pauseAsk(){ PAUSEASK=true; clearTimeout(PAUSEASK_T); PAUSEASK_T=setTimeout(function(){ PAUSEASK=false; renderStrip(); }, 10000); renderStrip(); }
function ownerAct(card, action, b, minutes){
  b.disabled=true;
  if(action==='gaming'){ GAMEASK=null; clearTimeout(GAMEASK_T); }
  if(action==='pause'){ PAUSEASK=false; clearTimeout(PAUSEASK_T); }
  api().owner_act(card, action, minutes||null).then(function(r){
    b.disabled=false;
    if(r && r.share) OWNER=r.share;
    ASKCLOSE=r && r.ok!==false && r.ask_close ? r.ask_close : (action==='gaming' ? null : ASKCLOSE);
    renderStrip();
    if(T() && T().kind==='local') note(r && r.ok!==false ? 'ok' : 'bad', (r && (r.message||r.error)) || 'Couldn\'t do that.');
  });
}
function closeOwnWindows(card, b, done){
  b.disabled=true;
  api().owner_close_windows(card).then(function(r){
    if(done) done(!!(r && r.ok!==false));
    ASKCLOSE=null; renderStrip();
    if(T() && T().kind==='local') note(r && r.ok!==false ? 'ok' : 'bad', (r && (r.message||r.error)) || 'Couldn\'t close it.');
  });
}
function renderStrip(){
  const box=byId('shareStrip'), t=T();
  const local=!!(t && t.kind==='local' && SHARE), gone=local && OWNERGONE;
  const on=local && !gone && !!(OWNER && !OWNER.error);
  box.innerHTML=''; box.style.display=(on || gone) ? '' : 'none';
  if(gone){
    // (the strip's long-poll gave up: it says so, with a way to look again)
    const gh=document.createElement('div'); gh.className='sr'; box.appendChild(gh);
    const gl=document.createElement('b'); gl.textContent='Sharing'; gh.appendChild(gl);
    const lt=document.createElement('span'); lt.className='lost';
    lt.textContent='· '+(OWNERLOST||'Lost touch with this computer\'s host server.'); gh.appendChild(lt);
    gh.appendChild(sb('Check again', '', function(x){ x.disabled=true; ownerLookAt=Date.now(); loadOwner(); },
      'Look at this computer\'s line again'));
    gh.appendChild(sb('Sharing settings', '', function(){ hostSettings(); }, 'Who can use your cards, VIPs, turns and more'));
    shTick(); return;
  }
  if(!on){ shTick(); return; }
  const cards=OWNER.cards||[];
  const head=document.createElement('div'); head.className='sr'; box.appendChild(head);
  const lab=document.createElement('b'); lab.textContent='Sharing'+(OWNER.paused ? ' (paused)' : ''); head.appendChild(lab);
  if(!cards.length) head.appendChild(document.createTextNode('· no picture card is shared'));
  cards.forEach(function(c, i){
    const row=i ? document.createElement('div') : head;
    if(i){ row.className='sr'; box.appendChild(row); }
    let tx=c.text;
    if(c.ends_at!=null) tx+=' ('+Math.max(1, Math.ceil(secsLeft(c.ends_at, OWNER)/60))+' min)';
    row.appendChild(document.createTextNode((i ? '' : '· ')+c.name+': '+tx+(c.waiting ? ' · '+c.waiting+' waiting' : '')+' ·'));
    (c.buttons||[]).forEach(function(bt){
      if(bt[0]==='gaming' && GAMEASK===c.id){
        row.appendChild(document.createTextNode('Gaming:'));
        row.appendChild(sb('Until I\'m done', 'go', function(x){ ownerAct(c.id, 'gaming', x); },
          'Other people\'s pictures stop and are saved, and the card\'s memory is freed'));
        row.appendChild(sb('For 2 hours', '', function(x){ ownerAct(c.id, 'gaming', x, 120); }));
        row.appendChild(sb('×', '', function(){ GAMEASK=null; renderStrip(); }, 'Cancel'));
      } else if(bt[0]==='gaming'){
        row.appendChild(sb(bt[1]+' ▾', '', function(){ gameAsk(c.id); }));
      } else if(bt[0]==='check_again'){
        row.appendChild(sb(bt[1], '', function(x){ ownerAct(c.id, 'check_again', x); }, 'Read the card again (once a minute)'));
      } else row.appendChild(sb(bt[1], '', function(x){ ownerAct(c.id, bt[0], x); }));
    });
  });
  head.appendChild(document.createTextNode('·'));
  // Pause (docs 3.1): nobody new starts and turns already running finish, on every card; Resume ends it.
  if(OWNER.paused){
    head.appendChild(sb('Resume', 'go', function(x){ ownerAct('all', 'resume', x); }, 'Let the line move again'));
  } else if(PAUSEASK){
    head.appendChild(document.createTextNode('Pause:'));
    head.appendChild(sb('For 1 hour', '', function(x){ ownerAct('all', 'pause', x, 60); },
      'Nobody new starts; turns already running finish'));
    head.appendChild(sb('Until I resume', '', function(x){ ownerAct('all', 'pause', x); }));
    head.appendChild(sb('×', '', function(){ PAUSEASK=false; renderStrip(); }, 'Cancel'));
  } else {
    head.appendChild(sb('Pause ▾', '', function(){ pauseAsk(); }, 'Nobody new starts; turns already running finish'));
  }
  head.appendChild(sb('Sharing settings', '', function(){ hostSettings(); }, 'Who can use your cards, VIPs, turns and more'));
  if(OWNERLOST){ const l=document.createElement('div'); l.className='lost'; l.textContent=OWNERLOST; box.appendChild(l); }
  // Games aren't noticed by themselves yet (a Windows host): the reminder, unless a card is gaming already.
  if(OWNER.games_note && !OWNER.gaming){
    const g=document.createElement('div'); g.className='sn'; g.textContent=OWNER.games_note; box.appendChild(g);
  }
  if(ASKCLOSE){
    const gc=cards.find(function(x){ return x.id===ASKCLOSE.card; });
    if(!gc || gc.state!=='gaming') ASKCLOSE=null;
    else {
      const ac=ASKCLOSE, a=document.createElement('div'); a.className='ask';
      a.appendChild(document.createTextNode(ac.text||'Close your ComfyUI on this card too?'));
      a.appendChild(sb('Close it', 'go', function(x){ closeOwnWindows(ac.card, x); }, 'Closes AI Suite\'s ComfyUI windows on it, so the game gets the memory'));
      a.appendChild(sb('Keep it open', '', function(){ ASKCLOSE=null; renderStrip(); }));
      box.appendChild(a);
    }
  }
  // The owner's notices: each shown once (until dismissed), never while a card is gaming - except "Gaming goes
  // on 30 more minutes" (a timed Gaming ran out while a game still seemed to be running), which is about it.
  // (The "Ask me first" approvals land here too, in a later version.)
  // give_back: about a card held for the owner ("Sam has waited 10 min…", "Stopping its picture engine ended Lina's
  // turn, so the card is yours until you press Give it back"): Give it back on it, and gone once it isn't his.
  // close_window: the card went offline while his own ComfyUI window had its engine open - "Close it" (AI Suite's own
  // windows on that card, as after Gaming) while one is open; once that window has closed, the notice goes - unless the
  // host still says a window of his holds the card (owner_window: another program of his), when it stays without the
  // button. (A window of his outside AI Suite: the notice alone - it says to close that window. suite_window: AI
  // Suite's own; an older summary without it: the host's owner_window.)
  (OWNER.notices||[]).forEach(function(n){
    if(SEEN[n.id] || n.kind==='approval_request' || (OWNER.gaming && n.kind!=='gaming_extended')) return;
    const c=cards.find(function(x){ return x.id===n.card; });
    const gb=!!n.give_back || n.kind==='waiting_on_your_hold';
    if(gb && !(c && c.state==='owner')) return;      // the hold ended meanwhile
    const cw=!!n.close_window && !!(c && ('suite_window' in c ? c.suite_window : c.owner_window));
    // (Close it pressed: hidden until the next look says where it stands - gone, or still held by another window of his)
    if(n.close_window && CLOSEASK[n.id]===OWNER) return;
    if(cw) OWWIN[n.id]=1;
    else if(n.close_window && OWWIN[n.id] && !(c && c.owner_window)){ SEEN[n.id]=1; return; }  // (his window on it closed)
    const a=document.createElement('div'); a.className='ask'; a.appendChild(document.createTextNode(n.text));
    if(gb) a.appendChild(sb('Give it back', 'go', function(x){ SEEN[n.id]=1; ownerAct(n.card, 'give_back', x); }));
    if(cw) a.appendChild(sb('Close it', 'go', function(x){
        CLOSEASK[n.id]=OWNER; closeOwnWindows(n.card, x, function(ok){ if(!ok) delete CLOSEASK[n.id]; }); },
      'Closes AI Suite\'s ComfyUI windows on it, so the next turn starts a fresh ComfyUI'));
    a.appendChild(sb('×', '', function(){ SEEN[n.id]=1; renderStrip(); }, 'Dismiss'));
    box.appendChild(a);
  });
  shTick();
}
let MAC=null;
// The chat card: the Mac's models when the Mac is the target (from the status check), else
// where chat runs (the host's chat card, from its graphics cards).
function chatFacts(){
  const t=T(), f=byId('chatFacts'); if(!t) return;
  if(t.kind==='ssh' && t.id==='mac'){
    if(!MAC){ f.textContent='…'; return; }
    if(!MAC.online){ f.textContent='Can\'t reach the Mac right now.'; return; }
    f.textContent=MAC.models+' models on the Mac'+(MAC.unfiltered?' · '+MAC.unfiltered+' 💀 unfiltered':'')
      +(MAC.loaded && MAC.loaded.length ? ' · loaded now: '+MAC.loaded.map(function(m){ return m.name+' ('+m.gb+' GB)'; }).join(', ') : ' · none loaded');
    return;
  }
  const llm=GPU && GPU.id===t.id ? (GPU.all_gpus||[]).filter(function(d){ return (d.assigned||[]).indexOf('llm')>=0 && chatOk(d); }) : [];
  f.textContent='Chats on '+onWhere(t.id)+(llm.length ? ' · '+llm.map(function(d){ return d.short||d.label||d.name; }).join(', ')+' for chat' : '')+'.';
}
function refresh(){
  if(!api()) return;
  api().status().then(function(st){
    MAC=st;
    // (no ssh Mac set up - every copy but one with MAC_SSH_HOST in .env -: no Mac line at all)
    byId('dot').parentNode.style.display = st.no_mac ? 'none' : '';
    byId('dot').classList.toggle('ok', !!st.online);
    if(st.no_mac){ /* nothing to say about a Mac */ }
    else if(!st.online){ byId('macTxt').textContent='Mac unreachable'; byId('macTxt').title=st.error||''; chatFacts(); }
    else {
      let t='Mac online';
      if(st.mem_free_pct!=null) t+=' · '+st.mem_free_pct+'% memory free';
      byId('macTxt').textContent=t;
    }
    chatFacts();
    byId('chatState').textContent = st.chat_open ? 'Running' : '';
    byId('chatState').className='state'+(st.chat_open?' on':'');
    if(!st.online) return;
    // Only reconcile when nothing is in flight here: a ComfyUI running on the
    // Mac without a window in this app shows as "not open here" with a Stop.
    // A note (an error, a stop the Mac declined) stays while the state does.
    const cur=(ENG.mac||{}).state||'stopped';
    if(cur==='stopped' || cur==='running_elsewhere'){
      const next=st.comfy_up ? 'running_elsewhere' : 'stopped';
      engineState('mac', next, next===cur ? (ENG.mac||{}).note||'' : '', '');
    }
  });
}
// ---- is this the original AI Suite? (official.py)
function showOfficial(o){
  const el=byId('officialLine'); if(!el || !o) return;
  el.textContent='';
  const a=document.createElement('span');
  a.textContent='Official, trusted copies: '+o.url.replace(/^https:\/\//,'')+' · ';
  const b=document.createElement('b');
  b.textContent=o.label; if(o.kind==='modified') b.style.color='var(--bad, #e0665f)';
  el.appendChild(a); el.appendChild(b);
}
function openOfficial(o){
  byId('ofText').textContent=o.text; byId('ofUrl').textContent=o.url;
  byId('officialDlg').classList.add('show');
  setTimeout(function(){ byId('ofAgree').focus(); }, 50);
}
function officialAgree(){
  api().official_agree().then(function(){
    byId('officialDlg').classList.remove('show');
    loadWelcome(false);
  });
}
function officialQuit(){ api().official_quit(); }

// ---- updates (updater.py): the newest signed release of the original repo
var UPD=null, UPD_BUSY=false;
function showUpdLine(u){
  UPD=u; const el=byId('updLine'); if(!el) return;
  el.textContent='';
  if(u && u.state==='available'){
    const b=document.createElement('b'); b.textContent='Update available: '+(u.latest||'a newer version')+' · ';
    b.style.color='var(--accent, #d97757)'; el.appendChild(b);
    byId('updBtn').textContent='Update…';
  } else if(u && u.state==='up_to_date'){
    el.textContent='Up to date ('+u.latest+') · ';
  }
}
function checkUpdates(){ api().update_check(false).then(showUpdLine, function(){}); }
function openUpdate(force){
  const d=byId('updateDlg'); d.classList.add('show');
  byId('upTitle').textContent='Updates'; byId('upGo').style.display='none'; byId('upNotes').style.display='none';
  byId('upText').textContent='Asking GitHub for the newest official version…';
  api().update_check(!!force).then(function(u){
    showUpdLine(u);
    if(!u){ return; }
    if(u.state==='available'){
      byId('upTitle').textContent='Update to '+(u.latest||'the newest version');
      byId('upText').textContent='A newer official version is on '+u.url+'. Updating downloads it, checks it was '
        +'signed by the original author, keeps a copy of every file it replaces, and changes only what is new. '
        +'Your settings, chats and keys stay as they are.'
        +(u.modified ? ' This copy isn’t the original: its changed files are replaced with the official ones.' : '');
      if(u.notes){ byId('upNotes').textContent=u.notes; byId('upNotes').style.display=''; }
      byId('upGo').style.display=''; byId('upGo').textContent='Update now';
    } else if(u.state==='up_to_date'){
      byId('upText').textContent='This copy is the newest official version ('+u.latest+').';
    } else if(u.state==='managed_by_git'){
      byId('upText').textContent='This copy is a git working copy (the author’s): update it with git.';
    } else {
      byId('upText').textContent=u.why || 'Couldn’t check for updates.';
    }
  });
}
function closeUpdate(){ if(!UPD_BUSY) byId('updateDlg').classList.remove('show'); }
function updateGo(){
  if(UPD_BUSY) return;
  if(byId('upGo').dataset.restart==='1'){ api().update_restart(); return; }
  UPD_BUSY=true; byId('upGo').disabled=true; byId('upClose').disabled=true;
  byId('upText').textContent='Updating — downloading, checking the signature, installing…';
  api().update_apply().then(function(r){
    UPD_BUSY=false; byId('upGo').disabled=false; byId('upClose').disabled=false;
    if(r && r.ok){
      byId('upTitle').textContent='Updated to '+r.version;
      byId('upText').textContent=r.changed+' file'+(r.changed===1?'':'s')+' changed'
        +(r.removed ? ', '+r.removed+' removed' : '')+'. Restart AI Suite to use the new version.'
        +(r.pip && !r.pip.ok ? ' (Installing the new Python packages didn’t work: run setup.py again.)' : '');
      byId('upNotes').style.display='none';
      byId('upGo').textContent='Restart AI Suite'; byId('upGo').dataset.restart='1';
      byId('updLine').textContent='Updated to '+r.version+' — restart to use it · ';
    } else {
      byId('upText').textContent=(r && r.error) || 'Updating failed.';
    }
  });
}

window.addEventListener('pywebviewready', function(){
  api().theme().then(applyTheme);
  loadTargets('gpus');
  // Is this the original? A modified copy asks first (LICENSE section 2); the welcome panel waits.
  api().official().then(function(o){
    showOfficial(o);
    if(o && o.ask) openOfficial(o); else loadWelcome(false);
    checkUpdates();                       // (at most once a day; the footer says when there's one)
  }, function(){ loadWelcome(false); });
  refresh(); setInterval(refresh, 10000);
});
</script>
"""


_SINGLE = "Local\\AISuiteSingleInstance"   # the single-instance name (osbits: mutex / locked file)


def _already_running() -> bool:
    return not osbits.claim_single(_SINGLE)


def _release_single_instance() -> None:
    osbits.release_single(_SINGLE)


def _exit_promptly(grace: float = 15.0) -> None:
    """The exit clean-up is done: let AI Suite be opened again at once, and don't
    linger. pywebview runs page calls on non-daemon threads; one still waiting on a
    slow answer would otherwise keep this windowless process (and the
    single-instance lock) alive for minutes."""
    _release_single_instance()
    me = threading.current_thread()
    deadline = time.time() + grace
    for t in threading.enumerate():
        if t is not me and not t.daemon:
            t.join(max(0.0, deadline - time.time()))
    left = [t.name for t in threading.enumerate() if t is not me and not t.daemon and t.is_alive()]
    if left:
        _log(f"AI Suite exiting with {len(left)} page call(s) still running: {', '.join(left)[:300]}")
        os._exit(0)


def main() -> None:
    if _already_running():
        osbits.tell("AI Suite", f"AI Suite is already open — check {osbits.where_windows_are()}.")
        return
    api = SuiteApi()
    _install_download_routing()
    window = webview.create_window("AI Suite", html=HTML.replace("__THEMES__", _themes_js()),
                                   js_api=api, width=1240, height=640, min_size=(1040, 560),
                                   background_color="#1f1e1d")
    api._window = window
    window.events.closing += api._on_closing
    api._start_local_cleanup()
    webview.start(debug=False)
    # The hub closed: stop every engine started this session (local ones for sure).
    try:
        api._shutdown()
    except Exception:  # noqa: BLE001 - still release the lock and exit
        _log(f"shutdown failed:\n{traceback.format_exc()}")
    _exit_promptly()


if __name__ == "__main__":
    try:
        main()
    except Exception:  # noqa: BLE001
        path = os.path.join(osbits.app_data_dir(), "suite.log")
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "a", encoding="utf-8") as fh:
                fh.write(traceback.format_exc() + "\n")
        except OSError:
            pass
        raise
