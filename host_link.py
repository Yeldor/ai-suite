"""host_link: the one place Chat-Bot knows which host ("target") it runs on.

The targets are the AI Suite's compute nodes (compute_nodes / nodes.json): "This computer"
(kind local), the Mac Studio (kind ssh) and hosts paired on the network (kind http). The AI
Suite hub switcher and Chat-Bot's own switcher share one choice (nodes.json "selected").

How chat reaches each kind of target (every Ollama request goes through ollama_base() +
ollama_headers()):
  ssh    the auto SSH tunnel PC:11435 -> the Mac's Ollama app, exactly as before (connect()
         opens it, switching away or closing closes it)
  local  a private `ollama serve` on the host's chat card (the agent's engine-start --kind
         ollama, e.g. the RTX 4050), held with a lease for this process (docs/gpu-sharing.md
         §5). It starts lazily on the first model load (ensure_llm); when the target changes or
         Chat-Bot closes the lease is let go of, and the engine stops unless another
         program (this computer's host server, serving other computers) still uses it. One
         that was already running when Chat-Bot came to it is never stopped from here.
         Until then the model list is read from this computer's Ollama folder on disk
         (local_models), so browsing never starts anything.
  http   the LAN host's /ollama proxy with this computer's key

Axioms / dogmas live on the host (store_read / store_get / store_set): cached here, written
through, and seeded once per host from this computer's axioms.txt / agent_dogmas.txt when the
host has none (never overwriting). The Settings tabs re-read them each time they open, a run
re-reads them in the background once they are a few minutes old, and switching hosts drops the
cache. A save names the version it edits; when the host's text changed since (another computer
edited it) nothing is written (StoreConflict), so an edit never overwrites someone else's. The
write itself is a compare-and-swap on the host (host.py If-Match, the helper's store-set
--if-version), so an edit saved elsewhere between that check and the write isn't lost either.
When the host can't be asked, the PC files are the read-only fallback (an edit made to that copy
meets the host's text on its first save, and is refused with words that say so).
Learned model speeds / load times are kept per host: model_speeds.<node>.json and
model_loads.<node>.json (the old single files become the Mac's on first use; they are kept).

The chat context window follows the target's chat card (chat_ctx): a card with 8 GB or less
gets 8192 tokens, 12 GB or less 16384, anything bigger (and the Mac's 128 GB of shared memory)
the configured OLLAMA_NUM_CTX, so the model and its context stay on the card.

Nothing here polls or runs on its own; hosts are only asked when the user does something.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import struct
import sys
import threading
import time

import config

try:
    import compute_nodes as _cn
except Exception:  # noqa: BLE001 - without it Chat-Bot works as before (the Mac only)
    _cn = None

APP_DIR = os.path.dirname(os.path.abspath(__file__))
STATS_DIR = os.path.abspath(os.environ.get("MODEL_STATS_DIR") or APP_DIR)
_LEGACY_STATS = {
    "model_speeds": os.environ.get("MODEL_SPEEDS_FILE") or os.path.join(STATS_DIR, "model_speeds.json"),
    "model_loads": os.environ.get("MODEL_LOADS_FILE") or os.path.join(STATS_DIR, "model_loads.json"),
}
SEEDED_NAMES = ("axioms", "dogmas")
_STORE_RETRY_S = 60.0           # after a failed host read, use the PC files this long before asking again
_CACHE_FRESH_S = 300.0          # a run re-reads (in the background) a cached text older than this
_CARD_RETRY_S = 60.0            # after a failed card check, ask the host again only this often
_ENGINE_TIMEOUT = 150.0         # a first engine start may include the host's one-off card check
# Chat card memory (GiB, as the card reports it; a little slack for rounding) -> context window.
# Bigger cards and the Mac keep the configured OLLAMA_NUM_CTX.
_CTX_BY_CARD = ((8.5, 8192), (12.5, 16384))

_lock = threading.RLock()
_node = None                    # the current target (compute_nodes.Node)
_tunnel = None                  # ssh_tunnel.TunnelManager for an ssh target's Ollama
_tunnel_node = None             # ... and the node it belongs to
_cache: dict = {}               # (node id, name) -> stored text (None = nothing stored)
_cache_t: dict = {}             # (node id, name) -> when that text was read from / written to the host
_cache_gen: dict = {}           # (node id, name) -> bumped on every write / forget (older reads are dropped)
_refreshing: set = set()        # (node id, name) being re-read in the background
_save_locks: dict = {}          # (node id, name) -> one read-compare-write at a time
_seeded: set = set()            # (node id, name) seeded (or found present) this session
_offline_vers: dict = {}        # (node id, name) -> versions handed out from this computer's copy
_store_fail: dict = {}          # node id -> time until which the PC files stand in
_cards: dict = {}               # node id -> {"card", "text", "error", "vram_bytes", "vendor", "shared", "t"}
_perm: dict = {}                # node id -> can_download (last known)


def _log(msg: str) -> None:
    if _cn is not None:
        try:
            _cn._log("host_link: " + msg)
        except Exception:  # noqa: BLE001
            pass


# --------------------------------------------------------------------------- the target
def available() -> bool:
    """False when the compute-node layer couldn't load (then only the Mac, as before)."""
    return _cn is not None


def current():
    """The target Node (None only without the compute-node layer)."""
    global _node
    if _cn is None:
        return None
    with _lock:
        if _node is None:
            try:
                _node = _cn.get_selected()
            except Exception as e:  # noqa: BLE001
                _log(f"get_selected: {type(e).__name__}: {e}")
                _node = None
            if _node is None:
                nodes = _cn.load_nodes()
                _node = nodes.get("mac") or nodes.get("pc") or next(iter(nodes.values()), None)
        return _node


def current_id() -> str:
    n = current()
    return n.id if n is not None else "mac"


def kind() -> str:
    n = current()
    return n.kind if n is not None else "ssh"


def label() -> str:
    n = current()
    return n.label if n is not None else "Mac Studio"


def where(node=None) -> str:
    """How the page names the target inside a sentence: 'the Mac', 'this computer', 'Den PC'."""
    n = node or current()
    if n is None:
        return "the Mac"
    if n.kind == "local":
        return "this computer"
    if _is_mac(n):
        return "the Mac"
    return n.label


def _is_mac(n) -> bool:
    """The Mac Studio over ssh (128 GB of memory shared with its graphics)."""
    return n is not None and n.kind == "ssh" and ("mac" in n.id.lower() or "mac" in (n.label or "").lower())


def targets() -> list:
    """Everything the switcher lists: This computer, ssh hosts, paired LAN hosts."""
    if _cn is None:
        return []
    try:
        nodes = _cn.sync_nodes()
    except Exception as e:  # noqa: BLE001
        _log(f"sync_nodes: {type(e).__name__}: {e}")
        nodes = _cn.load_nodes()
    order = {"local": 0, "ssh": 1, "http": 2}
    cur = current_id()
    return [{"id": n.id, "label": n.label, "kind": n.kind, "role": n.role, "selected": n.id == cur}
            for n in sorted(nodes.values(), key=lambda n: (order.get(n.kind, 3), n.label.lower()))]


def selected_elsewhere() -> str | None:
    """The Suite-wide choice in nodes.json when it differs from this process's target
    (the AI Suite hub changed it), else None. One small file read."""
    if _cn is None:
        return None
    try:
        sid = _cn.selected_id()
    except Exception:  # noqa: BLE001
        return None
    return sid if sid and sid != current_id() else None


def suite_choice() -> str | None:
    """The host the AI Suite is on now (nodes.json "selected"), whatever this process uses."""
    if _cn is None:
        return None
    try:
        return _cn.selected_id()
    except Exception:  # noqa: BLE001
        return None


def selected_elsewhere_for(own: str | None = None) -> str | None:
    """selected_elsewhere(), for a program that may have picked a host of its own (`own`): the host it
    should be on when that isn't the one it is on, else None."""
    if _cn is None:
        return None
    want = own if own and own in _cn.load_nodes() else suite_choice()
    return want if want and want != current_id() else None


def switch(node_id: str, save: bool = True):
    """Make node_id the target (saved for the whole Suite; save=False: for this process alone, as the
    browser extension's helper does). Releases the old target first: this process's private Ollama
    there is stopped, its tunnel closed. (ok, message)."""
    global _node
    if _cn is None:
        return False, "Switching hosts needs the AI Suite's host files (compute_nodes.py)."
    with _lock:
        old = current()
        if old is not None and old.id == node_id:
            return True, f"Already running on {old.label}."
        nodes = _cn.sync_nodes()
        if node_id not in nodes:
            return False, "That host isn't set up any more."
    if old is not None:
        release(old)
    node = _cn.set_selected(node_id) if save else nodes.get(node_id)
    if node is None:
        return False, "That host isn't set up any more."
    with _lock:
        _node = node
    return True, f"Now running on {node.label}."


def connect(wait: float = 8.0):
    """Open the way to the target's chat models where that needs no model load:
    ssh -> the auto SSH tunnel (as Chat-Bot always did on launch); local -> nothing
    (its Ollama starts on the first model load); http -> nothing. (ok, message)."""
    n = current()
    if n is None or n.kind == "ssh":
        return start_tunnel(wait)
    return True, "ready"


# --------------------------------------------------------------------------- ssh tunnel
def _make_tunnel(node):
    import ssh_tunnel
    if node is None or node.cfg.get("ssh_alias") == "mac-studio":
        t = ssh_tunnel.from_config(config)          # the tunnel Chat-Bot always opened
        if t is not None and node is not None:
            # Listen where chat requests go (ollama_base): an old .env may still say
            # TUNNEL_LOCAL_PORT=11434, which the node never uses (this computer's own Ollama).
            t.local_port = node.ollama_tunnel_port()
        if t is not None or node is None:
            return t
    tr = node.transport
    if not getattr(tr, "host", ""):
        return None
    if getattr(tr, "port", 22) != 22 and _cn is not None:
        return _cn._Tunnel(host=tr.host, user=tr.user, key_path=tr.key_path or None,
                           local_port=node.ollama_tunnel_port(), remote_host="localhost",
                           remote_port=int(node.cfg.get("ollama_remote_port") or 11434), ssh_port=tr.port)
    return ssh_tunnel.TunnelManager(host=tr.host, user=tr.user, key_path=tr.key_path or None,
                                    local_port=node.ollama_tunnel_port(),
                                    remote_port=int(node.cfg.get("ollama_remote_port") or 11434))


def tunnel():
    """The auto tunnel object (or None)."""
    return _tunnel


def start_tunnel(wait: float = 8.0):
    """ssh targets: bring the auto tunnel up (no-op when Ollama already answers there)."""
    global _tunnel, _tunnel_node
    n = current()
    if n is not None and n.kind != "ssh":
        return True, "no tunnel needed"
    with _lock:
        if _tunnel is None or _tunnel_node is not n:
            if _tunnel is not None:
                _stop_tunnel()
            _tunnel = _make_tunnel(n)
            _tunnel_node = n
        t = _tunnel
    if t is None:
        return False, "no Mac host configured (set MAC_SSH_HOST in .env)"
    return t.start(wait=wait)


def restart_tunnel(wait: float = 10.0):
    """The troubleshooter's "Restart the tunnel" fix."""
    _stop_tunnel()
    return start_tunnel(wait)


def close_tunnel() -> None:
    """Close the auto tunnel (window closing). Quick; never touches an engine."""
    _stop_tunnel()


def _stop_tunnel() -> None:
    global _tunnel, _tunnel_node
    with _lock:
        t, _tunnel, _tunnel_node = _tunnel, None, None
    if t is not None:
        try:
            t.stop()
        except Exception:  # noqa: BLE001
            pass


# --------------------------------------------------------------------------- chat engine
def _engine(node=None):
    n = node or current()
    return n.llm() if n is not None else None


def ollama_base() -> str | None:
    """Base URL (no /v1, no trailing slash) for every Ollama request on the target. None for
    a local target whose private Ollama hasn't started yet (see ensure_llm)."""
    n = current()
    if n is None:
        t = _tunnel
        if t is not None:
            # No host files: the Mac through the auto tunnel, wherever it listens.
            return f"http://127.0.0.1:{t.local_port}"
        url = (config.OLLAMA_HOST_URL or f"http://localhost:{config.TUNNEL_LOCAL_PORT}/v1").rstrip("/")
        return url[:-3].rstrip("/") if url.endswith("/v1") else url
    if n.kind == "ssh":
        return f"http://127.0.0.1:{n.ollama_tunnel_port()}"
    e = n.llm()
    if n.kind == "local" and not (e.state == "running" and e.local_port):
        return None
    return e.base_url


def ollama_headers() -> dict:
    n = current()
    if n is None or n.kind != "http":
        return {}
    try:
        return dict(n.llm().headers or {})
    except Exception:  # noqa: BLE001
        return {}


def lazy_pending() -> bool:
    """True when the target is this computer and its private Ollama isn't running yet."""
    n = current()
    if n is None or n.kind != "local":
        return False
    e = n.llm()
    return not (e.state == "running" and e.local_port)


def engine_card() -> str:
    """Short name of the card the running local engine is on ('RTX 4050'), else ''."""
    n = current()
    if n is None or n.kind != "local":
        return ""
    return n.llm().device_name or ""


def ensure_llm(timeout: float = _ENGINE_TIMEOUT):
    """Make the target's chat engine reachable. local: start the private Ollama (bound to the
    host's chat card) if it isn't running; ssh: the tunnel; http: check the host's /ollama.
    (ok, plain-English message)."""
    n = current()
    if n is None:
        return True, "ok"
    if n.kind == "ssh":
        t = _tunnel
        if t is not None and t.ollama_up():
            return True, "running"
        return start_tunnel(10.0)
    e = n.llm()
    try:
        ok, msg = e.ensure(timeout)
    except Exception as ex:  # noqa: BLE001
        _log(f"ensure_llm {n.id}: {type(ex).__name__}: {ex}")
        ok, msg = False, f"Something went wrong starting chat on {n.label}."
    if ok and n.kind == "local":
        _log(f"chat engine on {n.id}: port {e.local_port} {e.device} ({e.device_name})")
        _stop_at_exit()
    return ok, (msg if not ok else "running")


_atexit_set = False


def _stop_at_exit() -> None:
    """Whatever program started this computer's chat engine (Chat-Bot, or the
    command-line agent) stops it when it exits, however it got there."""
    global _atexit_set
    with _lock:
        if _atexit_set:
            return
        _atexit_set = True
    import atexit
    atexit.register(shutdown)


def release(node=None) -> None:
    """Let go of a target: give back this process's lease on its private Ollama there (it stops
    unless someone else still uses it), close the tunnel. Never stops an Ollama this process
    didn't start (the Mac's app, a LAN host's, one this computer's host server runs for others)."""
    n = node or current()
    if n is None:
        _stop_tunnel()
        return
    if n.kind == "ssh" and (_tunnel_node is n or _tunnel_node is None):
        _stop_tunnel()
    try:
        objs = n.llm_objects()
    except Exception:  # noqa: BLE001
        objs = []
    for e in objs:
        try:
            if e.started_here or e.lease or e.state in ("starting", "running"):
                e.stop(wait=True, timeout=90)
                if e.stop_error:
                    _log(f"stop chat engine on {n.id}: {e.stop_error}")
        except Exception as ex:  # noqa: BLE001
            _log(f"release {n.id}: {type(ex).__name__}: {ex}")


def shutdown() -> None:
    """Chat-Bot is closing: let go of everything this process holds, on every host (what
    nobody else uses stops)."""
    _stop_tunnel()
    if _cn is None:
        return
    try:
        nodes = list(_cn.load_nodes().values())
    except Exception:  # noqa: BLE001
        nodes = [current()] if current() is not None else []
    for n in nodes:
        try:
            if any(e.started_here or e.lease or e.state != "stopped" for e in n.llm_objects()):
                release(n)
        except Exception as ex:  # noqa: BLE001
            _log(f"shutdown {getattr(n, 'id', '?')}: {type(ex).__name__}: {ex}")


# --------------------------------------------------------------------------- what the page shows
def card_info(refresh: bool = False) -> dict:
    """Which card does chat on the target: {"card": "RTX 4050", "text": "Chat on RTX 4050",
    "error": None}. Asks the host (gpus) once, then cached; call off the UI thread."""
    n = current()
    if n is None:
        return {"card": "", "text": "", "error": None}
    with _lock:
        c = _cards.get(n.id)
    if c is not None and not refresh and not c.get("error"):
        return c
    out = {"card": "", "text": "", "error": None, "vram_bytes": None, "vendor": None,
           "shared": False, "device": None, "t": time.time()}
    try:
        view = n.devices(refresh=refresh)
        if view.get("error"):
            out["error"] = view["error"]
        else:
            assign = view.get("assign") or {}
            recs = {d.get("id"): d for d in view.get("all_gpus") or []}
            ids = list(assign.get("llm") or [])
            if not ids:
                ids = [d.get("id") for d in view.get("all_gpus") or [] if "llm" in (d.get("assigned") or [])]
            pick = next((recs[i] for i in ids if i in recs and (recs[i].get("llm_usable")
                                                                 or recs[i].get("usable"))), None)
            if n.kind == "local":
                dev = n.llm().device               # the card the running engine is really on
                if dev and dev in recs:
                    pick = recs[dev]
            if pick is not None:
                name = "the processor" if pick.get("vendor") == "cpu" else (
                    pick.get("short") or _cn.short_gpu_name(pick.get("name")))
                out["card"] = name
                out["text"] = f"Chat on {name}"
                out.update(vram_bytes=pick.get("vram_bytes") or None, vendor=pick.get("vendor"),
                           shared=bool(pick.get("shared")), device=pick.get("id"))
            else:
                out["text"] = "No card is set up for chat on this host"
    except Exception as e:  # noqa: BLE001
        _log(f"card_info {n.id}: {type(e).__name__}: {e}")
        out["error"] = f"Couldn't ask {n.label} about its graphics cards."
    if n.kind == "local" and engine_card():
        out["card"] = engine_card()
        out["text"] = f"Chat on {out['card']}"
    with _lock:
        _cards[n.id] = out
    return out


def can_download(refresh: bool = False) -> bool:
    """May this computer download / update chat models on the target? This computer and ssh
    hosts: yes. A LAN host: only with the owner's key (its /ollama pull is owner-only; a
    paired computer sees the lists read-only). Asks the host: call off the UI thread."""
    n = current()
    if n is None or n.kind != "http":
        return True
    with _lock:
        known = _perm.get(n.id)
    if known is not None and not refresh:
        return known
    try:
        n.me(refresh=True)
        val = n.role == "owner"
    except Exception:  # noqa: BLE001
        val = False if known is None else known
    with _lock:
        _perm[n.id] = val
    return val


def chat_card(ask: bool = False) -> dict:
    """The target's chat card as last seen ({} when unknown): {"card", "vram_bytes", "vendor",
    "shared", "device", "error", ...}. ask=True asks the host (one call, then cached; a failed
    check is retried at most once a minute): call off the UI thread."""
    n = current()
    if n is None:
        return {}
    with _lock:
        c = _cards.get(n.id)
    if ask and (c is None or (c.get("error") and time.time() - (c.get("t") or 0) > _CARD_RETRY_S)):
        c = card_info()
    elif ask and n.kind == "local" and c.get("device"):
        dev = n.llm().device
        if dev and dev != c["device"]:
            # The engine came up on another card than the one last noted (the chat card was
            # changed in the AI Suite meanwhile): note that card instead.
            with _lock:
                _cards.pop(n.id, None)
            c = card_info()
    return dict(c or {})


def _card_gib(c: dict) -> float | None:
    """The chat card's own memory in GiB; None for the processor or when unknown."""
    if not c or c.get("error") or c.get("vendor") == "cpu" or not c.get("vram_bytes"):
        return None
    try:
        return float(c["vram_bytes"]) / 2 ** 30
    except (TypeError, ValueError):
        return None


def chat_ctx(configured: int | None = None, ask: bool = False) -> dict:
    """The context window chat uses on the target, before the model's own limit:
    {"num_ctx", "why", "card", "card_gb", "configured"}. The Mac (128 GB shared with its
    graphics) and cards bigger than 12 GB keep the configured OLLAMA_NUM_CTX; a chat card with
    8 GB or less gets 8192 tokens and one with 12 GB or less 16384, so the model and its context
    stay on the card instead of spilling onto the processor (much slower). Never more than the
    configured value. ask=True may ask the host which card does chat (see chat_card)."""
    if configured is None:
        configured = int(getattr(config, "OLLAMA_NUM_CTX", 32768) or 32768)
    configured = int(configured)
    out = {"num_ctx": configured, "why": "the full setting (OLLAMA_NUM_CTX)", "card": "",
           "card_gb": None, "configured": configured}
    n = current()
    if n is None or _is_mac(n):
        out["why"] = "the full setting — the Mac has room for it"
        return out
    c = chat_card(ask=ask)
    gib = _card_gib(c)
    if gib is None:
        return out
    out["card"], out["card_gb"] = c.get("card") or "", round(gib, 1)
    for limit, ctx in _CTX_BY_CARD:
        if gib <= limit:
            if ctx < configured:
                out["num_ctx"] = ctx
                out["why"] = f"sized to fit the {out['card'] or 'chat card'}'s {gib:.0f} GB"
            return out
    out["why"] = f"the full setting — the {out['card'] or 'chat card'} has {gib:.0f} GB"
    return out


def describe() -> dict:
    """The target as the page needs it (no host calls)."""
    n = current()
    with _lock:
        c = dict(_cards.get(n.id) or {}) if n is not None else {}
        perm = _perm.get(n.id) if n is not None else True
    if n is not None and n.kind == "local" and engine_card():
        c["card"], c["text"] = engine_card(), f"Chat on {engine_card()}"
    return {
        "id": current_id(), "label": label(), "kind": kind(), "where": where(),
        "role": n.role if n is not None else "owner",
        "can_download": True if (n is None or n.kind != "http") else bool(perm),
        "lazy": lazy_pending(),
        "card": c.get("card") or "", "card_text": c.get("text") or "",
        "engine_note": engine_note(),
        "store": store_status(),
    }


def engine_note() -> str:
    """The host's own remark about its chat engine (e.g. on Linux, which models folder its
    Ollama uses), else ''."""
    n = current()
    if n is None:
        return ""
    try:
        return str(getattr(n.llm(), "note", None) or "")
    except Exception:  # noqa: BLE001
        return ""


def memory_budget_gb(ask: bool = True) -> float | None:
    """Roughly how big a model file the target can hold (Discover's "fits" mark). The Mac:
    its GPU memory limit. Elsewhere the chat card's own memory, less room for the context
    window chat uses there (chat_ctx) and the engine's working buffers; the processor: 60% of
    the RAM. None when unknown. ask=True may ask the host (call off the UI thread)."""
    n = current()
    if n is None or _is_mac(n):
        return 88.0                       # the 128 GB Mac Studio (GPU wired limit minus cache room)
    c = chat_card(ask=ask)
    gib = _card_gib(c)
    if gib is not None:
        ctx = chat_ctx(ask=False)["num_ctx"]
        room = 0.6 + ctx * 0.13e-3        # runtime buffers + ~0.13 MB per token of context (GB)
        return round(max(1.0, gib * 2 ** 30 / 1e9 - room), 1)
    if n.kind == "local" and c.get("vendor") == "cpu":
        total = _physical_ram_gb()
        return round(max(4.0, total * 0.6), 1) if total else None
    return None


def _physical_ram_gb() -> float | None:
    try:
        if os.name == "nt":
            import ctypes

            class _MS(ctypes.Structure):
                _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                            ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                            ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                            ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                            ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]
            m = _MS()
            m.dwLength = ctypes.sizeof(_MS)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(m)):
                return m.ullTotalPhys / 1e9
            return None
        return os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES") / 1e9
    except Exception:  # noqa: BLE001
        return None


# --------------------------------------------------------------------------- learned stats per host
def _safe_id(node_id: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]", "_", node_id or "mac")


def _stats_path(stem: str, node_id: str | None) -> str:
    nid = _safe_id(node_id or current_id())
    path = os.path.join(STATS_DIR, f"{stem}.{nid}.json")
    if nid == "mac" and not os.path.exists(path):
        legacy = _LEGACY_STATS.get(stem)
        if legacy and os.path.isfile(legacy):
            # What was learned before hosts existed was learned on the Mac: it becomes the
            # Mac's file. The original stays where it was.
            tmp = f"{path}.{os.getpid()}.tmp"
            try:
                shutil.copyfile(legacy, tmp)
                os.replace(tmp, path)
            except OSError as e:
                _log(f"migrate {legacy}: {e}")
                try:
                    os.remove(tmp)
                except OSError:
                    pass
    return path


def speeds_path(node_id: str | None = None) -> str:
    return _stats_path("model_speeds", node_id)


def loads_path(node_id: str | None = None) -> str:
    return _stats_path("model_loads", node_id)


# --------------------------------------------------------------------------- axioms / dogmas on the host
def _read_file(path: str | None):
    if not path:
        return None
    try:
        with open(path, encoding="utf-8") as f:
            return f.read()
    except (OSError, ValueError):
        return None


def _write_file(path: str, text: str) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, path)


class StoreConflict(Exception):
    """The host's text changed since the edit started (another computer edited it), so
    nothing was written. .current is the host's text now (None = nothing stored), .version
    its version. The message is plain English."""

    def __init__(self, message: str, current, version: str):
        super().__init__(message)
        self.current, self.version = current, version


def text_version(text) -> str:
    """A short fingerprint of a stored text, to tell whether it changed ('' = nothing stored)."""
    if text is None:
        return ""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def _remember(key, text) -> None:
    """Under _lock: the host now holds `text` for key (a write, or a read nothing raced). Its
    version is the host's own from now on: an edit started from it didn't start from this
    computer's copy (even when the copy said the same), so it leaves the offline list."""
    _cache[key] = text
    _cache_t[key] = time.time()
    _cache_gen[key] = _cache_gen.get(key, 0) + 1
    seen = _offline_vers.get(key)
    if seen:
        v = text_version(text)
        if v in seen:
            seen.remove(v)
        if not seen:
            _offline_vers.pop(key, None)


def _fetch(n, key, name: str, seed_file: str | None):
    """Ask the host for `name` (seeding it once from seed_file when it has none) and cache
    the answer. Raises when the host can't be asked."""
    with _lock:
        gen = _cache_gen.get(key, 0)
    text = n.store_get(name)
    if text is None and name in SEEDED_NAMES and key not in _seeded:
        seed = _read_file(seed_file)
        if seed is not None and seed.strip():
            ok, msg = n.store_set(name, seed, if_missing=True)
            _log(f"seed {name} on {n.id}: {ok} {msg}")
            if ok:
                text = seed if msg == "saved" else n.store_get(name)
    with _lock:
        _seeded.add(key)
        _store_fail.pop(n.id, None)
        if _cache_gen.get(key, 0) != gen and key in _cache:
            return _cache[key]               # a save landed while we read: it is newer
        _remember(key, text)
    return text


def _revalidate(n, key, name: str) -> None:
    """Background re-read of a cached text a run is using (never blocks the run)."""
    try:
        _fetch(n, key, name, None)
    except Exception as e:  # noqa: BLE001
        _log(f"re-read {name} on {n.id}: {type(e).__name__}: {e}")
        with _lock:
            _store_fail[n.id] = time.time() + _STORE_RETRY_S
    finally:
        with _lock:
            _refreshing.discard(key)


def _fallback(key, seed_file: str | None) -> dict:
    """The host can't be asked: the text last read from it, else this computer's copy (whose
    version is noted, so a save made from it later is refused with words that fit)."""
    with _lock:
        if key in _cache:
            t = _cache[key]
            return {"text": t, "version": text_version(t), "source": "cache"}
    t = _read_file(seed_file)
    v = text_version(t)
    with _lock:
        seen = _offline_vers.setdefault(key, [])
        if v not in seen:
            seen.append(v)
            del seen[:-8]
    return {"text": t, "version": v, "source": "this computer"}


def store_read(name: str, seed_file: str | None = None, refresh: bool = False) -> dict:
    """The target's stored text `name`: {"text" (None = nothing stored), "version",
    "source": "host" | "cache" | "this computer"}. Never raises.

    refresh=False (a run's system prompt): the cached text; one older than a few minutes is
    re-read in the background for next time. refresh=True (a Settings tab opening): ask the
    host now. When the host can't be asked, the text last read from it stands in, else
    seed_file (this computer's copy). First use on a host copies seed_file there when the
    host has none (never overwriting)."""
    n = current()
    if n is None:
        t = _read_file(seed_file)
        return {"text": t, "version": text_version(t), "source": "this computer"}
    key = (n.id, name)
    now = time.time()
    with _lock:
        offline = _store_fail.get(n.id, 0) > now
        if key in _cache and not refresh:
            t = _cache[key]
            if (not offline and key not in _refreshing
                    and now - _cache_t.get(key, 0) > _CACHE_FRESH_S):
                _refreshing.add(key)
                threading.Thread(target=_revalidate, args=(n, key, name), daemon=True).start()
            return {"text": t, "version": text_version(t), "source": "host"}
    if offline:
        return _fallback(key, seed_file)
    try:
        t = _fetch(n, key, name, seed_file)
        return {"text": t, "version": text_version(t), "source": "host"}
    except Exception as e:  # noqa: BLE001 - HostError (can't ask) or anything unexpected
        _log(f"store_get {name} on {n.id}: {type(e).__name__}: {e}")
        with _lock:
            _store_fail[n.id] = time.time() + _STORE_RETRY_S
        return _fallback(key, seed_file)


def store_get(name: str, seed_file: str | None = None, refresh: bool = False):
    """Just the text of store_read (None = nothing stored there). Never raises."""
    return store_read(name, seed_file, refresh)["text"]


def _conflict(n, key, cur, from_copy: bool) -> StoreConflict:
    """The StoreConflict for a save refused because the host holds `cur`, in words that fit how
    the edit started: from the host's text (someone changed it since) or from this computer's
    own copy, shown while the host couldn't be reached (nobody changed anything — the two
    simply differ)."""
    with _lock:
        _remember(key, cur)
        _store_fail.pop(n.id, None)
    cv = text_version(cur)
    if from_copy and n.kind == "local":
        msg = ("You were editing this computer's backup copy because the saved text couldn't be read "
               "just then, and the saved text is different, so your edit wasn't saved. The saved text is "
               "shown now — make your change again.")
    elif from_copy:
        w = where(n)
        msg = (f"You were editing this computer's copy while {w} couldn't be reached, and {w} has a "
               f"different version, so your edit wasn't saved there. {w[:1].upper()}{w[1:]}'s version is "
               f"shown now — make your change again.")
    else:
        on = "" if n.kind == "local" else f" on {where(n)}"
        msg = (f"These were changed{on} from another computer since you opened them, so your edit "
               f"wasn't saved. The latest version is shown now — make your change again.")
    return StoreConflict(msg, cur, cv)


def store_set(name: str, text: str, seed_file: str | None = None, expect: str | None = None):
    """Save `name` on the target (write-through). (ok, plain message).

    expect: the version (store_read) of the text this edit started from. The host is asked
    first; if its text changed since — another computer edited it — nothing is written and
    StoreConflict is raised with the host's text, so an edit never overwrites someone else's.
    The write is then a compare-and-swap on the host against the very text that was checked, so
    an edit saved elsewhere in between is refused the same way instead of being overwritten
    (hosts that can't compare-and-swap yet: check, then write, as before). None: checked against
    the text this app last read or wrote there (if any); with nothing to check against it is
    written as it is. Nothing stored on the host yet: nothing can be overwritten, so it is
    written (only if still nothing is stored)."""
    n = current()
    if n is None:
        try:
            _write_file(seed_file, text)
            return True, "saved"
        except (OSError, TypeError) as e:
            return False, f"Couldn't save it ({e})."
    key = (n.id, name)
    with _lock:
        lock = _save_locks.setdefault(key, threading.Lock())
    with lock:
        with _lock:
            from_copy = expect is not None and expect in _offline_vers.get(key, ())
            if expect is None and key in _cache:
                expect = text_version(_cache[key])
        token = None
        if expect is not None:
            try:
                if hasattr(n, "store_read"):
                    cur, token = n.store_read(name)
                else:
                    cur = n.store_get(name)
            except Exception as e:  # noqa: BLE001
                _log(f"store_set {name} on {n.id} (check): {type(e).__name__}: {e}")
                with _lock:
                    _store_fail[n.id] = time.time() + _STORE_RETRY_S
                return False, f"Couldn't reach {n.label} to save it."
            if cur == text:
                with _lock:
                    _remember(key, text)
                    _seeded.add(key)
                    _store_fail.pop(n.id, None)
                return True, "saved"
            cv = text_version(cur)
            if cur is not None and cv != expect:
                _log(f"store_set {name} on {n.id}: changed elsewhere ({expect} -> {cv}); not saved"
                     + (" (the edit started from this computer's copy)" if from_copy else ""))
                raise _conflict(n, key, cur, from_copy)
            if token is None and n.kind == "http":
                # No ETag in the answer: host.py also takes this app's own short fingerprint (a host
                # that doesn't compare ignores it).
                token = cv
        try:
            ok, msg = n.store_set(name, text, if_version=token) if token is not None else n.store_set(name, text)
        except Exception as e:  # noqa: BLE001
            if _cn is not None and isinstance(e, getattr(_cn, "StoreChanged", ())):
                # Saved from elsewhere between the check and the write: the host wrote nothing.
                now = e.text if e.known else _reread(n, name)
                if now is _UNKNOWN:
                    return False, (f"The saved text on {n.label} changed just now, so your edit wasn't saved. "
                                   "Open this tab again to see the latest version.")
                if now == text:              # the same edit arrived from elsewhere: nothing lost
                    with _lock:
                        _remember(key, text)
                        _seeded.add(key)
                        _store_fail.pop(n.id, None)
                    return True, "saved"
                _log(f"store_set {name} on {n.id}: changed elsewhere during the save; not saved")
                raise _conflict(n, key, now, from_copy) from None
            _log(f"store_set {name} on {n.id}: {type(e).__name__}: {e}")
            ok, msg = False, f"Couldn't reach {n.label} to save it."
        if ok:
            with _lock:
                _remember(key, text)
                _seeded.add(key)
                _store_fail.pop(n.id, None)
            return True, "saved"
    return False, msg if msg else f"Couldn't save it on {n.label}."


_UNKNOWN = object()


def _reread(n, name: str):
    """The host's text now (after a refused compare-and-swap that didn't say), or _UNKNOWN."""
    try:
        return n.store_get(name)
    except Exception as e:  # noqa: BLE001
        _log(f"store_set {name} on {n.id} (re-read): {type(e).__name__}: {e}")
        return _UNKNOWN


def store_status() -> dict:
    """{"where": "Mac Studio", "online": bool} for the Settings tabs."""
    n = current()
    if n is None:
        return {"where": "this computer", "online": True}
    with _lock:
        offline = _store_fail.get(n.id, 0) > time.time()
    return {"where": n.label, "online": not offline}


def prefetch(seed_files: dict) -> None:
    """Warm the store cache (and seed a new host) for the target. Call off the UI thread."""
    for name, path in seed_files.items():
        try:
            store_get(name, path)
        except Exception:  # noqa: BLE001
            pass


def forget_cache(node_id: str | None = None) -> None:
    """Drop the cached texts (of one host, or all) so the next read asks the host."""
    with _lock:
        for k in [k for k in _cache if node_id is None or k[0] == node_id]:
            _cache.pop(k, None)
            _cache_t.pop(k, None)
            _cache_gen[k] = _cache_gen.get(k, 0) + 1


# --------------------------------------------------------------------------- this computer's models on disk
def ollama_models_dir() -> str:
    """This computer's chat models folder, as its host helper uses it (node/agent.py Host._chat_dir): the
    owner's OLLAMA_MODELS in the host's chat engine settings, else the host's models folder (<folder>/Ollama,
    Host settings > Settings; not on a Mac, where the Ollama app keeps its own), else OLLAMA_MODELS, else
    Ollama's own ~/.ollama/models."""
    try:
        n = current()
        home = (n.host_home() if n is not None and n.kind == "local" else None) \
            or os.path.join(os.path.expanduser("~"), "ai-host")
        with open(os.path.join(home, "node.json"), encoding="utf-8") as f:
            raw = json.load(f)
        raw = raw if isinstance(raw, dict) else {}
        env = raw.get("ollama_env") if isinstance(raw.get("ollama_env"), dict) else {}
        if isinstance(env.get("OLLAMA_MODELS"), str) and env["OLLAMA_MODELS"].strip():
            return os.path.abspath(os.path.expanduser(env["OLLAMA_MODELS"].strip()))
        folder = raw.get("models_folder")
        if isinstance(folder, str) and folder.strip() and sys.platform != "darwin":
            return os.path.join(os.path.abspath(os.path.expanduser(folder.strip())), "Ollama")
    except (OSError, ValueError, AttributeError):
        pass
    return os.path.abspath(os.path.expanduser(
        os.environ.get("OLLAMA_MODELS") or os.path.join("~", ".ollama", "models")))


def ollama_installed() -> bool:
    """Is the Ollama program on this computer? (The same places the host agent looks.)"""
    cands = []
    n = current()
    try:
        home = n.host_home() if n is not None and n.kind == "local" else None
        if home:
            with open(os.path.join(home, "node.json"), encoding="utf-8") as f:
                b = (json.load(f) or {}).get("ollama_bin")
            if b:
                cands.append(b)
    except (OSError, ValueError, AttributeError):
        pass
    la = os.environ.get("LOCALAPPDATA")
    if la:
        cands.append(os.path.join(la, "Programs", "Ollama", "ollama.exe"))
    pf = os.environ.get("ProgramFiles")
    if pf:
        cands.append(os.path.join(pf, "Ollama", "ollama.exe"))
    cands += ["/usr/local/bin/ollama", "/opt/homebrew/bin/ollama", "/usr/bin/ollama",
              "/Applications/Ollama.app/Contents/Resources/ollama"]
    if any(os.path.isfile(c) for c in cands):
        return True
    return shutil.which("ollama") is not None


def _blob(root: str, digest: str) -> str:
    return os.path.join(root, "blobs", (digest or "").replace(":", "-"))


def _display_name(parts: list) -> str | None:
    """manifests/<registry>/<namespace>/<model>/<tag> -> the name /api/tags would show."""
    if len(parts) != 4:
        return None
    reg, ns, model, tag = parts
    if reg == "registry.ollama.ai":
        base = model if ns == "library" else f"{ns}/{model}"
    else:
        base = f"{reg}/{ns}/{model}"
    return f"{base}:{tag}"


# Newer models name one of Ollama's built-in parsers instead of carrying a template that says what they can do
# (Ollama's model/parsers: each says whether it reads tool calls and thinking). All but these read tool calls:
_PARSERS_NO_TOOLS = {"passthrough", "olmo3-think", "translategemma"}
# ... and these don't separate thinking.
_PARSERS_NO_THINKING = {"passthrough", "translategemma", "functiongemma", "qwen3-coder", "qwen3-vl-instruct",
                        "ministral", "olmo3"}
_GGUF_SIZES = {0: 1, 1: 1, 2: 2, 3: 2, 4: 4, 5: 4, 6: 4, 7: 1, 10: 8, 11: 8, 12: 8}
_gguf_seen: dict = {}


def _gguf_facts(path: str) -> dict:
    """{"vision": bool, "chat_template": str} from a model file's header (about 0.1 s, then remembered);
    {} when it can't be read."""
    if path in _gguf_seen:
        return _gguf_seen[path]
    out = {"vision": False, "chat_template": ""}
    try:
        with open(path, "rb") as f:
            if f.read(4) != b"GGUF":
                return {}
            _ver, _tensors, count = struct.unpack("<IQQ", f.read(20))

            def text(limit: int = 1 << 22) -> str:
                n, = struct.unpack("<Q", f.read(8))
                if n > limit:
                    raise ValueError("not a sensible length")
                return f.read(n).decode("utf-8", "replace")
            for _ in range(min(count, 4096)):
                key = text()
                kind, = struct.unpack("<I", f.read(4))
                if kind == 8:
                    v = text()
                    if key == "tokenizer.chat_template":
                        out["chat_template"] = v
                elif kind == 9:
                    of, n = struct.unpack("<IQ", f.read(12))
                    if of == 8:
                        for _i in range(n):
                            f.seek(struct.unpack("<Q", f.read(8))[0], 1)
                    else:
                        f.seek(_GGUF_SIZES[of] * n, 1)
                else:
                    f.seek(_GGUF_SIZES[kind], 1)
                if key.endswith(".vision.block_count"):
                    out["vision"] = True
    except (OSError, ValueError, KeyError, struct.error):
        return {}
    _gguf_seen[path] = out
    return out


def local_models():
    """This computer's installed Ollama models, read from disk (no Ollama needed):
    {name: {name, model, size, digest, details, capabilities}}; None when Ollama isn't
    installed here. Capabilities are read as Ollama itself does: from each model's
    template, its parser's name or the model file (tools / thinking / vision)."""
    if not ollama_installed():
        return None
    root = ollama_models_dir()
    mroot = os.path.join(root, "manifests")
    out: dict = {}
    if not os.path.isdir(mroot):
        return out
    for dirpath, _dirs, files in os.walk(mroot):
        for fn in files:
            path = os.path.join(dirpath, fn)
            rel = os.path.relpath(path, mroot).replace("\\", "/").split("/")
            name = _display_name(rel)
            if not name:
                continue
            try:
                with open(path, "rb") as f:
                    raw = f.read(256 * 1024)
                man = json.loads(raw.decode("utf-8"))
            except (OSError, ValueError, UnicodeDecodeError):
                continue
            layers = man.get("layers") or []
            if not any(lay.get("mediaType") == "application/vnd.ollama.image.model" for lay in layers):
                continue
            caps = ["completion"]
            think_forced = False
            cfg = {}
            try:
                with open(_blob(root, (man.get("config") or {}).get("digest")), encoding="utf-8") as f:
                    cfg = json.load(f) or {}
            except (OSError, ValueError):
                cfg = {}
            fam = " ".join([str(cfg.get("model_family") or "")] + [str(x) for x in cfg.get("model_families") or []])
            if "bert" in fam.lower() or "embed" in name.lower():
                caps = ["embedding"]
            parser = str(cfg.get("parser") or "").lower()
            has_template = False
            for lay in layers:
                mt = lay.get("mediaType") or ""
                if mt.endswith(".projector"):
                    caps.append("vision")
                elif mt.endswith(".template") and (lay.get("size") or 0) < 256 * 1024:
                    try:
                        with open(_blob(root, lay.get("digest")), encoding="utf-8", errors="replace") as f:
                            tpl = f.read()
                    except OSError:
                        tpl = ""
                    has_template = bool(tpl.strip())
                    if ".Tools" in tpl:
                        caps.append("tools")
                    if ".Think" in tpl or ".IsThinkSet" in tpl:
                        caps.append("thinking")
                    # The same test model_registry applies to /api/show's template.
                    think_forced = bool(re.search(r"<think>\s*(?:\{\{-?\s*end\s*-?\}\}\s*)*$", tpl.strip()))
            if caps[0] == "completion":
                weights = next((lay for lay in layers if (lay.get("mediaType") or "").endswith(".model")), {})
                if parser:
                    caps += ["tools"] * (parser not in _PARSERS_NO_TOOLS) + ["thinking"] * (parser not in _PARSERS_NO_THINKING)
                facts = _gguf_facts(_blob(root, weights.get("digest"))) if "vision" not in caps or not has_template else {}
                if facts.get("vision"):
                    caps.append("vision")
                if not parser and not has_template:          # Ollama then uses the model file's own template
                    own = facts.get("chat_template") or ""
                    caps += ["tools"] * ("tools" in own) + ["thinking"] * ("enable_thinking" in own or "<think>" in own)
                caps = list(dict.fromkeys(caps))
            out[name] = {
                "name": name, "model": name,
                "size": sum(int(lay.get("size") or 0) for lay in layers),
                "digest": hashlib.sha256(raw).hexdigest(),
                "details": {"family": cfg.get("model_family"), "parameter_size": cfg.get("model_type"),
                            "quantization_level": cfg.get("file_type")},
                "capabilities": caps,
                "think_forced": think_forced,
            }
    return out
