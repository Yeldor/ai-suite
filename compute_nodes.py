"""Compute nodes: the client's handle on the machines that run AI ("hosts").

A host runs node/agent.py with its ComfyUI's own Python. It owns the models
folder, the download jobs and the ComfyUI "engines" (one per graphics card).
This module is the client side (see docs/compute-nodes.md):

  nodes.json      the hosts this client knows (created with defaults on first use) and
                  "selected": the one the whole Suite works on (hub switcher + Chat-Bot)
  LocalTransport  this computer: runs the agent as a subprocess (no console window)
  SshTransport    a machine over ssh: pushes node/* to it when it changed, runs the
                  agent there, and tunnels each remote engine port to localhost
  HttpTransport   a host on the LAN running node/host.py: the agent over POST /v1/agent,
                  engines through the host's token-checking engine proxy (no tunnels)
  Node            one host: label, transport, the card the user prefers, role, the
                  host's stored texts (store_get/store_set), its chat engine (llm())
  Engine          one ComfyUI on one card of a host: ensure() / stop() / url
  LlmEngine       the host's chat engine (Ollama): ensure() / stop() / base_url / headers

  discover() / pair() / forget()   find LAN hosts, pair with one (6-digit code), drop one
  get_selected() / set_selected()  the Suite-wide target

Every call into a host returns a dict and never raises; failures come back as
{"error": "<plain English>"}. (Exceptions: pair() and Node.store_get() raise HostError
with a plain message, so "couldn't ask" is never mistaken for "nothing there".) Nothing
here polls: hosts are only asked when the user opens or refreshes something.
"""
from __future__ import annotations

import base64
import contextlib
import hashlib
import ipaddress
import json
import os
import re
import select
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

import ssh_tunnel

APP_DIR = os.path.dirname(os.path.abspath(__file__))
NODE_DIR = os.path.join(APP_DIR, "node")
NODES_FILE = os.path.join(APP_DIR, "nodes.json")
if NODE_DIR not in sys.path:
    sys.path.insert(0, NODE_DIR)
import tlsconn  # noqa: E402  (node/tlsconn.py: hosts on the network are reached over TLS, their key pinned)
# What gets copied to a remote host (and hashed to know when to copy again): the agent,
# the host server + its admin page (Host settings starts it there on demand), and GPU sharing
# (docs/gpu-sharing.md): the turn board, the overlay ComfyUI tabs get and the waiting page.
AGENT_FILES = ("agent.py", "gpus.py", "vb_common.py", "appspecs.json", "host.py", "host_ui/admin.html",
               "share.py", "host_ui/overlay.js", "host_ui/waiting.html", "host_ui/join.html", "tlsconn.py")
# Of those, the ones a copy of the app may not have yet (added while GPU sharing is built): one
# that is missing here is left out of the copy and the hash (with a log line) instead of failing
# the deploy; it is copied once it exists. share_ctl.py comes in a later phase. share.py is NOT
# optional: host.py imports it at start-up, so a host without it couldn't start its server (a copy
# of the app missing it stops the deploy with a plain message instead).
OPTIONAL_AGENT_FILES = ("share_ctl.py", "host_ui/overlay.js", "host_ui/waiting.html", "host_ui/join.html")
_missing_logged: set = set()


def agent_files() -> tuple:
    """AGENT_FILES (+ share_ctl.py once it exists), leaving out an optional one this install
    doesn't have yet (checked on every deploy check)."""
    out = []
    for f in AGENT_FILES + tuple(f for f in OPTIONAL_AGENT_FILES if f not in AGENT_FILES):
        if f in OPTIONAL_AGENT_FILES and not os.path.isfile(os.path.join(NODE_DIR, f)):
            if f not in _missing_logged and f in AGENT_FILES:
                _missing_logged.add(f)
                _log(f"deploy: node/{f} isn't here yet, so it isn't copied to remote hosts")
            continue
        out.append(f)
    return tuple(out)


COMFY_BASE_PORT = 8188
HOST_PORT = 47800                   # node/host.py's default HTTP port
DISCOVERY_PORT = 47801              # ... and its UDP discovery port
DISCOVER_MSG = b"AIHOST-DISCOVER 1"
STORE_NAMES = ("axioms", "dogmas", "prefs", "theme")
STORE_MAX = 64 * 1024               # bytes per stored text (same limit as host.py)
OLLAMA_REMOTE_PORT = 11434          # the Ollama app on an ssh host (the Mac)
OLLAMA_APP_PORT = 11434             # ... and where an Ollama app on THIS computer listens
OLLAMA_TUNNEL_PORT = 11435          # this computer's end of the tunnel to an ssh host's Ollama
_PRIVATE_NETS = tuple(ipaddress.ip_network(n) for n in (
    "127.0.0.0/8", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "169.254.0.0/16",
    "::1/128", "fc00::/7", "fe80::/10"))
_NO_WINDOW = 0x08000000 if os.name == "nt" else 0          # CREATE_NO_WINDOW
try:                                # (Windows %LOCALAPPDATA%\AI Suite; macOS / Linux: osbits)
    import osbits as _osbits
    _LOG = os.path.join(_osbits.app_data_dir(create=False), "nodes.log")
except Exception:  # noqa: BLE001
    _LOG = os.path.join(os.environ.get("LOCALAPPDATA") or APP_DIR, "AI Suite", "nodes.log")
_file_lock = threading.RLock()                               # nodes.json read-modify-write
_os_lock_depth = 0                  # how deep this process holds nodes.json.lock (changed under _file_lock)
_last_selected = None               # the last "selected" read from (or written to) nodes.json


# --------------------------------------------------------------------------- helpers
def _log(msg: str) -> None:
    """Details for debugging go to a log file, never to the UI."""
    try:
        os.makedirs(os.path.dirname(_LOG), exist_ok=True)
        if os.path.isfile(_LOG) and os.path.getsize(_LOG) > 1_000_000:
            os.replace(_LOG, _LOG + ".old")
        with open(_LOG, "a", encoding="utf-8") as f:
            f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + msg.rstrip() + "\n")
    except OSError:
        pass


def _shq(s) -> str:
    """Quote one argument for a POSIX shell (the host's login shell over ssh)."""
    s = str(s)
    return "'" + s.replace("'", "'\"'\"'") + "'"


def _shq_path(p: str) -> str:
    """Quote a remote path but keep a leading ~ so the remote shell expands it."""
    p = str(p)
    if p == "~":
        return "~"
    if p.startswith("~/"):
        return "~/" + _shq(p[2:])
    return _shq(p)


def _run_capture(cmd: list, timeout: float, cwd: str | None = None, env: dict | None = None,
                 stdin_data: bytes | None = None):
    """Run a command, capture its output, never raise.

    Output goes to temp files rather than pipes: the agent may leave detached
    children behind (engines, download workers), and a child holding our pipe
    would make a pipe read hang. Only the process we started is killed on a
    timeout, never its children. stdin_data (optional) is fed from a temp file.
    Returns (code, stdout, stderr); code is None if the command could not start
    and "timeout" if it ran out of time.
    """
    try:
        with tempfile.TemporaryFile() as fo, tempfile.TemporaryFile() as fe, \
                tempfile.TemporaryFile() as fi:
            stdin = subprocess.DEVNULL
            if stdin_data is not None:
                fi.write(stdin_data)
                fi.flush()
                fi.seek(0)
                stdin = fi
            try:
                p = subprocess.Popen(cmd, stdout=fo, stderr=fe, stdin=stdin,
                                     cwd=cwd, env=env, creationflags=_NO_WINDOW)
            except OSError as e:
                return None, "", str(e)
            call = getattr(_tls, "call", None)       # the Node.run this belongs to (see abort_calls)
            if call is not None:
                call.procs.append(p)
                if call.aborted:                      # cut short before this process started
                    _kill_quietly(p)
            try:
                code = p.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                try:
                    p.kill()
                    p.wait(timeout=5)
                except Exception:  # noqa: BLE001
                    pass
                code = "timeout"
            fo.seek(0)
            fe.seek(0)
            return (code, fo.read().decode("utf-8", "replace"),
                    fe.read().decode("utf-8", "replace"))
    except OSError as e:
        return None, "", str(e)


def _kill_quietly(p) -> None:
    try:
        if p.poll() is None:
            p.kill()
    except Exception:  # noqa: BLE001
        pass


# --------------------------------------------------------------------------- closing
# Once the client is closing, the only host calls still allowed are its clean-up.
_CLEANUP_CMDS = frozenset({"engine-stop", "engine-release", "engine-sweep", "engines", "jobs", "job", "cancel"})
# Calls that change things on a host, some by starting processes there that outlive
# the call (engines, download workers). They are waited for, never cut short: killing
# one half-way could leave what it started unrecorded, where no clean-up finds it.
CHANGE_CMDS = frozenset({"install", "add", "engine-start", "engine-stop", "engine-release", "engine-sweep",
                         "cancel", "delete", "config-set", "store-set"})
CLOSING_MSG = "AI Suite is closing."

_closing = threading.Event()
_calls_cond = threading.Condition(threading.Lock())
_calls: set = set()                  # _Call objects in flight
_tls = threading.local()             # .call: the _Call this thread is running


class _Call:
    """One host call in flight: its node, its command, the processes it ran."""
    __slots__ = ("node", "cmd", "procs", "aborted")

    def __init__(self, node, cmd: str):
        self.node, self.cmd, self.procs, self.aborted = node, cmd, [], False


def closing() -> bool:
    return _closing.is_set()


def begin_shutdown() -> None:
    """From now on refuse every host call except the clean-up's own. Calls already
    in flight carry on (see wait_calls / abort_calls)."""
    with _calls_cond:
        _closing.set()


def _matching_calls(cmds, kinds, skip) -> list:
    return [c for c in _calls if (cmds is None or c.cmd in cmds)
            and (kinds is None or c.node.kind in kinds) and c.cmd not in skip]


def wait_calls(cmds=None, kinds=None, timeout: float = 30.0) -> bool:
    """Wait until no matching host call is in flight. True when none is left."""
    deadline = time.time() + timeout
    with _calls_cond:
        while _matching_calls(cmds, kinds, ()):
            left = deadline - time.time()
            if left <= 0:
                return False
            _calls_cond.wait(left)
        return True


def abort_calls(cmds=None, kinds=None, skip=CHANGE_CMDS) -> int:
    """Cut matching in-flight host calls short: kill the agent (or ssh) process
    each one runs, and only that process. Engines and download workers are
    detached and don't die with it. By default calls that change things on a host
    are left alone (skip). The aborted calls answer {"error": CLOSING_MSG}."""
    with _calls_cond:
        hit = _matching_calls(cmds, kinds, skip)
        for c in hit:
            c.aborted = True
    for c in hit:
        for p in list(c.procs):
            _kill_quietly(p)
    return len(hit)


def _last_json(out: str):
    """The agent's answer: the last stdout line that is a JSON object."""
    for line in reversed((out or "").strip().splitlines()):
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if isinstance(obj, dict):
            return obj
    return None


def _tail(text: str, n: int = 160) -> str:
    """Last meaningful stderr line, without traceback noise."""
    lines = [ln.strip() for ln in (text or "").strip().splitlines()
             if ln.strip() and not ln.startswith((" ", "\t", "Traceback"))]
    return (lines[-1] if lines else "")[:n]


# Local health checks must never go through a system proxy.
_DIRECT = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _http_ok(url: str, timeout: float = 2.0, headers: dict | None = None) -> bool:
    try:
        req = urllib.request.Request(url, headers=dict(headers or {}))
        with _DIRECT.open(req, timeout=timeout) as r:
            return 200 <= r.status < 300
    except (urllib.error.URLError, OSError, ValueError):
        return False


class HostError(Exception):
    """A plain-English problem reaching or pairing with a host (pair(), Node.store_get())."""


class StoreChanged(HostError):
    """Node.store_set(if_version=...): the host's text wasn't that version any more (someone saved
    in between), so nothing was written. known: the host said what it holds now; then .text is
    that text (None = nothing stored). .version: the host's version of what it holds now, when it
    said (else None)."""

    def __init__(self, message: str, known: bool = False, text=None, version: str | None = None):
        super().__init__(message)
        self.known, self.text, self.version = bool(known), text, version

    @classmethod
    def from_answer(cls, ans: dict, where: str) -> "StoreChanged":
        msg = f"The saved text on {where} changed just now, so it wasn't saved."
        v = ans.get("version") if isinstance(ans, dict) and isinstance(ans.get("version"), str) else None
        if isinstance(ans, dict) and "text" in ans and (ans["text"] is None or isinstance(ans["text"], str)):
            return cls(msg, known=True, text=ans["text"], version=v)
        return cls(msg, version=v)


def _etag_value(value) -> str:
    """A version as an ETag header carries it: quotes and a weak W/ prefix dropped."""
    v = str(value or "").strip()
    if v.startswith("W/"):
        v = v[2:].strip()
    if len(v) >= 2 and v[0] == v[-1] == '"':
        v = v[1:-1]
    return v


def _store_conflict(r) -> bool:
    """Is an agent's store-set answer "your version is out of date, nothing was written"?"""
    return isinstance(r, dict) and (r.get("conflict") is True or r.get("changed") is True
                                    or (r.get("ok") is False and "version" in r))


def _ip_private(text) -> bool | None:
    """True/False for an IP address (on a private network / this computer, or not);
    None when `text` is a name rather than an address."""
    try:
        ip = ipaddress.ip_address(str(text).strip("[]").split("%")[0])
    except ValueError:
        return None
    mapped = getattr(ip, "ipv4_mapped", None)
    if mapped is not None:
        ip = mapped
    return any(ip.version == n.version and ip in n for n in _PRIVATE_NETS)


def normalize_host_url(text: str) -> str:
    """What the user typed ('192.168.1.20', 'studio.local:47800', 'https://x/admin')
    -> 'http://<host>:<port>' (the address as this app keeps it; what goes over the network is TLS
    either way - see HttpTransport). ValueError with a plain message when it can't be used.
    LAN only: an IP address outside the private ranges is refused."""
    s = (text or "").strip()
    if not s:
        raise ValueError("Type the host's address first (for example 192.168.1.20).")
    if "://" not in s:
        s = "http://" + s
    try:
        u = urllib.parse.urlsplit(s)
        port = u.port
    except ValueError:
        raise ValueError("That address isn't right — type something like 192.168.1.20 or "
                         "studio.local.") from None
    if u.scheme.lower() not in ("http", "https"):
        raise ValueError("Type the host's address, for example 192.168.1.20 or studio.local.")
    host = (u.hostname or "").strip()
    if not host or u.username or u.password or not re.fullmatch(r"[A-Za-z0-9._:%-]+", host):
        raise ValueError("That doesn't look like an address — type something like 192.168.1.20 or "
                         "studio.local.")
    if _ip_private(host) is False:
        raise ValueError("That address isn't on your own network. For now, hosts can only be reached "
                         "on the same network (home or office).")
    netloc = f"[{host}]" if ":" in host else host
    return f"http://{netloc}:{port or HOST_PORT}"


def short_gpu_name(name: str | None) -> str:
    """'NVIDIA GeForce RTX 4050 Laptop GPU' -> 'RTX 4050'. Also cleans ComfyUI's
    'cuda:0 NVIDIA GeForce RTX 5070 Ti : cudaMallocAsync'."""
    s = (name or "").strip()
    if not s:
        return ""
    if " : " in s:
        s = s.split(" : ")[0]
    parts = s.split()
    if parts and ":" in parts[0] and parts[0].split(":")[0] in ("cuda", "xpu", "privateuseone", "mps"):
        parts = parts[1:]
    drop = {"nvidia", "geforce", "amd", "intel(r)", "(tm)", "gpu", "graphics"}
    parts = [p for p in parts if p.lower() not in drop]
    s = " ".join(parts).replace("Laptop", "").replace("(TM)", "").replace("(R)", "")
    return " ".join(s.split()) or (name or "").strip()


def device_label(rec: dict | None) -> str:
    """'RTX 5070 Ti · 16 GB', '+ · 9 GB in use' when it is busy, 'shared memory'."""
    if not rec:
        return ""
    name = short_gpu_name(rec.get("name")) or rec.get("id") or "?"
    if rec.get("vendor") == "cpu" or rec.get("id") == "cpu":
        return "Processor (no graphics card)"
    gib = 1 << 30                       # cards are sold in binary GB: 16303 MiB is "16 GB"
    vram = rec.get("vram_bytes") or 0
    if rec.get("shared"):
        mem = f"{vram / gib:.0f} GB shared memory" if vram >= 2 * gib else "shared memory"
    else:
        mem = f"{vram / gib:.0f} GB" if vram else ""
    label = f"{name} · {mem}" if mem else name
    used = rec.get("memory_used_bytes")
    # Only worth saying when something else (a game?) is holding real memory.
    if used and not rec.get("shared") and used >= 1.5 * gib and (not vram or used >= 0.2 * vram):
        label += f" · {used / gib:.0f} GB in use"
    return label


def _plain_failure(code, out: str, err: str, where: str, python: str) -> str:
    """Turn a run that printed no JSON answer into one plain sentence."""
    low = (err or "").lower()
    if code == "timeout":
        return f"{where} took too long to answer. Give it a minute, then try again."
    if code is None:
        return f"Couldn't start the host helper for {where}: {_tail(err) or 'unknown problem'}"
    if code == 255 and ("ssh:" in low or "connect" in low or "resolve" in low or "timed out" in low
                        or "permission denied" in low or "host key" in low):
        if "permission denied" in low or "publickey" in low:
            return (f"{where} refused the sign-in key. The ssh key set up for it isn't accepted "
                    "any more.")
        return f"Can't reach {where} — it may be asleep, switched off or not on this network."
    if "agent.py" in low and ("can't open file" in low or "no such file" in low):
        return f"The host helper isn't installed on {where} yet."
    py = os.path.expanduser(python or "").lower()
    if code in (127, 9009) or (py and py.split("/")[-1] in low and
                                ("no such file" in low or "not found" in low)):
        return f"{where} doesn't have the Python this needs ({python})."
    return f"{where} gave no answer" + (f" ({_tail(err)})." if _tail(err) else ".")


# Did this thread's last LAN host request get no answer at all - nothing listening there, the connection cut (its Suite
# restarting, asleep)? Not a timeout, not an answer with an error in it (a 200 can carry one). Engine._start reads it
# right after its engine-start, on the same thread.
_NO_ANSWER = threading.local()


def last_request_unanswered() -> bool:
    return bool(getattr(_NO_ANSWER, "last", False))


def _unreached(r) -> bool:
    """Did a LAN host call not reach it (no answer: asleep, switched off - or the host failing, 5xx)? A refusal is an
    answer."""
    if not isinstance(r, dict) or not r.get("error"):
        return False
    st = r.get("status")
    return st is None or (isinstance(st, int) and st >= 500)


def stop_refusal(r, port=None) -> str | None:
    """Why an engine-stop answer didn't stop the engine on `port`, in the host's
    words; None when it did (or there was nothing left to stop). The host answers
    ok but leaves a process alone when it can't check or kill it, and says so in
    `message` without listing the port in `stopped`."""
    if not isinstance(r, dict):
        return "The host gave an answer this app doesn't understand."
    if r.get("error"):
        return str(r["error"])
    msg = r.get("message")
    if not msg:
        return None
    stopped = set()
    for p in r.get("stopped") or []:
        try:
            stopped.add(int(p))
        except (TypeError, ValueError):
            pass
    if (port and int(port) in stopped) or (not port and stopped):
        return None
    return str(msg)


# --------------------------------------------------------------------------- leases
# Who needs an engine is recorded on its host (engines.json "leases", docs/gpu-sharing.md §5):
# an engine stops only when nobody's lease is left. This computer's programs hold "proc"
# leases (live while the program runs); the Suite holds "named" leases on ssh hosts, which run
# out on their own (12 h, renewed on opens) in case this computer vanishes.
SSH_LEASE_TTL = 43200
LEASE_RENEW_S = 600                  # an open renews an ssh host's lease taken longer ago than this
FEATURES_TTL = 600                   # a LAN host's hello "features" are asked again after this long


def _unknown_option(r, prefix: str) -> bool:
    """Did an older host helper turn the call down because it doesn't know an option yet?"""
    return isinstance(r, dict) and str(r.get("error") or "").startswith("Unknown option " + prefix)


def _unknown_command(r, cmd: str) -> bool:
    return isinstance(r, dict) and str(r.get("error") or "").startswith(f"Unknown command '{cmd}'")


_LEASE_NAME = None                   # the name this process uses (fixed once chosen)


def pc_lease_names() -> list:
    """The names this computer's Suite gives its leases on ssh hosts: pc-suite@<this computer's
    host id> (its host server's identity), and before it ever had one, pc-suite@host-<computer
    name>. The first is the one this process uses (chosen once, so a host id made later in the
    session doesn't split its leases); every one is cleaned up at start-up and on exit."""
    global _LEASE_NAME
    names = []
    hid = re.sub(r"[^A-Za-z0-9._-]", "", str(_own_host_id() or ""))[:40]
    if hid:
        names.append(f"pc-suite@{hid}")
    pcname = re.sub(r"[^A-Za-z0-9._-]+", "-", socket.gethostname() or "").strip("-")[:40] or "pc"
    names.append(f"pc-suite@host-{pcname}")
    if _LEASE_NAME is None:
        _LEASE_NAME = names[0]
    return [_LEASE_NAME] + [n for n in names if n != _LEASE_NAME]


def _ports(seq) -> set:
    out = set()
    for p in seq or []:
        try:
            out.add(int(p))
        except (TypeError, ValueError):
            pass
    return out


def other_users(users, mine_by: str | None = None, mine: int = 1) -> list:
    """users[] from the host ({role, by, label[, live]}) without this program's own lease(s):
    `mine` entries whose `by` is mine_by are dropped. Leases the host says are dead are dropped."""
    out, left = [], int(mine or 0)
    for u in users or []:
        if not isinstance(u, dict) or u.get("live") is False:
            continue
        if left > 0 and mine_by and u.get("by") == mine_by:
            left -= 1
            continue
        out.append(u)
    return out


# What the chat app calls itself on a lease ("bootleg": copies from before 2026-12-24, when it had another name).
CHAT_BY = ("chat-bot", "bootleg")


def _host_user(u) -> bool:
    """Is this users[] entry a host server's lease (held for other computers on the network)?"""
    return isinstance(u, dict) and (u.get("role") == "host" or u.get("by") == "host")


def describe_users(users) -> str:
    """'Chat-Bot', 'Chat-Bot and another computer on your network' — who users[] are,
    in plain words ('' for nobody)."""
    names = _user_names(users)
    if not names:
        return ""
    if len(names) == 1:
        return names[0]
    return ", ".join(names[:-1]) + " and " + names[-1]


def _user_names(users) -> list:
    names = []
    for u in users or []:
        if not isinstance(u, dict):
            continue
        by, role = str(u.get("by") or ""), str(u.get("role") or "")
        if by in CHAT_BY:
            n = "Chat-Bot"
        elif role == "host" or by == "host":
            n = "another computer on your network"
        elif by == "ssh-suite":
            n = "AI Suite on another computer"
        elif by == "suite":
            n = "AI Suite"
        elif by in ("unknown", "app", "named", ""):
            n = "another program"
        else:
            n = re.sub(r"[\x00-\x1f\x7f]", "", str(u.get("label") or by))[:60].strip() or "another program"
        if n not in names:
            names.append(n)
    return names


def using_phrase(users) -> str:
    """'Chat-Bot is using it', 'AI Suite and another computer on your network are using it'
    ('' for nobody) — for the Stop buttons' "stop it for everyone?" question."""
    who = describe_users(users)
    if not who:
        return ""
    return who + (" are" if len(_user_names(users)) > 1 else " is") + " using it"


def fullscreen_app():
    """Is a full-screen program (a game, a presentation) up on this computer? One read-only call
    (shell32 SHQueryUserNotificationState: 2 busy, 3 Direct3D full screen, 4 presentation mode);
    no graphics card or other program is touched. False off Windows; None when it couldn't be
    asked (callers then take the game's side)."""
    if os.name != "nt":
        return False
    try:
        import ctypes
        state = ctypes.c_int(0)
        if ctypes.windll.shell32.SHQueryUserNotificationState(ctypes.byref(state)) != 0:
            return None
        return state.value in (2, 3, 4)
    except Exception:  # noqa: BLE001
        return None


KEEP_WARM_MINUTES = 3                # docs/gpu-sharing.md §3.4 keep_warm_minutes (0-30)


def share_keep_warm_s(node) -> int:
    """How long (seconds) this computer's host keeps a picture engine ready after the Suite lets
    go of it while the computer is shared: the owner's keep_warm_minutes from the host's
    share.json (an unreadable or out-of-range value means the default, 3 minutes)."""
    minutes = KEEP_WARM_MINUTES
    home = node.host_home() if node is not None and node.kind == "local" else None
    if home:
        try:
            with open(os.path.join(home, "share.json"), encoding="utf-8") as f:
                settings = (json.load(f) or {}).get("settings") or {}
            v = settings.get("keep_warm_minutes")
            if isinstance(v, (int, float)) and not isinstance(v, bool) and 0 <= v <= 30:
                minutes = v
        except (OSError, ValueError, AttributeError, TypeError):
            pass
    return int(minutes * 60)


# --------------------------------------------------------------------------- orphan tunnels
# A client that crashed (or was ended from Task Manager) before ssh_tunnel tied its
# tunnels to its own lifetime left them running. The start-up sweep stops those;
# tunnel() waits for it so it never adopts a tunnel that is about to be stopped.
_sweep_idle = threading.Event()
_sweep_idle.set()
_TUNNEL_L = re.compile(r"(?:^|\s)-L\s*(\d+):127\.0\.0\.1:(\d+)(?=\s|$)")
_FLAG_N = re.compile(r"(?:^|\s)-N(?=\s|$)")
_PS_SSH = (
    "$ps=@(Get-CimInstance Win32_Process -Property ProcessId,ParentProcessId,Name,CommandLine,CreationDate);"
    "$born=@{};foreach($p in $ps){$born[[uint32]$p.ProcessId]=$p.CreationDate};"
    "ConvertTo-Json -Compress -InputObject @($ps|Where-Object{$_.Name -eq 'ssh.exe'}|ForEach-Object{"
    "$b=$born[[uint32]$_.ParentProcessId];"
    "[pscustomobject]@{pid=[int]$_.ProcessId;parent=[bool]($b -and $b -le $_.CreationDate);"
    "cmd=[string]$_.CommandLine}})")


def _ssh_processes() -> list:
    """[(pid, parent_alive, command line)] for running ssh clients; [] if unknown."""
    res = []
    if os.name == "nt":
        code, out, err = _run_capture(["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy",
                                       "Bypass", "-Command", _PS_SSH], 60)
        try:
            rows = json.loads((out or "").strip() or "[]")
        except ValueError:
            _log(f"orphan tunnels: process list unreadable (code={code}) {err[-300:]}")
            return []
        for r in rows if isinstance(rows, list) else [rows]:
            if isinstance(r, dict) and r.get("pid"):
                res.append((int(r["pid"]), bool(r.get("parent")), str(r.get("cmd") or "")))
        return res
    code, out, _ = _run_capture(["ps", "-axo", "pid=,ppid=,command="], 20)
    for line in (out or "").splitlines():
        parts = line.split(None, 2)
        if len(parts) == 3 and parts[0].isdigit() and parts[1].isdigit() \
                and os.path.basename(parts[2].split()[0]) == "ssh":
            res.append((int(parts[0]), parts[1] != "1", parts[2]))   # orphans belong to pid 1
    return res


def _is_engine_tunnel(cmd: str, ranges: list) -> bool:
    """Is this command line one of our engine tunnels (ssh_tunnel's command, to
    127.0.0.1, on a local port from a tunnel range)? Chat-Bot's Ollama
    tunnel and every other ssh are never matched."""
    if "ExitOnForwardFailure=yes" not in cmd or not _FLAG_N.search(cmd):
        return False
    m = _TUNNEL_L.search(cmd)
    return bool(m) and any(lo <= int(m.group(1)) <= hi for lo, hi in ranges)


def _sweep_orphan_tunnels(ranges: list) -> int:
    killed = 0
    try:
        for pid, parent_alive, cmd in _ssh_processes():
            if parent_alive or pid == os.getpid() or not _is_engine_tunnel(cmd, ranges):
                continue
            try:
                os.kill(pid, signal.SIGTERM)
                killed += 1
                _log(f"stopped a leftover engine tunnel (pid {pid}): {cmd[:200]}")
            except OSError as e:
                _log(f"couldn't stop leftover tunnel pid {pid}: {e}")
    except Exception as e:  # noqa: BLE001
        _log(f"orphan tunnel sweep failed: {type(e).__name__}: {e}")
    return killed


def start_orphan_tunnel_sweep(nodes) -> None:
    """Once at start-up, in the background: stop engine tunnels whose client is gone.
    Tunnels a running client owns (their parent is alive) are never touched."""
    ranges = [(n.transport.tunnel_base, n.transport.tunnel_base + 990)
              for n in nodes if getattr(n, "kind", "") == "ssh"]
    if not ranges:
        return
    _sweep_idle.clear()                  # before the thread starts: tunnel() must wait from now

    def work():
        try:
            _sweep_orphan_tunnels(ranges)
        finally:
            _sweep_idle.set()
    threading.Thread(target=work, daemon=True).start()


# --------------------------------------------------------------------------- transports
class LocalTransport:
    """Runs the agent on this computer as a subprocess, with no console window."""

    kind = "local"

    def __init__(self, python: str | None, agent_dir: str, home: str | None = None,
                 label: str = "This computer"):
        self.python = python
        self.agent_dir = agent_dir
        self.home = home
        self.label = label

    def run(self, args: list, timeout: float = 60, stdin: bytes | None = None) -> dict:
        # (ComfyUI's own Python when there is one; else this app's: the agent is standard library only,
        # so chat, cards and downloads work on a computer without ComfyUI, and the agent says plainly
        # that pictures need ComfyUI - its comfy_root / comfy_python settings point it at one)
        py = self.python if self.python and os.path.isfile(self.python) else own_python()
        agent = os.path.join(self.agent_dir, "agent.py")
        if not os.path.isfile(agent):
            return {"error": "This copy of AI Suite is missing its host helper (node/agent.py)."}
        cmd = [py, agent] + (["--home", self.home] if self.home else []) + [str(a) for a in args]
        env = dict(os.environ, PYTHONIOENCODING="utf-8")
        for k in ("PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV", "__PYVENV_LAUNCHER__"):
            env.pop(k, None)            # the Suite's own venv must not leak into ComfyUI's Python
        code, out, err = _run_capture(cmd, timeout, cwd=self.agent_dir, env=env, stdin_data=stdin)
        ans = _last_json(out)
        if ans is not None:
            return ans
        _log(f"local {args[:1]} code={code}\nstdout: {out[-1500:]}\nstderr: {err[-3000:]}")
        return {"error": _plain_failure(code, out, err, self.label, py)}


class _Tunnel(ssh_tunnel.TunnelManager):
    """ssh_tunnel.TunnelManager plus a non-default ssh port."""

    def __init__(self, *a, ssh_port: int = 22, **kw):
        super().__init__(*a, **kw)
        self.ssh_port = int(ssh_port or 22)

    def _cmd(self) -> list:
        cmd = super()._cmd()
        if self.ssh_port != 22:
            cmd[1:1] = ["-p", str(self.ssh_port)]
        return cmd


class SshTransport:
    """Runs the agent on another machine over ssh (key sign-in only, never a prompt)."""

    kind = "ssh"
    # (user@host, agent_dir) -> hash of the agent files known to be on that host.
    # Class-level so the check happens once per process, not once per Node object.
    _deployed: dict = {}
    _deploy_lock = threading.Lock()

    def __init__(self, host: str, user: str | None, key_path: str | None, port: int = 22,
                 python: str = "~/ComfyUI/.venv/bin/python", agent_dir: str = "~/ai-host/node",
                 home: str | None = None, tunnel_base: int = 18188, label: str = "the host"):
        self.host = host or ""
        self.user = user or ""
        self.key_path = os.path.expanduser(key_path) if key_path else ""
        self.port = int(port or 22)
        self.python = python or "python3"
        self.agent_dir = (agent_dir or "~/ai-host/node").rstrip("/")
        self.home = home
        self.tunnel_base = int(tunnel_base or 18188)
        self.label = label
        self._tunnels: dict = {}                 # remote port -> _Tunnel
        self._tun_lock = threading.Lock()

    # --- ssh plumbing --------------------------------------------------------
    def _target(self) -> str:
        return f"{self.user}@{self.host}" if self.user else self.host

    def _opts(self, port_flag: str) -> list:
        o = ["-o", "BatchMode=yes", "-o", "ConnectTimeout=8", "-o", "StrictHostKeyChecking=accept-new"]
        if self.port != 22:
            o += [port_flag, str(self.port)]
        if self.key_path and os.path.isfile(self.key_path):
            o += ["-i", self.key_path]
        return o

    def exec(self, remote_cmd: str, timeout: float = 20, stdin: bytes | None = None):
        """One shell command on the host. Returns (code, stdout, stderr); never raises."""
        if not self.host:
            return None, "", "no host name configured"
        return _run_capture(["ssh"] + self._opts("-p") + [self._target(), remote_cmd], timeout,
                            stdin_data=stdin)

    # --- the agent -------------------------------------------------------------
    @staticmethod
    def _local_hash(files=None):
        h = hashlib.sha256()
        for name in files or agent_files():
            path = os.path.join(NODE_DIR, name)
            if not os.path.isfile(path):
                return None, name
            h.update(name.encode() + b"\0")
            with open(path, "rb") as f:
                h.update(f.read())
            h.update(b"\0")
        return h.hexdigest(), None

    def ensure_agent(self):
        """Copy node/* to the host when its copy differs from ours. (ok, message)."""
        if not self.host:
            return False, f"No address is set for {self.label} (nodes.json, or MAC_SSH_HOST in .env)."
        files = agent_files()
        digest, missing = self._local_hash(files)
        if digest is None:
            return False, f"This copy of AI Suite is missing its host helper (node/{missing})."
        key = (self._target(), self.agent_dir)
        with SshTransport._deploy_lock:
            if SshTransport._deployed.get(key) == digest:
                return True, "ok"
            rdir = _shq_path(self.agent_dir)
            code, out, err = self.exec(f"cat {rdir}/.agent_hash 2>/dev/null; echo", timeout=25)
            if code != 0:
                _log(f"ensure_agent check {key}: code={code} {err[-500:]}")
                return False, _plain_failure(code, out, err, self.label, self.python)
            if out.strip() == digest:
                SshTransport._deployed[key] = digest
                return True, "ok"
            # One folder per sub-folder of the agent files ("" = the agent folder itself).
            groups: dict = {}
            for name in files:
                groups.setdefault(name.rpartition("/")[0], []).append(name)
            dirs = " ".join(_shq_path(self.agent_dir + (f"/{sub}" if sub else "")) for sub in groups)
            code, out, err = self.exec(f"mkdir -p {dirs}", timeout=25)
            if code != 0:
                return False, f"Couldn't make a folder for the host helper on {self.label}: {_tail(err)}"
            # scp paths: relative ones are relative to the remote home (no ~ needed);
            # run from node/ so Windows drive letters never look like "host:path".
            dest = self.agent_dir[2:] if self.agent_dir.startswith("~/") else self.agent_dir
            for sub, names in groups.items():
                target = f"{self._target()}:{dest}/" + (f"{sub}/" if sub else "")
                code, out, err = _run_capture(["scp", "-q"] + self._opts("-P") + names + [target],
                                              180, cwd=NODE_DIR)
                if code != 0:
                    _log(f"ensure_agent scp {key} {sub or '.'}: code={code} {err[-1000:]}")
                    return False, f"Couldn't copy the host helper to {self.label}: {_tail(err) or 'copy failed'}"
            code, out, err = self.exec(f"printf %s {digest} > {rdir}/.agent_hash", timeout=25)
            if code != 0:
                return False, f"Couldn't finish setting up the host helper on {self.label}: {_tail(err)}"
            SshTransport._deployed[key] = digest
            _log(f"agent deployed to {key}")
            return True, "deployed"

    def run(self, args: list, timeout: float = 60, stdin: bytes | None = None) -> dict:
        """stdin: bytes for the agent's standard input (store-set NAME --b64 - reads its text
        there: too long for a command line)."""
        ok, msg = self.ensure_agent()
        if not ok:
            return {"error": msg}
        cmd = " ".join([_shq_path(self.python), _shq_path(self.agent_dir + "/agent.py")]
                       + (["--home", _shq_path(self.home)] if self.home else [])
                       + [_shq(a) for a in args])
        code, out, err = self.exec(cmd, timeout=timeout, stdin=stdin)
        ans = _last_json(out)
        if ans is not None:
            return ans
        _log(f"ssh {self._target()} {args[:1]} code={code}\nstdout: {out[-1500:]}\nstderr: {err[-3000:]}")
        return {"error": _plain_failure(code, out, err, self.label, self.python)}

    # --- tunnels to remote engines ---------------------------------------------
    def local_port_for(self, remote_port: int) -> int:
        off = int(remote_port) - COMFY_BASE_PORT
        if off < 0 or off > 900:
            off = 900 + int(remote_port) % 90       # an odd base_port: stay in our own range
        return self.tunnel_base + off

    def tunnel(self, remote_port: int):
        """Forward localhost:<local port> to the host's 127.0.0.1:<remote_port>.
        Reuses a healthy tunnel. Returns (ok, message)."""
        remote_port = int(remote_port)
        _sweep_idle.wait(45)                    # never adopt a leftover the start-up sweep stops
        with self._tun_lock:
            t = self._tunnels.get(remote_port)
            if t is not None and (t.proc is None or t.proc.poll() is None) and t.ollama_up():
                return True, "ok"
            if t is not None:
                t.stop()
                self._tunnels.pop(remote_port, None)
            if not self.host:
                return False, f"No address is set for {self.label}."
            t = _Tunnel(host=self.host, user=self.user, key_path=self.key_path or None,
                        local_port=self.local_port_for(remote_port), remote_host="127.0.0.1",
                        remote_port=remote_port, health_path="/system_stats", ssh_port=self.port)
            ok, msg = t.start(wait=15.0)
            if not ok:
                t.stop()
                _log(f"tunnel {self._target()}:{remote_port}: {msg}")
                return False, (f"ComfyUI started on {self.label} but this computer couldn't connect to it. "
                               "Check the network and try again.")
            self._tunnels[remote_port] = t
            return True, "ok"

    def close_tunnel(self, remote_port: int) -> None:
        with self._tun_lock:
            t = self._tunnels.pop(int(remote_port), None)
        if t is not None:
            t.stop()

    def close_tunnels(self) -> None:
        with self._tun_lock:
            ts, self._tunnels = list(self._tunnels.values()), {}
        for t in ts:
            t.stop()


class HttpTransport:
    """A host on the LAN running node/host.py, reached with the key it gave this
    computer when they were paired (Authorization: Bearer). The agent runs behind
    POST /v1/agent; engines are reached through the host's engine proxy, whose first
    page load hands the key over as a cookie (auth_url), so no tunnels are needed.

    Encryption: a host on the network is never spoken to in plain http. Every port of it is
    reached through a tlsconn.PinnedRelay on this computer's 127.0.0.1 (urllib, requests, the app's
    windows and their WebSockets speak plain http to that; only TLS crosses the network), which
    accepts the host only while its public key is the pinned one (`pin`: nodes.json "tls_pin", taken
    when pairing; a host paired before encryption is pinned the first time it answers). Only an
    address on this computer itself (this computer's own host server, an ssh tunnel - which ssh
    encrypts) is spoken to directly."""

    kind = "http"

    def __init__(self, url: str, token: str | None, label: str = "the host", host_id: str | None = None,
                 pin: str | None = None, node_id: str | None = None):
        try:
            self.url = normalize_host_url(url) if url else ""
        except ValueError as e:
            _log(f"http node {label!r}: unusable address {url!r}: {e}")
            self.url = ""
        self.token = token or ""
        self.label = label
        self.host_id = host_id
        self.pin = pin or None
        self.node_id = node_id
        self._relays: dict = {}           # (host name, port) -> tlsconn.PinnedRelay
        self._relay_lock = threading.Lock()

    # --- encryption ------------------------------------------------------------------
    @property
    def direct(self) -> bool:
        """This computer itself (no network in between): spoken to directly."""
        return self.hostname.lower() in ("127.0.0.1", "localhost", "::1")

    def _pinned(self, seen: str) -> None:
        """The relay saw the host's key while none was pinned: pin it (and keep it, for a paired host)."""
        if self.pin:
            return
        self.pin = seen
        if self.node_id:
            save_node_field(self.node_id, "tls_pin", seen)
        _log(f"{self.label}: pinned its security key {tlsconn.short_code(seen)}")

    def wire(self, port) -> int:
        """The port on this computer's 127.0.0.1 that carries plain http to <host>:<port> over TLS."""
        key = (self.hostname, int(port))
        with self._relay_lock:
            r = self._relays.get(key)
            if r is None or r.closed:
                r = tlsconn.PinnedRelay(self.hostname, int(port), lambda: self.pin, on_pin=self._pinned)
                self._relays[key] = r
            return r.local_port

    @property
    def wire_url(self) -> str:
        """Where requests to the host's own port actually go: the relay (or the host itself, when it
        is this computer)."""
        if not self.url or self.direct:
            return self.url
        return f"http://127.0.0.1:{self.wire(urllib.parse.urlsplit(self.url).port or HOST_PORT)}"

    def tls_problem(self):
        """Why the last connection to this host was refused by its relay (a key that changed, a host
        without encryption), else None."""
        with self._relay_lock:
            errs = [r.last_error for r in self._relays.values() if r.last_error]
        return errs[-1] if errs else None

    # --- addresses ------------------------------------------------------------------
    @property
    def hostname(self) -> str:
        if not self.url:
            return ""
        return urllib.parse.urlsplit(self.url).hostname or ""

    def origin(self, port) -> str:
        """An engine proxy's address, as a browser origin: its relay on this computer (TLS to
        <the host>:<port>), or http://<the host>:<port> when the host is this computer."""
        h = self.hostname
        if not self.direct:
            return f"http://127.0.0.1:{self.wire(port)}"
        return f"http://{f'[{h}]' if ':' in h else h}:{int(port)}"

    def auth_url(self, port, next_path: str = "/") -> str:
        """The engine proxy's first-load address: it checks the key, sets it as a cookie
        for that origin and redirects to next_path (so ComfyUI's own requests and its
        WebSocket carry it). Through the TLS relay the window's origin is http://127.0.0.1, so the
        host is asked for a cookie without Secure (relay=1), which such an origin can keep."""
        q = {"token": self.token, "next": next_path or "/"}
        if not self.direct:
            q["relay"] = "1"
        return self.origin(port) + "/__aihost_auth?" + urllib.parse.urlencode(q)

    def auth_headers(self) -> dict:
        return {"Authorization": "Bearer " + self.token} if self.token else {}

    # --- requests -------------------------------------------------------------------
    def request(self, method: str, path: str, body=None, ctype: str | None = None,
                timeout: float = 60.0, auth: bool = True, headers: dict | None = None,
                answer_headers: dict | None = None):
        """(HTTP status, body bytes, problem). status is None when the host couldn't be
        reached (problem then says so in plain English). Never raises. answer_headers: a dict
        filled with the answer's headers (names in lower case)."""
        _NO_ANSWER.last = False
        if not self.url:
            return None, b"", f"No usable address is set for {self.label}."
        extra, headers = headers, {"User-Agent": "ai-suite", "Accept": "application/json"}
        if auth:
            headers.update(self.auth_headers())
        headers.update(extra or {})
        data = None
        if body is not None:
            data = body if isinstance(body, (bytes, bytearray)) else json.dumps(body).encode("utf-8")
            headers["Content-Type"] = ctype or "application/json"
        try:
            base = self.wire_url
        except OSError as e:                     # (no free port on this computer for the relay)
            return None, b"", f"This computer couldn't open an encrypted connection to {self.label}: {e}"
        req = urllib.request.Request(base + path, data=data, method=method, headers=headers)
        try:
            with _DIRECT.open(req, timeout=timeout) as r:
                if answer_headers is not None:
                    answer_headers.update({k.lower(): v for k, v in r.headers.items()})
                return r.status, r.read(), None
        except urllib.error.HTTPError as e:
            try:
                raw = e.read()
            except Exception:  # noqa: BLE001
                raw = b""
            if answer_headers is not None and e.headers is not None:
                answer_headers.update({k.lower(): v for k, v in e.headers.items()})
            try:
                e.close()
            except Exception:  # noqa: BLE001
                pass
            return e.code, raw, None
        except (socket.timeout, TimeoutError):
            return None, b"", f"{self.label} took too long to answer. Give it a minute, then try again."
        except (urllib.error.URLError, OSError, ValueError) as e:
            reason = getattr(e, "reason", e)
            if isinstance(reason, (socket.timeout, TimeoutError)):
                return None, b"", f"{self.label} took too long to answer. Give it a minute, then try again."
            _log(f"http {self.url}{path.split('?')[0]}: {type(e).__name__}: {reason}")
            _NO_ANSWER.last = True
            why = None if self.direct else self.tls_problem()
            if why:
                return None, b"", why
            return None, b"", (f"Can't reach {self.label} — it may be switched off, asleep, or not on this "
                               "network right now.")

    def call(self, method: str, path: str, body=None, timeout: float = 60.0, auth: bool = True) -> dict:
        """A JSON request. Always a dict; failures are {"error": plain English, "status": code}."""
        status, raw, problem = self.request(method, path, body, timeout=timeout, auth=auth)
        if status is None:
            return {"error": problem}
        try:
            obj = json.loads(raw.decode("utf-8")) if raw else {}
        except (ValueError, UnicodeDecodeError):
            obj = None
        if status == 401:
            return {"error": f"This computer isn't paired with {self.label} any more (its owner may have "
                             "removed it). Remove it from the list and add it again with a new code.",
                    "status": 401}
        if not isinstance(obj, dict):
            _log(f"http {self.url}{path}: status {status}, not JSON: {raw[:200]!r}")
            return {"error": f"{self.label} gave an answer this app doesn't understand.", "status": status}
        if status >= 400:
            obj.setdefault("error", f"{self.label} turned that down (code {status}).")
            obj["status"] = status
        return obj

    def run(self, args: list, timeout: float = 60, stdin: bytes | None = None) -> dict:
        if stdin is not None:
            return {"error": "That isn't available through a host on the network."}
        # The host runs the agent in-process; give the network a little slack on top.
        return self.call("POST", "/v1/agent", {"args": [str(a) for a in args]}, timeout=timeout + 10)

    def hello(self, timeout: float = 4.0) -> dict:
        return self.call("GET", "/v1/hello", timeout=timeout, auth=False)

    def me(self, timeout: float = 10.0) -> dict:
        return self.call("GET", "/v1/me", timeout=timeout)

    # --- the host's stored texts (axioms, dogmas, prefs, theme) ---------------------
    def store_get(self, name: str):
        """The text, or None when the host has none stored. HostError when it couldn't be asked."""
        return self.store_read(name)[0]

    def store_read(self, name: str) -> tuple:
        """(text, version): the text (None when the host has none stored) and the host's version
        of it from the ETag header (None from a host that doesn't send one). HostError when it
        couldn't be asked."""
        hdrs: dict = {}
        status, raw, problem = self.request("GET", f"/v1/store/{name}", timeout=20, answer_headers=hdrs)
        if status is None:
            raise HostError(problem)
        etag = hdrs.get("etag")
        version = _etag_value(etag) if etag is not None else None
        if status == 200:
            return raw.decode("utf-8", "replace"), version
        if status == 404:
            try:
                if (json.loads(raw.decode("utf-8")) or {}).get("error") == "not set":
                    return None, version
            except (ValueError, UnicodeDecodeError, AttributeError):
                pass
        err = self.call_error(status, raw)
        raise HostError(err)

    def store_set(self, name: str, text: str, if_version: str | None = None, if_missing: bool = False):
        """Save a stored text. (ok, message). if_version: only if the host's text is still that
        version (store_read's; '' = nothing stored) — sent as If-Match; a host that finds it
        changed writes nothing and answers 409 {error, text, version} (or 412): StoreChanged is
        raised. if_missing: only if nothing is stored there yet (If-None-Match: *); when something
        is, nothing is written and the answer is (True, "kept"). (Hosts from before those checks
        ignore the headers.)"""
        hdrs = {}
        if if_version is not None:
            hdrs["If-Match"] = f'"{if_version}"'
        if if_missing:
            hdrs["If-None-Match"] = "*"
        status, raw, problem = self.request("PUT", f"/v1/store/{name}", body=text.encode("utf-8"),
                                            ctype="text/plain; charset=utf-8", timeout=20, headers=hdrs or None)
        if status is None:
            return False, problem
        if status == 200:
            return True, "saved"
        try:
            obj = json.loads(raw.decode("utf-8")) if raw else {}
        except (ValueError, UnicodeDecodeError):
            obj = {}
        obj = obj if isinstance(obj, dict) else {}
        if if_missing and if_version is None and (status == 412 or (status == 409 and (
                obj.get("conflict") or "text" in obj or "version" in obj))):
            return True, "kept"              # someone stored it first: theirs stays
        if if_version is not None and (status == 412 or (status == 409 and (
                obj.get("conflict") or "text" in obj or "version" in obj))):
            raise StoreChanged.from_answer(obj, self.label)
        return False, self.call_error(status, raw)

    def call_error(self, status: int, raw: bytes) -> str:
        if status == 401:
            return (f"This computer isn't paired with {self.label} any more. Remove it from the list and add "
                    "it again with a new code.")
        try:
            msg = (json.loads(raw.decode("utf-8")) or {}).get("error")
        except (ValueError, UnicodeDecodeError, AttributeError):
            msg = None
        return str(msg or f"{self.label} turned that down (code {status}).")


# --------------------------------------------------------------------------- engines
class Engine:
    """One ComfyUI process on one device of a host.

    ensure() is safe to call from many threads: while a start is in flight a
    second caller waits for it and gets its result instead of a "busy" error.

    One card has one Engine object. An Engine made before its card was known
    (device None: the host couldn't say which card is its default) learns the card
    from the host's answer; when that card already has an Engine here, it hands
    over to it and current() returns that one. Callers that keep an Engine after
    ensure() use current().

    On a LAN host (kind http) the engine is reached through the host's engine proxy:
    local_port is then the proxy's port on the host, url its origin, and open_url the
    first-load address that hands this computer's key over as a cookie.

    Leases (this computer and ssh hosts; docs/gpu-sharing.md §5): ensure() records on the host
    that this program needs the engine; stop() lets go of that (engine-release), and the host
    stops the engine only when nobody else needs it. stop(force=True) is the Stop button's
    "stop it for everyone" (engine-stop).
    """

    kind = "comfy"
    lease_by = "suite"                   # who this program is in the host's list of users
    default_label = "ComfyUI"

    def __init__(self, node: "Node", device: str | None):
        self.node = node
        self.device = device             # None = the host's default image device
        self.device_name = ""            # short display name ("RTX 5070 Ti")
        self.port = None                 # port on the host
        self.local_port = None           # port to connect to from here (local: = port; ssh: the
        #                                  tunnel's; http: the host's engine proxy)
        self.adopted = False             # http: already running there (the owner's): never stopped by us
        self._stop_force = False
        self._stop_keep_warm = 0
        self.pid = None
        self.state = "stopped"           # stopped | starting | running | stopping
        self.started_here = False        # this process started it (not found running): stop it on exit
        self.stop_error = None           # why the last stop didn't happen (None: it did)
        self.lease = None                # the lease this program holds on the engine (its host's id)
        self._lease_t = 0.0              # when the host last gave (or renewed) it
        self.lease_label = ""            # how the host's list of users names this program's use
        self.users = []                  # who uses it, as the host last said: [{role, by, label}]
        self.released = None             # the host's answer to our last let-go: {stopped, still_used_by,
        #                                  warm_until} (None until one happened, or after a start)
        self.sharing_note = None         # the host's remark about sharing when we started using it
        self.share_wait = None           # a LAN host's line (docs/gpu-sharing.md 7.4): its last engine-start
        #                                  answered 409 with "sharing" - this computer's place in line
        #                                  {ticket, card, state, position, eta, text}, not a failure
        self.share_brief = None          # ... or answered ok with "sharing" {ticket, card, state, position, eta}:
        #                                  the engine runs and this computer has a place in its line
        self.on_warm_end = None          # callable(engine): the kept-ready time ran out (the Suite)
        self.let_go_unreached = False    # a LAN host: the last let-go of this computer's use didn't reach it (asleep,
        #                                  switched off) - Remove asks again (let_go_again) a few times
        self.start_unreached = False     # a LAN host: the last start failed only because the host gave no answer at
        #                                  all (its Suite restarting, asleep) - a waiting room then waits for the host's
        #                                  next view instead of saying the app didn't start
        self._warm_timer = None
        self._cond = threading.Condition(threading.Lock())
        self._last = (False, "")
        self._stop_requested = False
        self._alias = None               # the Engine that holds this card (see _start)

    def __repr__(self) -> str:
        return f"<Engine {self.node.id}/{self.device} {self.state} port={self.port}>"

    def current(self) -> "Engine":
        """The Engine object that holds this card: self, or the one handed over to."""
        e = self
        while e._alias is not None:
            e = e._alias
        return e

    @property
    def url(self) -> str | None:
        """The engine's origin as seen from here (None while it isn't running)."""
        if not self.local_port:
            return None
        if self.node.kind == "http":
            return self.node.transport.origin(self.local_port)
        return f"http://127.0.0.1:{self.local_port}"

    @property
    def open_url(self) -> str | None:
        """What a window should load first: url, or on a LAN host the proxy's key hand-over
        address (it redirects to the engine's page with the key set as a cookie)."""
        if self.node.kind == "http" and self.local_port:
            return self.node.transport.auth_url(self.local_port, "/")
        return self.url

    def _headers(self) -> dict:
        return self.node.transport.auth_headers() if self.node.kind == "http" else {}

    def answering(self, timeout: float = 2.0) -> bool:
        u = self.url
        return bool(u) and _http_ok(u + "/system_stats", timeout, self._headers())

    def ensure(self, timeout: float = 180, label: str | None = None):
        """Start (or adopt) the engine and make it reachable here. (ok, message).
        label: how the host's list of users names this use (the first window's title); kept
        while this program holds its lease."""
        if self._alias is not None:
            return self.current().ensure(timeout, label)
        deadline = time.time() + timeout + 30
        with self._cond:
            while self.state == "stopping":
                if not self._cond.wait(timeout=max(0.1, deadline - time.time())):
                    self.start_unreached = False
                    return False, "ComfyUI is still shutting down. Give it a minute, then try again."
            if self.state == "starting":
                # Someone else is starting it: wait for that and share its result.
                while self.state == "starting":
                    if not self._cond.wait(timeout=max(0.1, deadline - time.time())):
                        return False, "ComfyUI is taking a long time to start. Give it a minute, then try again."
                return self._last
            was_running = self.state == "running"
            self.state = "starting"
            self.share_brief = None
            self.start_unreached = False
            self._stop_requested = False
            self._stop_force = False
            if label and not self.lease:
                self.lease_label = str(label)
            warm, self._warm_timer = self._warm_timer, None
        if warm is not None:
            warm.cancel()                # used again before its kept-ready time ran out
        ok, msg = False, ""
        try:
            # An ssh host's lease runs out on its own unless renewed: an open renews it (at most
            # once every LEASE_RENEW_S, so a second window doesn't wait on the host each time).
            renew = (self.node.kind == "ssh" and self.lease
                     and time.time() - self._lease_t >= LEASE_RENEW_S)
            if was_running and self.answering():
                ok, msg = True, "running"
                if renew:
                    rok, rmsg = self._start(timeout)
                    if not rok:
                        # It still answers here: the renewal is tried again on the next open.
                        _log(f"lease renewal on {self.node.id} ({self.device}): {rmsg}")
            else:
                ok, msg = self._start(timeout)
        except Exception as e:  # noqa: BLE001
            _log(f"engine start {self.node.id}/{self.device}: {type(e).__name__}: {e}")
            ok, msg = False, "Something went wrong starting ComfyUI."
        alias = self._alias
        if alias is not None:
            # Handed over to the card's own Engine (it was ensured in _start); this
            # one holds nothing. A stop asked of this one meanwhile goes to that one.
            # (Stops asked after the hand-over go there directly: see stop().)
            with self._cond:
                fwd_stop = self._stop_requested
            if fwd_stop:
                alias.stop(wait=True)
                ok, msg = False, "ComfyUI was stopped before it finished starting."
            with self._cond:
                self._last = (ok, msg)
                self.state = "stopped"
                self._stop_requested = False
                self._cond.notify_all()
            return ok, msg
        with self._cond:
            self._last = (ok, msg)
            # A stop asked for meanwhile also covers a host engine that came up but
            # couldn't be reached from here (tunnel failure): started_here (or our lease) is
            # set then.
            stop_now = self._stop_requested and bool(ok or self.started_here or self.lease)
            self.state = "stopping" if stop_now else ("running" if ok else "stopped")
            self._cond.notify_all()
        if stop_now:                     # stop() was asked for while we were starting
            self._finish_stop()
            return False, "ComfyUI was stopped before it finished starting."
        return ok, msg

    # --- leases --------------------------------------------------------------------
    def _lease_args(self) -> list:
        """engine-start options naming this program's lease (docs/gpu-sharing.md §5.2): this
        computer's programs by their process id, the Suite on an ssh host by name with an expiry
        (renewed on every open). None for LAN hosts (host.py keeps track of its guests)."""
        label = re.sub(r"[\x00-\x1f\x7f]", "", self.lease_label or self.default_label)[:80] or self.default_label
        if self.node.kind == "local":
            return ["--lease-pid", str(os.getpid()), "--lease-role", "owner", "--lease-by", self.lease_by,
                    "--lease-label", label]
        if self.node.kind == "ssh":
            return ["--lease-name", pc_lease_names()[0], "--lease-ttl", str(SSH_LEASE_TTL),
                    "--lease-role", "owner", "--lease-by", "ssh-suite", "--lease-label", label]
        return []

    def _run_start(self, args: list, timeout: float, old_way: list | None = None) -> dict:
        """engine-start with this program's lease. A host helper from before leases says it
        doesn't know the options: then asked again the old way (old_way: its extra options), and
        every later start on that host goes the old way at once (still with old_way: Chat-Bot's
        --owner-pid is what lets the clean-up recognise its engine as an orphan)."""
        node = self.node
        if node._no_leases:
            r = node.run(*(args + list(old_way or [])), timeout=timeout)
            return r if isinstance(r, dict) else {}
        lease = self._lease_args()
        r = node.run(*(args + lease), timeout=timeout)
        if lease and _unknown_option(r, "--lease"):
            node._no_leases = True
            _log(f"{node.id}: its host helper doesn't keep leases yet; starting engines the old way")
            r = node.run(*(args + list(old_way or [])), timeout=timeout)
        return r if isinstance(r, dict) else {}

    def _take_lease(self, r: dict) -> None:
        """Note the lease and the users an engine-start answer names (a later lease replaces an
        earlier one only when the host gave a new id; the earlier is then let go of)."""
        new = r.get("lease") if isinstance(r.get("lease"), str) and r.get("lease") else None
        old = self.lease
        if new:
            self.lease = new
            self._lease_t = time.time()
        if isinstance(r.get("users"), list):
            self.users = [u for u in r["users"] if isinstance(u, dict)]
        note = r.get("sharing")
        self.sharing_note = str(note.get("note")) if isinstance(note, dict) and note.get("note") else None
        self.share_brief = dict(note) if isinstance(note, dict) and note.get("ticket") else None
        self.released = None
        if new and old and old != new:
            self._release_quietly(old)

    def _release_quietly(self, lease: str) -> None:
        """Let go of a lease this program no longer needs (the engine stays for the newer one)."""
        try:
            r = self.node.run("engine-release", "--lease", lease, timeout=60)
            if r.get("error"):
                _log(f"engine-release {lease} on {self.node.id}: {r['error']}")
        except Exception as e:  # noqa: BLE001
            _log(f"engine-release {lease} on {self.node.id}: {type(e).__name__}: {e}")

    def others(self) -> list:
        """The host's last word on who else uses this engine (users[] without this program)."""
        return other_users(self.users, self.lease_by if self.node.kind == "local" else "ssh-suite",
                           1 if self.lease else 0)

    def lingering(self) -> bool:
        """Let go of here, but still running on its host for someone else (or kept ready, found
        running and never ours to stop, running there although our hold had gone, or the host
        couldn't say) — anything but a stop the host confirmed."""
        r = self.released
        return bool(self.state == "stopped" and r and not r.get("stopped")
                    and (r.get("still_used_by") or r.get("warm_until") or r.get("not_ours")
                         or r.get("still_running") or r.get("unknown") or r.get("lapses")))

    def _arm_warm_sweep(self, warm_until) -> None:
        """The host keeps the engine ready until warm_until (a keep-warm lease set by our
        release). When that runs out, ask the host to stop it if nobody needs it by then
        (engine-sweep): one timer, no polling. Using the engine again cancels it."""
        try:
            delay = max(1.0, float(warm_until) - time.time() + 2.0)
        except (TypeError, ValueError):
            return
        port, kind = self.port, self.kind

        def sweep():
            with self._cond:
                if self._warm_timer is not timer:
                    return
                self._warm_timer = None
                busy = self.state != "stopped" or bool(self.lease)
            if busy or not port:
                return
            try:
                r = self.node.run("engine-sweep", "--port", str(port), "--kind", kind, timeout=90)
            except Exception as e:  # noqa: BLE001
                r = {"error": f"{type(e).__name__}: {e}"}
            if r.get("error"):
                _log(f"engine-sweep {self.node.id}:{port}: {r['error']}")
                return
            stopped = int(port) in _ports(r.get("stopped"))
            still, warm, running, unknown = [], None, False, False
            if not stopped:
                # Someone took it meanwhile (a lease the sweep had to respect): who, for the hub.
                rows = self.node.engines().get("engines")
                row = next((x for x in rows or [] if isinstance(x, dict) and x.get("port") == port
                            and x.get("kind", "comfy") == kind), None) if isinstance(rows, list) else None
                if isinstance(rows, list) and (row is None or row.get("alive") is False):
                    stopped = True               # not running there any more
                elif row is not None:
                    still = [u for u in row.get("users") or [] if isinstance(u, dict)
                             and u.get("live") is not False and u.get("by") != self.lease_by]
                    warm, running = row.get("warm_until"), True
                else:
                    unknown = True               # the host couldn't say: never claimed stopped
            with self._cond:
                if self.state == "stopped" and not self.lease and self.released is not None:
                    self.released = dict(self.released, warm_until=warm, still_used_by=still,
                                         stopped=stopped or bool(self.released.get("stopped")),
                                         still_running=running, unknown=unknown)
            cb = self.on_warm_end
            if cb is not None:
                try:
                    cb(self)
                except Exception as e:  # noqa: BLE001
                    _log(f"on_warm_end: {type(e).__name__}: {e}")
        timer = threading.Timer(delay, sweep)
        timer.daemon = True
        with self._cond:
            old, self._warm_timer = self._warm_timer, timer
        if old is not None:
            old.cancel()
        timer.start()

    def _start(self, timeout: float):
        args = ["engine-start", "--kind", "comfy"]
        if self.device:
            args += ["--device", self.device]
        self.share_wait = None
        _NO_ANSWER.last = False
        r = self._run_start(args, timeout)
        unanswered = last_request_unanswered()
        if isinstance(r, dict) and r.get("status") == 409 and isinstance(r.get("sharing"), dict):
            # A LAN host that keeps a line for its cards: it isn't this computer's turn on that card
            # and its engine isn't running. The Suite opens its waiting room on this.
            self.share_wait = dict(r["sharing"], text=str(r.get("error") or ""))
        if not isinstance(r, dict) or r.get("error") or not r.get("ok") or not r.get("port"):
            err = str((r or {}).get("error") or "") if isinstance(r, dict) else ""
            if err:
                _log(f"engine-start on {self.node.id} ({self.device}): {err}")
            # (no answer at all from a LAN host - not a refusal or an error it answered, not a slow start that may still
            # come up: its Suite restarting, asleep a moment)
            self.start_unreached = (self.node.kind == "http" and isinstance(r, dict) and r.get("status") is None
                                    and bool(err) and unanswered)
            # The host appends ComfyUI's log tail (can hold a traceback): that stays in the log.
            err = err.split("\n\nLast lines of its log:")[0].strip()
            if "took too long" in err:
                # The host may still be bringing it up: make sure stop()/shutdown
                # ask the host to stop it rather than leaving it running.
                self.started_here = True
            return False, err or f"ComfyUI didn't start on {self.node.label}."
        dev = r.get("device")
        if dev and not self.device:
            # Now the card is known. One Engine object per card (#11): if that card
            # already has one here (made while this one couldn't learn its card),
            # hand over to it, so both windows count against one engine and closing
            # one never stops the engine the other still shows.
            with self.node._lock:
                engines = self.node._engines
                other = engines.get(dev) or next(
                    (x for x in engines.values() if x is not self and x.device == dev), None)
                other = other.current() if other is not None else None
                if other is not None and other is not self:
                    self._alias = other
                    for k, v in list(engines.items()):
                        if v is self:
                            engines[k] = other      # "" (the host's default) now means that one
                else:
                    self.device = dev
                    engines[dev] = self
            if self._alias is not None:
                _log(f"engine-start on {self.node.id}: {dev} already has an Engine here; handing over")
                alias = self._alias
                if not alias.lease_label and self.lease_label:
                    alias.lease_label = self.lease_label
                ok, msg = alias.ensure(timeout)
                if not ok and not r.get("already"):
                    with alias._cond:
                        alias.started_here = True   # this call started it: let stop/exit reach it
                # The lease this call took belongs with the card's Engine: it keeps it when it
                # holds none, else it is let go of (that Engine's own lease keeps the engine).
                mine = r.get("lease") if isinstance(r.get("lease"), str) and r.get("lease") else None
                if mine:
                    with alias._cond:
                        give = alias.lease is None
                        if give:
                            alias.lease, alias._lease_t = mine, time.time()
                    if not give and alias.lease != mine:
                        self._release_quietly(mine)
                return ok, msg
        prev_port = self.port
        self.port = int(r["port"])
        self.pid = r.get("pid")
        already = bool(r.get("already"))
        leased = isinstance(r.get("lease"), str) and bool(r.get("lease"))
        # Found running (another program on this computer, or another computer through the host
        # server, started it): ours to let go of, not to stop (G2). ssh hosts whose helper keeps
        # leases follow the same rule; one from before leases keeps the old one (closing the last
        # window there shut it down, whoever started it). An engine this process started earlier
        # (a lease renewal, a start whose first answer timed out) stays its own.
        if self.node.kind == "local" or (self.node.kind == "ssh" and leased):
            mine_before = self.started_here and prev_port in (None, self.port)
            self.started_here = mine_before or not already
        else:
            self.started_here = True
        self.adopted = False
        self._take_lease(r)
        rec = self.node.device_record(self.device) if self.device else None
        self.device_name = short_gpu_name((rec or {}).get("name") or r.get("name")
                                          or r.get("device_name") or "")
        if self.node.kind == "ssh":
            ok, msg = self.node.transport.tunnel(self.port)
            if not ok:
                return False, msg
            self.local_port = self.node.transport.local_port_for(self.port)
        elif self.node.kind == "http":
            # A ComfyUI the host's owner (or another computer) already runs on that card is
            # shared, never stopped from here: only one this computer started is.
            self.adopted = bool(r.get("already"))
            self.started_here = not self.adopted
            try:
                self.local_port = int(r.get("proxy_port") or 0) or None
            except (TypeError, ValueError):
                self.local_port = None
            if not self.local_port:
                return False, f"ComfyUI started on {self.node.label}, but the host didn't open a way in for this computer."
        else:
            self.local_port = self.port
        return True, "running"

    def stop(self, wait: bool = False, timeout: float = 200, guard=None, force: bool = False,
             keep_warm: float = 0) -> bool:
        """Let go of this engine on its host and close its tunnel. Without force this gives back
        this program's lease: the host stops the engine only when nobody else needs it (or keeps
        it ready keep_warm seconds). Without a lease it is stopped only if this program started it.

        guard: optional callable checked under the engine lock; when it returns
        False nothing is stopped (the Suite uses it to skip an engine a new
        window has just claimed). A stop asked for during a start happens as soon
        as the start finishes; wait=True waits for that. force: stop it for everyone
        (engine-stop), even when this process never started it. Returns True if a stop ran
        or is queued; afterwards (with wait=True) stop_error says why it didn't happen, if it
        didn't, and `released` what the host said about who still uses it.
        """
        if self._alias is not None:
            return self.current().stop(wait=wait, timeout=timeout, guard=guard, force=force,
                                       keep_warm=keep_warm)

        def settled():
            return self.state not in ("starting", "stopping")
        with self._cond:
            if guard is not None and not guard():
                return False
            if self.state == "starting":
                self._stop_requested = True
                self._stop_force = self._stop_force or bool(force)
                self.stop_error = None
                if wait:
                    self._cond.wait_for(settled, timeout)
                return True
            if self.state == "stopping":
                if not force:
                    if wait:
                        self._cond.wait_for(settled, timeout)
                    return True
                # Stop for everyone while a let-go is finishing (its window just closed): wait for
                # that, then stop the engine if it is still running for someone.
                if not self._cond.wait_for(settled, timeout) or self.state == "starting":
                    return True
            if self.state == "stopped" and not (force or self.started_here or self.lease):
                return False
            self.state = "stopping"
            self.stop_error = None
            self._stop_force = bool(force)
            self._stop_keep_warm = 0 if force else max(0.0, float(keep_warm or 0))
            warm, self._warm_timer = self._warm_timer, None
        if warm is not None:
            warm.cancel()
        self._finish_stop()
        return True

    def let_go_again(self, timeout: float = 60) -> bool:
        """Ask its LAN host once more to let go of this computer's use of the engine, after a let-go that didn't
        reach it (Remove's tries again; `timeout`: that one call's). True when nothing is left to ask: the host
        answered (a refusal is an answer - that use then lapses there on its own), or the engine is in use here
        again."""
        with self._cond:
            if not self.let_go_unreached or self.state != "stopped":
                self.let_go_unreached = False
                return True
            again = bool(self.lease or self.started_here)
        if again:                            # (still our lease there: the usual let-go once more)
            self.stop(wait=True, timeout=90)
            return not self.let_go_unreached
        owner = self.node.kind == "http" and self.node.role != "user"
        try:
            r = self._release_port_call(timeout) if owner else self._stop_call(timeout)
        except Exception as e:  # noqa: BLE001
            _log(f"letting go of {self.node.id}:{self.port} again: {type(e).__name__}: {e}")
            return False
        if _unreached(r):
            return False
        with self._cond:
            self.let_go_unreached = False
        return True

    def _stop_call(self, timeout: float = 60) -> dict:
        """engine-stop for this engine (forced: whoever else uses it)."""
        if self.device:
            return self.node.run("engine-stop", "--device", self.device, timeout=timeout)
        if self.port:
            return self.node.run("engine-stop", "--port", str(self.port), timeout=timeout)
        return {}

    def _release_port_call(self, timeout: float = 60) -> dict:
        """A LAN host's owner key letting go of its own use of this engine (engine-release --port:
        the host drops this computer's hold and stops the engine only once nobody uses it)."""
        if self.port:
            return self.node.run("engine-release", "--port", str(self.port), timeout=timeout)
        if self.device:
            return self.node.run("engine-release", "--device", self.device, timeout=timeout)
        return {}

    def _let_go(self, force: bool, keep_warm: float):
        """Ask the host to let go of (or stop) the engine: (answer, the let-go's details or None).

        Our lease, without force: engine-release (the host stops the engine only if nobody else
        needs it, or keeps it ready keep_warm seconds). Force, or no lease but this program started
        it (a helper from before leases, a start whose answer never came): engine-stop. Neither:
        found running and not ours to stop — just let go."""
        lease = self.lease
        if lease and not force:
            args = ["engine-release", "--lease", lease]
            if keep_warm >= 1:
                args += ["--keep-warm", str(int(keep_warm))]
            r = self.node.run(*args, timeout=90)
            if _unknown_command(r, "engine-release"):
                if self.started_here:
                    return self._stop_call(), None
                return {}, {"stopped": False, "still_used_by": [], "warm_until": None, "not_ours": True}
            if r.get("error") or stop_refusal(r, self.port):
                return r, None
            return r, self._released_from(r)
        if force or self.started_here:
            return self._stop_call(), None
        # Found running (a helper from before leases), never ours to stop: just let go.
        return {}, {"stopped": False, "still_used_by": [], "warm_until": None, "not_ours": True}

    def _released_from(self, r: dict) -> dict:
        """What an engine-release answer says about this engine — never "stopped" unless the host
        says it stopped it: {stopped, still_used_by, warm_until} plus
          not_ours       the host keeps it running and never stops it (`kept`: adopted there, like
                         the Mac's Ollama app)
          still_running  the host no longer had our lease (released: false — let go of already, run
                         out, or its engine went away) and its list still shows the engine running
          unknown        ... and the host couldn't say whether it still runs
        (engine-release answers released: false without saying about the engine: then one engines
        call settles it.)"""
        port = int(self.port) if self.port else None
        if port is not None and port in _ports(r.get("stopped")):
            return {"stopped": True, "still_used_by": [], "warm_until": None}
        out = {"stopped": False, "still_used_by": [u for u in r.get("still_used_by") or [] if isinstance(u, dict)],
               "warm_until": r.get("warm_until")}
        mine = next((i for i in r.get("engines") or [] if isinstance(i, dict) and port is not None
                     and i.get("port") == port), None)
        if (port is not None and port in _ports(r.get("kept"))) or (mine is not None and mine.get("kept")):
            out["not_ours"] = True
        if r.get("released") is False and mine is None:
            row, known = self._host_row()
            if not known:
                out["unknown"] = True
            elif row is None or row.get("alive") is False:
                return {"stopped": True, "still_used_by": [], "warm_until": None}
            else:
                users = [{k: v for k, v in u.items() if k != "live"} for u in row.get("users") or []
                         if isinstance(u, dict) and u.get("live") is not False]
                out.update(still_used_by=users, warm_until=row.get("warm_until"), still_running=True)
                if row.get("adopted") and row.get("kind") == "ollama":
                    out["not_ours"] = True   # (only the Mac's Ollama app; an adopted ComfyUI is stopped like ours)
        return out

    def _host_row(self):
        """(the host's engines row for this engine now, or None when it isn't listed; known) —
        known is False when the host couldn't say."""
        try:
            r = self.node.engines()
        except Exception as e:  # noqa: BLE001
            _log(f"engines on {self.node.id}: {type(e).__name__}: {e}")
            return None, False
        rows = r.get("engines") if isinstance(r, dict) else None
        if not isinstance(rows, list) or not self.port:
            return None, False
        row = next((x for x in rows if isinstance(x, dict) and x.get("kind", "comfy") == self.kind
                    and x.get("port") == int(self.port)), None)
        return row, True

    def _finish_stop(self) -> None:
        """Let go of (or stop) the engine on its host, then settle the state. Only a let-go or stop
        the host carried out (or one with nothing left to do) forgets the engine. When the host
        declined (it couldn't check or kill the process) or couldn't be asked, the lease and
        started_here stay set so a later stop or the exit clean-up tries again, stop_error says
        why, and the engine stays "running" while it still answers (its tunnel is kept for that).
        After a let-go the engine may keep running there for others: this program no longer uses
        it ("stopped" here), and `released` says who still does."""
        err, released, unreached = None, None, False
        force, self._stop_force = self._stop_force, False
        keep_warm, self._stop_keep_warm = self._stop_keep_warm, 0
        try:
            owner = self.node.kind == "http" and self.node.role != "user"
            if self.node.kind == "http" and (not owner or not force or self.adopted or not self.started_here) \
                    and "leases" in self.node.host_features():
                # A host that keeps track of each computer's use (docs/gpu-sharing.md §5.2): this
                # computer only lets go of its own use there, whoever started the engine; it keeps
                # running for others. A paired computer's engine-stop does that (G1); with the owner's
                # key it is engine-release --port (engine-stop would be the owner's stop for
                # everyone, which only Stop on an engine started from here asks for). A use the host
                # has stopped counting lapses there on its own, so a refusal is only noted — unless
                # it was Stop on an engine started from here (then it is tried again later).
                r = self._stop_call() if not owner else self._release_port_call()
                if r.get("error") and (not force or self.adopted or not self.started_here):
                    _log(f"let go of {self.node.id}:{self.port}: {r['error']}")
                    unreached = _unreached(r)
                    r = {}
                    released = {"stopped": False, "still_used_by": [], "warm_until": None, "lapses": True}
                elif not r.get("error") and r.get("released"):
                    # still_running: the host keeps it — for the others using it, or (others_using
                    # false) only ready a few minutes in case someone needs it, then it stops there.
                    still = bool(r.get("still_running"))
                    others = r.get("others_using") is not False      # (host.py from before it: assume others)
                    released = {"stopped": not still, "still_used_by": [], "warm_until": None,
                                "not_ours": still and others, "lapses": still and not others}
                elif not r.get("error") and r.get("released") is False:
                    # (The owner key's engine-release --port: this computer wasn't using it there any
                    # more - its use had lapsed. The host stops it on its own unless someone uses it.)
                    released = {"stopped": False, "still_used_by": [], "warm_until": None, "lapses": True}
            elif self.node.kind == "http" and (self.adopted or not self.started_here):
                # Already running there (the host owner's, or another computer's): this computer
                # only lets go of it, even for Stop (force) — the host would refuse anyway.
                r = {}
            else:
                r, released = self._let_go(force, keep_warm)
                unreached = self.node.kind == "http" and _unreached(r)
            err = stop_refusal(r, self.port)
            if err:
                _log(f"engine stop {self.node.id}/{self.device} port {self.port}: {err}")
        except Exception as e:  # noqa: BLE001
            _log(f"engine stop {self.node.id}/{self.device}: {type(e).__name__}: {e}")
            err = "Something went wrong stopping ComfyUI."
        up = False
        if err is not None:
            try:
                up = self.answering()
            except Exception:  # noqa: BLE001
                up = False
        if not up and self.node.kind == "ssh" and self.port:
            try:
                self.node.transport.close_tunnel(self.port)
            except Exception as e:  # noqa: BLE001
                _log(f"close tunnel {self.node.id}:{self.port}: {type(e).__name__}: {e}")
        with self._cond:
            self.stop_error = err
            self.let_go_unreached = bool(unreached)
            if up:
                self.state = "running"
            else:
                self.state = "stopped"
                self.local_port = None
            if err is None:
                self.started_here = False
                self.lease = None
                self.released = released
                if released is not None:
                    self.users = list(released["still_used_by"])
            self._stop_requested = False
            self._cond.notify_all()
        if err is None and released and released.get("warm_until") and not released.get("stopped"):
            self._arm_warm_sweep(released["warm_until"])


class LlmEngine(Engine):
    """A host's chat engine (Ollama), as Chat-Bot uses it:

      local  a private `ollama serve` the agent starts on one graphics card
             (engine-start --kind ollama, with a lease for this process); stop() gives the
             lease back, so it stops only when nobody else (the host server's guests) uses it
      ssh    the host's own Ollama app through the tunnel PC:<ollama_port> -> host:11434
             (Chat-Bot's usual tunnel; opened here when nothing answers there yet,
             and only that tunnel is closed by stop() — the Ollama app keeps running)
      http   the LAN host's /ollama proxy with this computer's key; stop() lets go only

    ensure() -> (ok, message); then base_url + headers are what every Ollama request
    uses (base_url has no /v1 and no trailing slash)."""

    kind = "ollama"
    lease_by = CHAT_BY[0]
    default_label = "Chat-Bot"

    def __init__(self, node: "Node", device: str | None):
        super().__init__(node, device)
        self.version = None
        self.note = None                 # the host's plain remark about its chat engine (e.g. where its models are)
        self._tunnel = None

    def __repr__(self) -> str:
        return f"<LlmEngine {self.node.id}/{self.device} {self.state} base={self.base_url}>"

    @property
    def base_url(self) -> str | None:
        k = self.node.kind
        if k == "http":
            return (self.node.transport.wire_url + "/ollama") if self.node.transport.url else None
        if k == "ssh":
            return f"http://127.0.0.1:{self.node.ollama_tunnel_port()}"
        return f"http://127.0.0.1:{self.local_port}" if self.local_port else None

    @property
    def url(self) -> str | None:
        return self.base_url

    @property
    def open_url(self) -> str | None:
        return self.base_url

    @property
    def headers(self) -> dict:
        return self._headers()

    def answering(self, timeout: float = 2.0) -> bool:
        u = self.base_url
        return bool(u) and _http_ok(u + "/api/version", timeout, self._headers())

    def _start(self, timeout: float):
        node = self.node
        if node.kind == "http":
            st, raw, problem = node.transport.request("GET", "/ollama/api/version", timeout=min(timeout, 20))
            if st is None:
                return False, problem
            if st == 502:
                return False, (f"{node.label} answered, but its chat models aren't running there "
                               "(Ollama isn't started on that computer).")
            if st != 200:
                return False, node.transport.call_error(st, raw)
            try:
                self.version = (json.loads(raw.decode("utf-8")) or {}).get("version")
            except (ValueError, UnicodeDecodeError, AttributeError):
                self.version = None
            self.adopted, self.started_here = True, False
            return True, "running"
        if node.kind == "ssh":
            if self.answering():               # Chat-Bot's own tunnel (or an earlier one) is up
                self.adopted, self.started_here = True, False
                return True, "running"
            t = node.transport
            if not t.host:
                return False, f"No address is set for {node.label}."
            tun = _Tunnel(host=t.host, user=t.user, key_path=t.key_path or None,
                          local_port=node.ollama_tunnel_port(), remote_host="127.0.0.1",
                          remote_port=int(node.cfg.get("ollama_remote_port") or OLLAMA_REMOTE_PORT),
                          health_path="/api/version", ssh_port=t.port)
            ok, msg = tun.start(wait=15.0)
            if not ok:
                tun.stop()
                _log(f"ollama tunnel {t._target()}: {msg}")
                return False, (f"Couldn't reach the chat models on {node.label}. Check that it is switched on "
                               "and Ollama is running there.")
            self._tunnel = tun
            self.adopted, self.started_here = False, True
            return True, "running"
        # A lease for this process (Chat-Bot): the engine is stopped only once nobody's lease
        # is left (the host server's guests, the Suite...), and if this process dies without letting
        # go, its lease counts as gone. A helper from before leases gets --owner-pid instead (the
        # next clean-up, engine-stop --all, then recognises the engine as an orphan).
        args = ["engine-start", "--kind", "ollama"] + (["--device", self.device] if self.device else [])
        r = self._run_start(args, timeout, old_way=["--owner-pid", str(os.getpid())])
        if r.get("error") or not r.get("ok") or not r.get("port"):
            err = str(r.get("error") or "")
            if err:
                _log(f"ollama engine-start on {node.id} ({self.device}): {err}")
            err = err.split("\n\nLast lines of its log:")[0].strip()
            if "took too long" in err:
                self.started_here = True       # it may still come up: let stop()/exit reach it
            return False, err or f"The chat models didn't start on {node.label}."
        prev_port = self.port
        self.port = self.local_port = int(r["port"])
        self.pid = r.get("pid")
        self.version = r.get("version")
        self.note = str(r["note"]) if r.get("note") else None
        self.adopted = bool(r.get("adopted"))
        # Found running (the host server's own chat engine, or one another program started):
        # ours to let go of, never to stop (G3). One this process started earlier stays its own.
        mine_before = self.started_here and prev_port in (None, self.port)
        self.started_here = not self.adopted and (mine_before or not r.get("already"))
        self._take_lease(r)
        dev = r.get("device")
        if dev and not self.device:
            with node._lock:
                self.device = dev
                node._llms.setdefault(dev, self)
        rec = node.device_record(self.device) if self.device and node._view else None
        self.device_name = short_gpu_name((rec or {}).get("name") or r.get("name") or "")
        return True, "running"

    def _stop_call(self, timeout: float = 60) -> dict:
        if not (self.device or self.port):
            return {}
        args = ["engine-stop", "--kind", "ollama"] + (
            ["--device", self.device] if self.device else ["--port", str(self.port)])
        return self.node.run(*args, timeout=timeout)

    def _finish_stop(self) -> None:
        err, released = None, None
        force, self._stop_force = self._stop_force, False
        self._stop_keep_warm = 0                 # a chat engine is let go of at once
        try:
            if self.node.kind == "ssh":
                tun, self._tunnel = self._tunnel, None
                if tun is not None:
                    tun.stop()
            elif self.node.kind == "local" and (not self.adopted or self.lease):
                # Our lease is given back (the engine stops when nobody else needs it); without one,
                # stopped only if this process started it (G3). An adopted engine (an Ollama app)
                # only has our lease let go of: it is never stopped from here.
                r, released = self._let_go(force and not self.adopted, 0)
                err = stop_refusal(r, self.port)
                if err:
                    _log(f"ollama stop {self.node.id}/{self.device} port {self.port}: {err}")
        except Exception as e:  # noqa: BLE001
            _log(f"ollama stop {self.node.id}/{self.device}: {type(e).__name__}: {e}")
            err = "Something went wrong stopping the chat models."
        up = False
        if err is not None:
            try:
                up = self.answering()
            except Exception:  # noqa: BLE001
                up = False
        with self._cond:
            self.stop_error = err
            self.state = "running" if up else "stopped"
            if not up and self.node.kind == "local":
                self.local_port = None
            if err is None:
                self.started_here = False
                self.lease = None
                self.released = released
                if released is not None:
                    self.users = list(released["still_used_by"])
            self._stop_requested = False
            self._cond.notify_all()


# --------------------------------------------------------------------------- GPU sharing (the client side)
# docs/gpu-sharing.md 7.2-7.4. A host whose hello lists "sharing" keeps a line for each picture card.
# This computer, paired with such a host, joins a line, waits, and is told when it's its turn; the
# owner's own Suite watches its host server the same way (owner key, loopback). Nothing polls: one
# long-poll per host (GET /v1/share/state?since=REV&wait=N), and only while something is at stake.
SHARE_WAIT_S = 25                    # a paired computer's long-poll (the host answers within 30 s)
SHARE_OWNER_WAIT_S = 50              # the owner's long-poll of this computer's own host server (7.2)
SHARE_BACKOFF = (2, 5, 10, 30)       # seconds before the next try after a failed one (then 30 s each)
SHARE_LOST_S = 300                   # failing for this long: "Lost touch with <host>"
SHARE_LOST_RETRY_S = 15              # while "Lost touch" shows, tries are at most this far apart (it clears within
#                                      about this long of the host answering again; still gives up at SHARE_GONE_S)
SHARE_GONE_S = 600                   # failing for this long: "<host> stopped sharing." and the long-poll ends (a
#                                      host keeps its line across a restart for 10 min only, docs 8.9)
SHARE_SLEPT_S = 60                   # a try or a wait that took this much longer than it can: this computer slept
#                                      meanwhile (that time isn't time the host failed to answer)
SHARE_SETTINGS_TTL = 60.0            # a host's public sharing settings (get_ready) are asked again after this
SHARE_NOTE_S = 600                   # a notice older than this isn't shown under a card any more
# Notices shown under a card in the hub / the waiting room (docs 7.7), newest first.
# The host's word that it stopped sharing (docs 8.10: sharing turned off, AI Suite closing there): its card_paused
# notice marked "closing": true (or a kind of its own). Card-less ones apply to every card.
_CLOSING_NOTES = ("closing", "sharing_closed", "sharing_off", "sharing_stopped", "stopped_sharing", "host_closing")
_GUEST_NOTES = ("joined", "next_up", "your_turn", "resumed", "turn_ending", "turn_ended", "bumped", "missed",
                "removed", "moved", "time_added", "card_paused", "card_resumed", "saved_failed",
                "card_problem") + _CLOSING_NOTES
# (gaming_extended: a timed Gaming ran out while a game still seemed to be running - shown even while gaming)
# (stop_hold: the owner's Stop of a card's picture engine ended someone's turn there, so the card is his until Give it
# back - shown with Give it back while it still is)
_STOP_HOLD_NOTES = ("stop_hold",)
# (offline_window: a card went offline - or kept failing with a card error - while the owner's own ComfyUI window had its
# picture engine open, so that broken process is still running for it; closing the window lets the next turn start a
# fresh one - shown with "Close it" while AI Suite's own window holds it)
_ENGINE_KEPT_NOTES = ("offline_window",)
_OWNER_NOTES = ("waiting_on_your_hold", "hold_ended", "approval_request", "card_problem",
                "gaming_extended") + _STOP_HOLD_NOTES + _ENGINE_KEPT_NOTES


def ordinal(n) -> str:
    """1 -> "1st", 2 -> "2nd", 11 -> "11th"."""
    try:
        n = int(n)
    except (TypeError, ValueError):
        return ""
    s = "th" if 10 <= n % 100 <= 20 else {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    return f"{n}{s}"


def share_eta_text(eta) -> str:
    """A host's estimate ([lo, hi] minutes, rounded to 5; None while the owner holds the card) in
    words: "about 10–20 min", "about 15 min", "you're next" or "no estimate" (docs 2.7)."""
    if not isinstance(eta, (list, tuple)) or len(eta) < 2:
        return "no estimate"
    try:
        lo, hi = int(round(float(eta[0]))), int(round(float(eta[1])))
    except (TypeError, ValueError):
        return "no estimate"
    if hi <= 0:
        return "you're next"
    return f"about {hi} min" if lo == hi else f"about {max(0, lo)}–{hi} min"


def _lower_first(s, host="") -> str:
    """"The owner is using it" -> "the owner is using it" (an acronym such as "RTX" stays, and so does a text
    that starts with the host's own name: "Studio PC isn't sharing its cards right now")."""
    s = str(s or "")
    if host and s.startswith(str(host)):
        return s
    return s if not s or (len(s) > 1 and s[1].isupper()) else s[0].lower() + s[1:]


def _nick(name) -> str:
    return str(name) if name else ""


def share_card_text(c: dict, host="") -> str:
    """A shared card as a paired computer sees it, mid-sentence (docs 2.2, 7.3): "free", "Dad's turn",
    "held for Sara", "finishing Sara's last picture", "the owner is using it", "paused by the owner", or the
    host's why for a card it doesn't share with this computer right now ("STUDIO-PC isn't sharing its cards
    right now", "right now STUDIO-PC shares its cards only with its VIPs")."""
    state = c.get("state")
    h = c.get("holder") if isinstance(c.get("holder"), dict) else {}
    you, name = bool(h.get("you")), _nick(h.get("name"))
    why = str(c.get("why") or "").replace(" — no estimate", "").strip()
    if why.endswith(".") and not why.endswith("”."):
        why = why[:-1]                       # (mid-sentence: "… · 1 waiting")
    if state == "free":
        return "free"
    if state == "ready":
        return "your turn" if you else f"held for {name or 'the next person'}"
    if state in ("in_use", "ending"):
        return "your turn" if you else (f"{name}'s turn" if name else "someone's turn")
    if state == "draining":
        return ("finishing your last picture" if you else
                f"finishing {name}'s last picture" if name else "finishing the last picture")
    if state in ("owner", "gaming"):
        return _lower_first(why, host) if why else "the owner is using it"
    if state == "paused":
        return _lower_first(why, host) if why else "paused by the owner"
    if state == "error":
        return "not working right now"
    return str(state or "")


def share_at_stake(view) -> bool:
    """Does this computer have a place in line or a turn in this state view (a guest's long-poll runs
    only then)?"""
    if not isinstance(view, dict):
        return False
    for c in view.get("cards") or []:
        if not isinstance(c, dict):
            continue
        h = c.get("holder")
        if isinstance(h, dict) and h.get("you"):
            return True
        if any(isinstance(x, dict) and x.get("you") for x in c.get("line") or []):
            return True
    return False


def _notices(view, kinds) -> list:
    now = view.get("now") if isinstance(view.get("now"), (int, float)) else time.time()
    out = []
    for n in view.get("notices") or []:
        if not isinstance(n, dict) or n.get("kind") not in kinds or not n.get("text"):
            continue
        try:
            age = float(now) - float(n.get("at") or 0)
        except (TypeError, ValueError):
            age = 0.0
        out.append((age, n))
    return out


def _nid(n) -> int:
    try:
        return int(str(n.get("id") or "").rpartition("_")[2])
    except ValueError:
        return 0


def _missed_since_bump(view, cid) -> bool:
    """Did this computer miss its turn on that card since it was last bumped (the host's "missed" notice
    is newer than its "bumped" one)? An older host's hand_back stays true after a missed hand-back."""
    missed = bumped = 0
    for _age, n in _notices(view, ("missed", "bumped")):
        if n.get("card") != cid:
            continue
        if n.get("kind") == "missed":
            missed = max(missed, _nid(n))
        else:
            bumped = max(bumped, _nid(n))
    return missed > bumped


def share_pause_why(c: dict) -> str:
    """The host's why for a paused card that isn't the owner's own pause: "Who can use my cards" is "Nobody
    right now" ("STUDIO-PC isn't sharing its cards right now"), or "Only my VIPs" and this computer isn't
    one ("Right now STUDIO-PC shares its cards only with its VIPs" - also while someone else's turn runs
    there: "paused" with that why). "" otherwise (the owner paused it, or it isn't paused)."""
    st = c.get("state") if isinstance(c, dict) else None
    if st is None or st in ("owner", "gaming", "error") or not (st == "paused" or c.get("paused")):
        return ""
    why = str(c.get("why") or "").replace(" — no estimate", "").strip()
    if not why or why.startswith("Paused by the owner"):
        return ""
    return why[:-1] if why.endswith(".") and not why.endswith("”.") else why


def _access_why(view) -> str:
    """Why "Who can use my cards" keeps this computer out right now, in the host's words ("STUDIO-PC isn't sharing
    its cards right now", "Right now STUDIO-PC shares its cards only with its VIPs"), from the view's own `access` and
    `you` - for a host that sends no why on a card someone else's turn still runs on. "" when it doesn't."""
    if not isinstance(view, dict):
        return ""
    you = view.get("you") if isinstance(view.get("you"), dict) else {}
    if you.get("owner") or you.get("counts_as_me"):
        return ""
    host = str(view.get("host") or "").strip() or "The host"
    access = view.get("access")
    if access == "nobody":
        return f"{host} isn't sharing its cards right now"
    if access == "vip_only" and not you.get("vip"):
        return f"Right now {host} shares its cards only with its VIPs"
    return ""


def _is_closing(n) -> bool:
    """Is this notice the host's word that it stopped sharing (docs 8.10)? Only when the host says so
    ("closing": true on its card_paused notice, or a kind of its own) - never by its words: a pause notice
    quotes the owner's message, which may say anything."""
    return n.get("closing") is True or n.get("kind") in _CLOSING_NOTES


def share_closing_text(view) -> str:
    """The host's newest "STUDIO-PC stopped sharing for now — ..." notice in a state view, or "" (also once
    this computer joined a line there again after it: sharing is back on)."""
    if not isinstance(view, dict):
        return ""
    best, joined = None, 0
    for age, n in _notices(view, _GUEST_NOTES):
        if n.get("kind") == "joined":
            joined = max(joined, _nid(n))
        elif age <= SHARE_NOTE_S and _is_closing(n) and (best is None or _nid(n) > _nid(best)):
            best = n
    return str(best.get("text")) if best is not None and _nid(best) > joined else ""


CARD_PROBLEM_FRESH_S = 60            # (a host that doesn't flag a card's problem: its card_problem notice is shown
#                                      while the card drains right after it for this long)


def _problem_shown(state, problem, age) -> bool:
    """Is a card_problem notice still about the card now? While the card isn't working ("error"), and while the turn it
    ended still saves its pictures ("draining") - which the host flags with the card's `problem` (round 16); for a host
    that doesn't, a fresh notice (CARD_PROBLEM_FRESH_S) during that drain."""
    if state == "error":
        return True
    if isinstance(problem, bool):
        return problem
    return state == "draining" and age <= CARD_PROBLEM_FRESH_S


def _card_problem_now(view, c) -> bool:
    """Has the card stopped working (it reads "not working", or the turn that ended because of it still saves its
    pictures - "draining")? The host's `problem` on the card - every viewer's from round 17, the owner's only in round
    16 -; a host that doesn't send it to this computer: a fresh card_problem notice about the card during that drain."""
    state = c.get("state")
    if state == "error":
        return True
    if isinstance(c.get("problem"), bool):
        return c["problem"]
    return state == "draining" and any(n.get("card") == c.get("id") and age <= CARD_PROBLEM_FRESH_S
                                       for age, n in _notices(view, ("card_problem",)))


def _clock_paused(h) -> bool:
    """Is the clock of the turn on the card paused - its picture engine starting fresh mid-turn (a crash, an eGPU blip),
    an owner picture running on it -? Then its end moves later all the time: no countdown. The host's
    holder.clock_paused (every viewer's from round 17); an older host: a started turn whose engine is starting again
    (holder.starting) - its clock is paused meanwhile. A host that says clock_paused is taken at its word: a started turn
    whose engine starts while its clock runs isn't paused."""
    if not isinstance(h, dict) or not h.get("started"):
        return False
    if "clock_paused" in h:
        return h.get("clock_paused") is True
    return bool(h.get("starting"))


def _back_position(h, line, given=False) -> int:
    """Where a turn the owner takes back (Gaming, Use it now) or gives to someone else comes back in the line: 1 (first),
    or behind the older hand-backs already waiting. The host's holder.back_position when it sends one; else 1 + the
    hand-backs in the card's line (another computer's place that is first when the card is back). given (his Give
    turn): whom he gave it to isn't counted - a host shows them 1st in the line, so its 1st place never counts."""
    bp = h.get("back_position") if isinstance(h, dict) else None
    if isinstance(bp, (int, float)) and not isinstance(bp, bool) and 1 <= bp < 1000:
        return int(bp)
    rest = [x for x in line if isinstance(x, dict) and not x.get("you")]
    if given and rest:
        rest = rest[1:]
    return 1 + sum(1 for x in rest if x.get("hand_back") is True)


# The host's reason for a place with no estimate (line[].eta null: a place the card can't go to now) - its words, or one
# of these codes - in this app's words for this computer's own place, mid-sentence.
_ETA_WHY_KEYS = ("eta_why", "no_eta", "eta_reason", "no_eta_why", "why")
_ETA_WHYS = {
    "away": "no estimate while you're away",
    "parked": "you missed your turn — your place is kept", "missed": "you missed your turn — your place is kept",
    "blocked": "the owner has blocked you from it for now",
    "kept_out": "the owner isn't sharing it with you right now", "access": "the owner isn't sharing it with you right now",
    "vip_only": "the owner isn't sharing it with you right now", "nobody": "the owner isn't sharing it with you right now",
    "one_card": "you have the other card — one card each, so this one waits until you're done there",
    "other_card": "you have the other card — one card each, so this one waits until you're done there",
    "one_each": "you have the other card — one card each, so this one waits until you're done there",
    "chat_only": "it's shared with you for chat only",
    "pictures_off": "the owner has turned off this computer's use of it for now",
}


def _eta_why(me) -> str:
    """Why this computer's place has no estimate, mid-sentence ("you have the other card — one card each, …"), from the
    host's reason on its line entry; "" when it has an estimate or the host gives no reason (an older host)."""
    if not isinstance(me, dict) or me.get("eta") is not None:
        return ""
    for k in _ETA_WHY_KEYS:
        v = me.get(k)
        if isinstance(v, dict):
            v = v.get("text") or v.get("why") or v.get("code")
        if not isinstance(v, str) or not v.strip():
            continue
        v = v.strip()
        if v in _ETA_WHYS:
            return _ETA_WHYS[v]
        if " " in v:                         # (the host's own words)
            v = v.rstrip(".").strip()
            return v[0].lower() + v[1:] if len(v) > 1 and not v[1].isupper() else v
    return ""


def _card_note(view, cid, mine, state=None, problem=None) -> dict | None:
    """The newest notice worth showing under that card for this computer, or None. A notice that no
    longer fits (a "your turn, start within 2:00" once the turn started, a place-in-line note after
    leaving the line, a "went offline" once the card works again) isn't shown."""
    best = None
    for age, n in _notices(view, _GUEST_NOTES):
        on = n.get("card")
        if age > SHARE_NOTE_S or not (on == cid or (on in (None, "", "all") and _is_closing(n))):
            continue
        k = n.get("kind")
        # (a card problem: while the card isn't working - also the moment right after it, while the turn's
        # pictures are saved ("draining") before the host shows it "not working")
        if k == "card_problem" and not _problem_shown(state, problem, age):
            continue
        turn = bool(mine and mine.get("turn"))
        # (while the host starts the card's picture engine for this turn the show-up time waits: its "Start
        # within 2:00 or it goes to the next person" isn't true yet - the pages say "Starting…" instead)
        if k in ("your_turn", "resumed") and (not (turn and mine.get("state") == "ready") or mine.get("starting")):
            continue
        if k in ("joined", "next_up", "moved", "bumped") and not (mine and not turn):
            continue
        # ("You missed your turn. Your place is kept…" is old news once the card is offered to it again - Take my turn
        # - and its engine starts; "… so you've left the line" without a place is still why)
        if k == "missed" and turn:
            continue
        if k == "turn_ending" and not turn:
            continue
        if best is None or _nid(n) > _nid(best):
            best = n
    if best is None:
        return None
    text = str(best.get("text"))
    if best.get("kind") in ("your_turn", "resumed"):
        # (the line above counts the show-up time down live: the notice's own "Start within 2:00" - as it was when the
        # turn was offered - isn't repeated under it; "It's your turn on the RTX 5070 Ti!" alone only repeats that line)
        text = _START_WITHIN.sub("", text).strip()
        if best.get("kind") == "your_turn" and _YOUR_TURN_ONLY.match(text):
            return None
    return {"id": best.get("id"), "kind": best.get("kind"), "text": text, "closing": _is_closing(best),
            "why": best.get("why") if isinstance(best.get("why"), str) else None}


# "… Start within 2:00 or it goes to the next person." / "… Start within 2:00." (the host's your_turn / resumed notices)
_START_WITHIN = re.compile(r"\s*Start within \d+:\d\d(?: or it goes to the next person)?[.!]?")
_YOUR_TURN_ONLY = re.compile(r"^It[’']s your turn on the [^!]+!?$")


# A drain's holder.bumping: true (a round-15 host), or the owner action's reason - Gaming, Use it now / Take all
# ("bumped"), his giving the turn to someone else ("given").
_BUMP_WHYS = ("bumped", "gaming", "given", "use_now", "owner")


def _bump_why(b):
    """holder.bumping as this app reads it: True (the owner needs the card), the reason ("gaming", "bumped", "given",
    …) when the host names one of the owner's actions, else False (their own Done / Leave, time up, End turn, a card
    problem - any other word too)."""
    if b is True:
        return True
    if isinstance(b, str) and b in _BUMP_WHYS:
        return b
    return False


def share_summary(view) -> dict:
    """A paired computer's GET /v1/share/state answer boiled down for the Suite's pages (hub lines,
    Visual Builder's card picker, the waiting room): per picture card its state in words, the turn's
    end (pages count it down against the host's clock, `now`), how many wait, and this computer's
    place or turn ("mine": {turn: false, position, ordinal, eta, eta_text, ...} / {turn: true, state:
    ready|active|draining, ready_by, ends_at})."""
    if not isinstance(view, dict) or view.get("error"):
        return {"error": str((view or {}).get("error") or "No answer.") if isinstance(view, dict) else "No answer."}
    you = view.get("you") if isinstance(view.get("you"), dict) else {}
    msg = str(view.get("message") or "")
    cards = []
    for c in view.get("cards") or []:
        if not isinstance(c, dict) or "image" not in (c.get("services") or []):
            continue
        h = c.get("holder") if isinstance(c.get("holder"), dict) else None
        line = [x for x in c.get("line") or [] if isinstance(x, dict)]
        me = next((x for x in line if x.get("you")), None)
        mine = None
        if h and h.get("you"):
            st = "draining" if c.get("state") == "draining" else ("active" if h.get("started") else "ready")
            bw = _bump_why(h.get("bumping")) or _bump_why(c.get("bumping"))
            # starting: the host is starting the card's picture engine for this turn; the time to show up
            # waits for it, so the pages say "Starting its picture engine…" instead of counting down.
            mine = {"turn": True, "state": st, "ready_by": h.get("ready_by"), "ends_at": h.get("ends_at"),
                    "kind": h.get("kind"), "started": h.get("started"),
                    "starting": bool(h.get("starting")) and st == "ready",
                    # restarting: its picture engine starts fresh mid-turn (a crash, an eGPU blip) - "Starting fresh —
                    # your clock is paused". clock_paused: the turn's clock is paused (that, or an owner picture running on
                    # the card): no countdown meanwhile.
                    "restarting": bool(h.get("starting")) and st == "active" and _clock_paused(h),
                    "clock_paused": st == "active" and _clock_paused(h),
                    # problem: the turn ended because the card stopped working (not one of the owner's actions) - its
                    # last pictures are saved; it is paused, and its time is owed
                    "problem": st == "draining" and not bw and _card_problem_now(view, c),
                    # bumping: its last picture finishes because the owner needs the card (Gaming / Use it now) -
                    # this computer is first when it's back (the host says so on the holder, or on the card: true, or
                    # the reason). bump_why: that reason when the host gives one - "given": the owner gave the card to
                    # someone else (first after their turn) -, else "".
                    "bumping": bool(bw) and st == "draining",
                    "bump_why": bw if isinstance(bw, str) and st == "draining" else ""}
            # back_position / back_ord: while that drain runs, where it comes back - 1 / "1st" (first when it's back,
            # first after their turn), or behind older hand-backs ("then you're 2nd in line when it's back"); None / ""
            # otherwise
            bp = _back_position(h, line, mine["bump_why"] == "given") if mine["bumping"] else None
            mine["back_position"], mine["back_ord"] = bp, ordinal(bp) if bp else ""
        elif me is not None:
            sm = me.get("saved_minutes")       # (a hand-back's minutes still owed, when the host tells "you")
            # parked: it missed its turn with nobody else waiting - the place is kept until this computer is back
            # ("Take my turn"). missed: it missed a turn there (the host's "missed" on this place; an older host
            # only by parking it, or by its "missed" notice newer than its "bumped" one). hand_back: it goes first
            # when the card is back - true only while bumped (an older host kept saying so after a missed
            # hand-back, so a miss since the bump overrides it).
            parked = me.get("parked") is True
            # (a host that says "missed" on the place says it all: a hand-back after a card problem gets no "bumped"
            # notice, so an older "missed" notice there mustn't override its hand_back)
            gone_by = parked or ("missed" not in me and _missed_since_bump(view, c.get("id")))
            # (eta_why: no estimate for a place the card can't go to now - the host's reason, when it gives one:
            # "you have the other card — one card each, …" instead of "no estimate")
            ew = _eta_why(me)
            mine = {"turn": False, "state": me.get("state") or "waiting", "ticket": me.get("ticket"),
                    "position": me.get("position"), "ordinal": ordinal(me.get("position")), "eta": me.get("eta"),
                    "eta_text": ew or share_eta_text(me.get("eta")), "eta_why": ew, "saved": int(me.get("saved") or 0),
                    "hand_back": bool(me.get("hand_back")) and not gone_by,
                    "missed": bool(me.get("missed")) or gone_by, "parked": parked,
                    "saved_minutes": int(sm) if isinstance(sm, (int, float)) and 0 < sm < 1000 else None}
        eng = c.get("engine") if isinstance(c.get("engine"), dict) else {}
        # (paused for this computer: the owner's pause, "Nobody right now", or "Only my VIPs" for a non-VIP -
        # nobody new starts, so no estimate and no countdown of someone else's turn)
        paused = bool(c.get("paused")) or c.get("state") == "paused"
        text = share_card_text(c, view.get("host") or "")
        if msg:                              # (the owner's message is shown once, on its own line)
            text = re.sub(r"\s*“" + re.escape(msg) + "”", "", text).strip()
        # you_left: why this computer isn't in that line any more - "leave" (its own Leave), "removed" (the
        # owner took it out), "done" (its turn ended with I'm done); an older host's plain true is one of them.
        yl = c.get("you_left") if mine is None else None
        pw = share_pause_why(c)
        # (a host that sends no why while someone else's turn runs on a card "Who can use my cards" keeps from this
        # computer - paused for it all the same: the why from its access setting, not "paused by the owner" and
        # not that turn's countdown. Never for this computer's own turn, which keeps its countdown.)
        if (not pw and paused and c.get("state") not in ("owner", "gaming", "error", "paused")
                and not (h and h.get("you")) and not str(c.get("why") or "").startswith("Paused by the owner")):
            pw = _access_why(view)
        counts = bool(h) and c.get("state") != "paused" and not pw
        # (a turn whose clock is paused - its engine starting fresh, an owner picture running -: its end keeps moving
        # later, so no countdown meanwhile)
        cards.append({"id": c.get("id"), "name": c.get("name") or c.get("id") or "", "state": c.get("state"),
                      "text": text, "ends_at": h.get("ends_at") if counts and not _clock_paused(h) else None,
                      "ending": bool(counts and h.get("ending")), "waiting": len(line), "mine": mine,
                      # (pause_text: the same mid-sentence - "right now STUDIO-PC shares its cards only with its VIPs")
                      "pause_why": pw, "pause_text": _lower_first(pw, view.get("host") or "") if pw else "",
                      "running": bool(eng.get("running")), "engine_known": "running" in eng, "paused": paused,
                      "free_now": c.get("state") == "free" and not line and not paused,
                      "you_left": yl if isinstance(yl, str) and yl else bool(yl),
                      "note": _card_note(view, c.get("id"), mine, c.get("state"), c.get("problem"))})
    can_use = str(you.get("can_use") or "both")
    return {"rev": view.get("rev"), "now": view.get("now"), "host": str(view.get("host") or ""),
            "message": str(view.get("message") or ""), "paused": bool(view.get("paused")),
            "counts_as_me": bool(you.get("counts_as_me")), "blocked": bool(you.get("blocked_until")),
            "pictures": can_use in ("both", "pictures"), "cards": cards, "at_stake": share_at_stake(view),
            "closing": share_closing_text(view)}


GAMES_NOTE = "Games aren't detected yet — press Gaming before you play."


def share_owner_summary(view, guard=None) -> dict:
    """The owner's GET /v1/share/state answer for the hub strip (docs 7.2): per picture card its state
    in the owner's words, how many wait, and the buttons that apply - Use it now, Gaming, Give it back and
    Done gaming (also while a guest's last picture finishes before the owner's hold), Check again on a card
    that isn't working, Resume on a card paused by itself (all paused: the strip's own Resume); the owner's
    notices ("Sam has waited 10 min for the card you're holding"); and games_note while the host can't tell
    a game is running (guard: its game_guard option works - True / False, None when it couldn't say)."""
    if not isinstance(view, dict) or view.get("error"):
        return {"error": str((view or {}).get("error") or "No answer.") if isinstance(view, dict) else "No answer."}
    gaming_ok = sys.platform != "darwin"         # (no Gaming on a Mac host: docs 8.19)
    all_paused = bool(view.get("paused"))
    host = str(view.get("host") or "")
    cards = []
    for c in view.get("cards") or []:
        if not isinstance(c, dict) or "image" not in (c.get("services") or []):
            continue
        state = c.get("state")
        h = c.get("holder") if isinstance(c.get("holder"), dict) else {}
        name = _nick(h.get("name")) or "someone"
        hold = c.get("hold") if isinstance(c.get("hold"), dict) else {}
        kind = hold.get("kind")
        toward = kind if state == "draining" else None    # (the owner is taking it back: their picture finishes)
        own_pause = bool(c.get("paused_info"))           # (this card paused by itself, not "pause all")
        ends = None
        if state == "free":
            # (Only my VIPs: whoever waits isn't a VIP, or they would be offered it - nobody is picked meanwhile)
            waiting_now = any(isinstance(x, dict) for x in c.get("line") or [])
            text = "free (only VIPs can start)" if view.get("access") == "vip_only" and waiting_now else "free"
        elif state == "ready":
            text = f"held for {name}"
        elif state in ("in_use", "ending"):
            # (that turn's clock paused - its ComfyUI starting fresh, his own picture running on the card -: its end keeps
            # moving later, so no countdown meanwhile)
            if _clock_paused(h):
                text = f"{name}'s turn (clock paused)"
            else:
                text, ends = f"{name}'s turn", h.get("ends_at")
        elif state == "draining":
            text = f"finishing {name}'s last picture" + (
                ", then gaming" if toward == "gaming" else ", then it's yours" if toward else "")
        elif state == "owner":
            text = "yours" if kind != "presence" else "yours (your window is open)"
        elif state == "gaming":
            text = "gaming"
        elif state == "paused":
            # (a card paused by itself or by "pause all" says paused; one paused because "Who can use my cards"
            # is "Nobody right now" says the host's why: "STUDIO-PC isn't sharing its cards right now")
            why = "" if own_pause or all_paused else share_pause_why(c)
            text = _lower_first(why, host) if why else "paused"
        elif state == "error":
            text = "not working" + (f": {c.get('why')}" if c.get("why") else "")
        else:
            text = str(state or "")
        if state == "gaming" or toward == "gaming":
            buttons = [["give_back", "Done gaming"]]
        elif (state == "owner" or toward) and kind == "use_now":
            buttons = [["give_back", "Give it back"], ["gaming", "Gaming"]]
        elif state == "owner" or toward:
            buttons = [["gaming", "Gaming"]]
        elif state == "error":
            # (a card problem during his own hold - his window keeping a broken ComfyUI while he games -: Check again,
            # and his hold's own way out stays)
            buttons = [["check_again", "Check again"]] + (
                [["give_back", "Done gaming"]] if kind == "gaming" else
                [["give_back", "Give it back"]] if kind == "use_now" else [])
        elif state == "paused":
            buttons = [["gaming", "Gaming"]]
        else:
            buttons = [["use_now", "Use it now"], ["gaming", "Gaming"]]
        if own_pause and not all_paused and state != "error":
            if state != "paused":
                text += " (paused)"
            buttons = [["resume", "Resume"]] + buttons
        if not gaming_ok:
            buttons = [b for b in buttons if b[0] != "gaming"]
        cards.append({"id": c.get("id"), "name": c.get("name") or c.get("id") or "", "state": state, "text": text,
                      "ends_at": ends, "waiting": len([x for x in c.get("line") or [] if isinstance(x, dict)]),
                      "hold": kind, "buttons": buttons, "paused": bool(c.get("paused")), "paused_own": own_pause,
                      "owner_window": bool(c.get("owner_window"))})   # (the owner's own ComfyUI is open on it)
    states = {c["id"]: c["state"] for c in cards}
    # (when each card's hold began: a notice about a hold - "Sam has waited 10 min for the card you're holding",
    # "Stopping its picture engine ended Lina's turn, so the card is yours until you press Give it back" - is about that
    # hold only: not shown once it ended, nor again with Give it back on a later one - Use it now, his own window)
    since, told = {}, set()
    for c in view.get("cards") or []:
        if not isinstance(c, dict) or c.get("id") is None or "hold" not in c:
            continue
        told.add(c["id"])                    # (a host that says nothing about holds: nothing is filtered by them)
        if isinstance(c.get("hold"), dict):
            try:
                since[c["id"]] = float(c["hold"].get("since"))
            except (TypeError, ValueError):
                since[c["id"]] = None        # (a hold whose start isn't said: its notices aren't filtered by it)

    def of_this_hold(n) -> bool:
        if n.get("kind") != "waiting_on_your_hold" and n.get("kind") not in _STOP_HOLD_NOTES:
            return True
        cid = n.get("card")
        if cid not in told:
            return True
        if cid not in since:
            return False                     # (the card isn't held for him now)
        try:
            at = float(n.get("at"))
        except (TypeError, ValueError):
            return True
        return since[cid] is None or at >= since[cid] - 0.5
    # (give_back: the notice is about a card held for the owner - Give it back on it, and it goes once the card isn't
    # his any more. A kind this app doesn't know yet - a newer host's owner notice - is shown as it is.)
    known = set(_OWNER_NOTES) | set(_GUEST_NOTES)
    newer = [k for k in {str(n.get("kind")) for n in view.get("notices") or [] if isinstance(n, dict) and n.get("kind")}
             if k not in known]
    # (card_problem: while the card isn't working - also during the moment its turn's pictures are saved right after
    # the problem ("draining": the host's `problem` flag, or a fresh notice from a host without one), before the host
    # shows it "not working")
    problems = {c.get("id"): c.get("problem") for c in view.get("cards") or [] if isinstance(c, dict)}
    # (close_window: about the owner's own ComfyUI window holding a broken engine - "Close it" on it while AI Suite's own
    # window is open on that card: the card's owner_window)
    notes = [{"id": n.get("id"), "kind": n.get("kind"), "card": n.get("card"), "text": str(n.get("text")),
              "give_back": n.get("kind") == "waiting_on_your_hold" or n.get("kind") in _STOP_HOLD_NOTES,
              "close_window": n.get("kind") in _ENGINE_KEPT_NOTES}
             for age, n in _notices(view, tuple(_OWNER_NOTES) + tuple(newer)) if age <= 3600 and of_this_hold(n)
             and (n.get("kind") != "card_problem"
                  or _problem_shown(states.get(n.get("card")), problems.get(n.get("card")), age))]
    return {"rev": view.get("rev"), "now": view.get("now"), "paused": all_paused,
            "paused_until": view.get("paused_until"), "cards": cards, "notices": notes,
            # (also while a guest's last picture finishes before Gaming: the owner pressed it already)
            "gaming": any(c["state"] == "gaming" or (c["state"] == "draining" and c["hold"] == "gaming")
                          for c in cards),
            "games_note": GAMES_NOTE if gaming_ok and guard is not True and cards else ""}


class ShareWatch:
    """One long-poll of a host's GET /v1/share/state, on its own daemon thread, and only while
    something is at stake: keep(last view) says so (a guest: a place in line or a turn; the owner:
    sharing is on), or a window pinned it (a waiting room). Each answer goes to the listeners as
    fn({"view": view}); while the host can't be reached, fn({"error": text, "lost": bool}) - lost once
    it has failed for SHARE_LOST_S ("Lost touch with <host>"). Tries again after 2, 5, 10, then every
    30 s; the first try after a failure doesn't wait for news (the line shows again as soon as the host
    answers). A 401/403/404 (unpaired, a host without sharing) ends it: fn({"error", "gone": True}). So does
    failing for SHARE_GONE_S (the host stopped sharing; its line is gone by then), or the first failure
    after the host's closing notice: fn({"error": its closing notice or "<host> stopped sharing.", "gone":
    True, "stopped": True}), and the last view is forgotten, so nothing restarts it until something new is
    asked of that host. Time this computer spent asleep (a try or a wait that took far longer than it can)
    doesn't count as failing."""

    def __init__(self, fetch, keep, label: str, wait: float):
        self._fetch = fetch                  # fetch(since, wait) -> state view or {"error", "status"}
        self._keep = keep
        self.label = label
        self.wait = wait
        self._lock = threading.Lock()
        self._listeners: list = []
        self._thread = None
        self._stop = False
        self._wake = threading.Event()
        self.pins = 0
        self.last = None                     # the newest view
        self.rev = None
        self.lost = False

    def listen(self, fn) -> None:
        with self._lock:
            if fn not in self._listeners:
                self._listeners.append(fn)

    def unlisten(self, fn) -> None:
        with self._lock:
            if fn in self._listeners:
                self._listeners.remove(fn)

    def running(self) -> bool:
        with self._lock:
            return self._thread is not None

    def _wanted(self) -> bool:
        """(Under the lock.)"""
        if self._stop or closing():
            return False
        try:
            return self.pins > 0 or bool(self._keep(self.last))
        except Exception as e:  # noqa: BLE001
            _log(f"share watch {self.label}: {type(e).__name__}: {e}")
            return False

    def ensure(self) -> bool:
        """Start the long-poll unless it runs or nothing is at stake. True while it runs."""
        with self._lock:
            if self._thread is not None:
                self._stop = False           # (a stop asked for just before: it carries on instead)
                return True
            self._stop = False
            if not self._wanted():
                return False
            t = self._thread = threading.Thread(target=self._run, daemon=True, name=f"share-watch:{self.label}")
        t.start()
        return True

    def stop(self) -> None:
        """End the long-poll after the request in flight (it isn't waited for)."""
        with self._lock:
            self._stop = True
        self._wake.set()

    def poke(self) -> None:
        """Cut a wait between tries short (a click that may have fixed things)."""
        self._wake.set()

    def pin(self, delta: int) -> None:
        with self._lock:
            self.pins = max(0, self.pins + delta)
        if delta > 0:
            self.ensure()

    def feed(self, view) -> None:
        """A state answer fetched elsewhere (one look from a page, after a click): kept, passed on, and
        the long-poll started when it shows something at stake. An answer older than the one kept
        (by the host's clock) is dropped."""
        if not isinstance(view, dict) or view.get("error"):
            return
        with self._lock:
            old = self.last
            try:
                if old is not None and float(view.get("now") or 0) < float(old.get("now") or 0):
                    return
            except (TypeError, ValueError):
                pass
        self._take(view)
        self.ensure()

    def _take(self, view) -> None:
        with self._lock:
            self.last, self.rev, self.lost = view, view.get("rev"), False
            fns = list(self._listeners)
        self._emit_to(fns, {"view": view})

    def _emit(self, ev) -> None:
        with self._lock:
            fns = list(self._listeners)
        self._emit_to(fns, ev)

    def _emit_to(self, fns, ev) -> None:
        for fn in fns:
            try:
                fn(ev)
            except Exception as e:  # noqa: BLE001
                _log(f"share watch {self.label}: listener: {type(e).__name__}: {e}")

    def _done(self) -> bool:
        """(Thread.) True (and the thread forgotten) when it should end now."""
        with self._lock:
            if self._wanted():
                return False
            self._thread = None
            return True

    def _run(self) -> None:
        fails_since, tries = None, 0
        while True:
            if self._done():
                return
            with self._lock:
                since = self.rev if isinstance(self.rev, int) and fails_since is None else None
            t0 = time.monotonic()
            try:
                r = self._fetch(since, self.wait)
            except Exception as e:  # noqa: BLE001
                r = {"error": f"{type(e).__name__}: {e}"}
            if not isinstance(r, dict):
                r = {"error": f"{self.label} gave an answer this app doesn't understand."}
            if not r.get("error"):
                fails_since, tries = None, 0
                self._take(r)
                if since is not None and r.get("rev") == since and time.monotonic() - t0 < 0.5:
                    self._wake.wait(2.0)     # (a host answering at once with nothing new: never spin)
                    self._wake.clear()
                continue
            if r.get("status") in (401, 403, 404):
                with self._lock:
                    self._thread = None
                self._emit({"error": str(r["error"]), "gone": True})
                return
            now = time.monotonic()
            if fails_since is None:
                fails_since = now
            else:                            # (a try that spanned a sleep: the sleep isn't failing time)
                fails_since = self._slept(fails_since, now - t0, float(self.wait) + 20.0, now)
            with self._lock:
                last = self.last
            closing = share_closing_text(last)     # (the host said it stopped sharing: no 10-minute wait)
            if closing or now - fails_since >= SHARE_GONE_S:
                with self._lock:
                    self._thread = None
                    self.last, self.rev, self.lost = None, None, False
                host = str((last or {}).get("host") or self.label)
                self._emit({"error": closing or f"{host} stopped sharing.", "gone": True, "stopped": True})
                return
            lost = now - fails_since >= SHARE_LOST_S
            with self._lock:
                self.lost = lost
            self._emit({"error": str(r["error"]), "lost": lost})
            delay = SHARE_BACKOFF[min(tries, len(SHARE_BACKOFF) - 1)]
            if lost:
                delay = min(delay, SHARE_LOST_RETRY_S)
            tries += 1
            tw = time.monotonic()
            self._wake.wait(delay)
            self._wake.clear()
            fails_since = self._slept(fails_since, time.monotonic() - tw, delay, time.monotonic())

    @staticmethod
    def _slept(fails_since, took, allowed, now):
        """fails_since, moved on by the time a step took beyond what it can take (this computer slept)."""
        over = took - allowed
        if over > SHARE_SLEPT_S:
            return min(now, fails_since + over)
        return fails_since


class ShareClient:
    """GPU sharing on a LAN host, as a computer paired with it (docs/gpu-sharing.md 7.3-7.4): the line
    for each of its picture cards and this computer's place in it. Every action is one request (plus
    one look at the line, which keeps `watch` up to date); the long-poll runs only while this computer
    has a place in line or a turn there. Messages are the host's own plain words."""

    def __init__(self, node):
        self.node = node
        self.watch = ShareWatch(self._fetch, share_at_stake, node.label, SHARE_WAIT_S)
        self._settings = None                # (when asked, public settings)

    def available(self) -> bool:
        """Does the host keep a line, and is this computer a guest there (not its owner)? Hosts from
        before sharing: False (everything works as before)."""
        n = self.node
        try:
            return n.kind == "http" and n.role == "user" and "sharing" in n.host_features()
        except Exception as e:  # noqa: BLE001
            _log(f"sharing on {n.id}: {type(e).__name__}: {e}")
            return False

    def _call(self, method: str, path: str, body=None, timeout: float = 20.0) -> dict:
        try:
            r = self.node.transport.call(method, path, body, timeout=timeout)
        except Exception as e:  # noqa: BLE001
            _log(f"share {method} {path.split('?')[0]} on {self.node.id}: {type(e).__name__}: {e}")
            r = {"error": f"Something went wrong talking to {self.node.label}."}
        if not isinstance(r, dict):
            return {"error": f"{self.node.label} gave an answer this app doesn't understand."}
        if isinstance(r.get("error"), str) and "(1 people)" in r["error"]:
            r["error"] = r["error"].replace("(1 people)", "(1 person)")
        return r

    def _fetch(self, since, wait) -> dict:
        q = {"wait": int(wait)}
        if since is not None:
            q["since"] = int(since)
        return self._call("GET", "/v1/share/state?" + urllib.parse.urlencode(q), timeout=float(wait) + 20)

    def state(self) -> dict:
        """One look at the host's line (no waiting); it also starts the long-poll while this computer
        has a place in line or a turn there."""
        r = self._fetch(None, 0)
        if not r.get("error"):
            self.watch.feed(r)
        return r

    def _act(self, path: str, body: dict) -> dict:
        r = self._call("POST", path, body)
        self.state()
        return r

    def join(self, card: str, app: str | None = None) -> dict:
        """Get in line for a card (safe to repeat): {ok, ticket, state, position, eta, engine_running}."""
        return self._act("/v1/share/join", {"card": card, "kind": "image", "app": app})

    def leave(self, ticket: str | None = None, card: str | None = None) -> dict:
        return self._act("/v1/share/leave", {"ticket": ticket} if ticket else {"card": card})

    def done(self, card: str) -> dict:
        return self._act("/v1/share/done", {"card": card})

    def let_next_go(self, ticket: str | None = None, card: str | None = None) -> dict:
        return self._act("/v1/share/let-next-go", {"ticket": ticket} if ticket else {"card": card})

    def check_again(self, card: str) -> dict:
        return self._act("/v1/share/check-again", {"card": card})

    def settings(self) -> dict:
        """The host's public sharing settings (cached SHARE_SETTINGS_TTL); {} when it can't say."""
        s = self._settings
        if s is not None and time.time() - s[0] < SHARE_SETTINGS_TTL:
            return s[1]
        r = self._call("GET", "/v1/share/settings")
        val = r.get("settings") if isinstance(r.get("settings"), dict) else None
        if val is None:
            return s[1] if s else {}
        self._settings = (time.time(), val)
        return val

    def get_ready(self) -> bool:
        """May people waiting set a picture up meanwhile (it is saved and starts on their turn)?"""
        v = self.settings().get("get_ready")
        return True if v is None else bool(v)


# --------------------------------------------------------------------------- nodes
class Node:
    """The client's handle on one host."""

    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.id = cfg["id"]
        self.label = cfg.get("label") or self.id
        self.kind = cfg.get("kind") or "local"
        if self.kind == "ssh":
            self.transport = SshTransport(
                host=cfg.get("host"), user=cfg.get("user"), key_path=cfg.get("key_path"),
                port=cfg.get("port") or 22, python=cfg.get("python") or "~/ComfyUI/.venv/bin/python",
                agent_dir=cfg.get("agent_dir") or "~/ai-host/node", home=cfg.get("home"),
                tunnel_base=cfg.get("tunnel_base") or 18188, label=self.label)
        elif self.kind == "http":
            self.transport = HttpTransport(cfg.get("url") or "", cfg.get("token"), label=self.label,
                                           host_id=cfg.get("host_id"), pin=cfg.get("tls_pin"), node_id=self.id)
        else:
            self.kind = "local"
            self.transport = LocalTransport(cfg.get("python"), cfg.get("agent_dir") or NODE_DIR,
                                            cfg.get("home"), label=self.label)
        self._device = cfg.get("device") or None
        self._engines: dict = {}
        self._llms: dict = {}            # device id ("" = the host's default) -> LlmEngine
        self._lock = threading.Lock()
        self._view = None                # (time, devices answer) — short-lived cache
        self._view_lock = threading.Lock()
        self._me = None                  # (time, /v1/me answer) for http hosts
        self._can_download = None        # last known answer (kept while the host can't be asked)
        self._no_leases = False          # its host helper is from before leases (asked the old way)
        self._no_store_versions = False  # its host helper can't compare-and-swap stored texts
        self._features = None            # http hosts: (when asked, hello's "features")
        self._share = None               # http hosts: the ShareClient (its line; made when first needed)

    def __repr__(self) -> str:
        return f"<Node {self.id} {self.kind} {self.label!r}>"

    def _update(self, cfg: dict) -> None:
        """nodes.json changed this host's entry (re-paired, renamed): take the new address,
        key and name without dropping the engines this process holds."""
        self.cfg = cfg
        self.label = cfg.get("label") or self.id
        self.transport.label = self.label
        if self.kind == "http":
            t = HttpTransport(cfg.get("url") or "", cfg.get("token"), label=self.label, host_id=cfg.get("host_id"))
            self.transport.url, self.transport.token, self.transport.host_id = t.url, t.token, t.host_id
            if cfg.get("tls_pin"):                # (re-paired: the key it has now)
                self.transport.pin = cfg.get("tls_pin")
            self._me = None
            self._features = None

    def host_features(self) -> tuple:
        """http hosts: what the host server can do beyond version 1 (hello's "features", e.g.
        "leases": it keeps track of each computer's use of an engine). Asked when first needed and
        again once the answer is FEATURES_TTL old (the host may have been updated meanwhile; no key
        needed); () for other kinds or older hosts. While the host can't be asked: the answer it
        gave last (asked again next time; a hiccup never turns a let-go into a stop for everyone),
        else ()."""
        if self.kind != "http":
            return ()
        f = self._features
        if f is None or time.time() - f[0] >= FEATURES_TTL:
            h = self.transport.hello()
            if h.get("error"):
                return f[1] if f else ()
            f = self._features = (time.time(), tuple(str(x) for x in h.get("features") or [] if isinstance(x, str)))
        return f[1]

    def share_client(self) -> "ShareClient":
        """This host's line for its cards, as this computer sees it (docs/gpu-sharing.md 7.3). One
        object per host for the session; whether the host keeps a line at all: available()."""
        with self._lock:
            sc = getattr(self, "_share", None)
            if sc is None:
                sc = self._share = ShareClient(self)
            return sc

    # --- who this computer is to the host ---------------------------------------------
    def me(self, refresh: bool = False, max_age: float = 60.0) -> dict:
        """What the host lets this computer do: {role, can_download, is_owner, ...}. This
        computer and ssh hosts are ours ("owner"); a LAN host says so in GET /v1/me (cached)."""
        if self.kind != "http":
            return {"role": "owner", "is_owner": True, "can_download": True, "allow_client_downloads": True}
        m = self._me
        if not refresh and m and time.time() - m[0] < (max_age if not m[1].get("error") else 10.0):
            return m[1]
        ans = self.transport.me()
        self._me = (time.time(), ans)
        if not ans.get("error"):
            self._can_download = bool(ans.get("can_download"))
            role = "owner" if ans.get("role") == "admin" else (ans.get("role") or self.cfg.get("role") or "user")
            if role != self.cfg.get("role") and role in ("owner", "user"):
                self.cfg["role"] = role
        return ans

    @property
    def role(self) -> str:
        """"owner" (this computer, ssh hosts, or a LAN host's own key) or "user" (paired)."""
        if self.kind != "http":
            return "owner"
        m = self._me[1] if self._me else {}
        r = m.get("role") if not m.get("error") else None
        r = r or self.cfg.get("role") or "user"
        return "owner" if r in ("admin", "owner") else "user"

    @property
    def can_download(self) -> bool:
        """May this computer download models onto the host? (Owner: always; a paired computer:
        while the host's owner allows it. When the host can't be asked, the last answer.)"""
        if self.kind != "http":
            return True
        m = self.me()
        if not m.get("error"):
            return bool(m.get("can_download"))
        return True if self._can_download is None else self._can_download

    # --- agent calls -------------------------------------------------------------
    def run(self, *args, timeout: float = 60, stdin: bytes | None = None) -> dict:
        args = [str(a) for a in args]
        call = _Call(self, args[0] if args else "")
        with _calls_cond:
            # Checked and registered under one lock, so once begin_shutdown() returns
            # every call is either refused or visible to wait_calls / abort_calls.
            if _closing.is_set() and call.cmd not in _CLEANUP_CMDS:
                return {"error": CLOSING_MSG}
            _calls.add(call)
        prev = getattr(_tls, "call", None)
        _tls.call = call
        try:
            if stdin is not None:
                r = self.transport.run(args, timeout, stdin=stdin)
            else:
                r = self.transport.run(args, timeout)
        except Exception as e:  # noqa: BLE001 - transports shouldn't raise; belt and braces
            _log(f"run {self.id} {args[:1]}: {type(e).__name__}: {e}")
            r = {"error": f"Something went wrong talking to {self.label}."}
        finally:
            _tls.call = prev
            with _calls_cond:
                _calls.discard(call)
                _calls_cond.notify_all()
        if call.aborted:
            return {"error": CLOSING_MSG}
        return r if isinstance(r, dict) else {"error": f"{self.label} gave an answer this app doesn't understand."}

    def gpus(self, refresh: bool = False) -> dict:
        # The first call on a host runs a torch probe (up to ~2 minutes).
        return self.run("gpus", *(["--refresh"] if refresh else []), timeout=200)

    def config(self) -> dict:
        r = self.run("config", timeout=60)
        if isinstance(r.get("config"), dict):
            return r["config"]
        return r

    def engines(self) -> dict:
        """What the host says is running: {engines: [{device, kind, port, pid, alive, answering,
        users: [{role, by, label, live}], warm_until}]} (users / warm_until from helpers that keep
        leases)."""
        return self.run("engines", timeout=60)

    def others_using(self, engines, kind: str = "comfy", idle_host=None):
        """Who else uses these engines (Engine objects of this host), as the host says right now:
        (users, known). users: [{role, by, label}] without this program's own lease on each;
        known=False when the host couldn't say (its helper is from before leases, or it didn't
        answer) — then users holds what the host said when each was opened. One host call.
        idle_host: optional callable(ports) -> the ports among them that this computer's host
        server holds with no other computer using them now (only kept ready): its lease there is
        nobody's use, so it is left out. Called only when such a lease is listed."""
        engines = [e.current() for e in engines or []]
        if self.kind == "http" or not engines:
            return [], True
        r = self.engines()
        rows = r.get("engines") if isinstance(r.get("engines"), list) else None
        per, known = [], rows is not None        # [(port, users)]
        for e in engines:
            if rows is None:                 # the host didn't answer: what it said at the open
                per.append((None, e.others()))
                continue
            row = next((x for x in rows if isinstance(x, dict) and x.get("kind", "comfy") == kind and (
                (e.port and x.get("port") == e.port) or (e.device and x.get("device") == e.device))), None)
            if row is None:                  # not running there any more: nobody uses it
                continue
            if not isinstance(row.get("users"), list):
                known = False                # a helper from before leases can't say
                per.append((None, e.others()))
                continue
            users = [u for u in row["users"] if isinstance(u, dict) and u.get("live") is not False]
            mine_by = e.lease_by if self.kind == "local" else "ssh-suite"
            if self.kind == "local":
                # This computer runs one Suite: every "suite" lease on it is ours.
                per.append((row.get("port"), [u for u in users if u.get("by") != mine_by]))
            else:
                # An ssh host may serve other computers' Suites too: only our one lease is left out.
                per.append((row.get("port"), other_users(users, mine_by, 1 if e.lease else 0)))
        hosted = [p for p, us in per if p is not None and any(_host_user(u) for u in us)]
        if hosted and idle_host is not None:
            try:
                idle = set(idle_host(hosted) or ())
            except Exception as ex:  # noqa: BLE001
                _log(f"others_using: host server: {type(ex).__name__}: {ex}")
                idle = set()
            per = [(p, [u for u in us if not (p in idle and _host_user(u))]) for p, us in per]
        out = []
        for _p, us in per:
            out += us
        return out, known

    def release_named_leases(self) -> dict:
        """ssh hosts: let go of every lease this computer's Suite holds there by name
        (engine-release --lease-name pc-suite@<id> --all) — the start-up clean-up after a crash,
        and the exit's catch-all. {ok, released: [answers]} or {error}. Older helpers (no leases)
        have nothing to let go of."""
        if self.kind != "ssh" or self._no_leases:
            return {"ok": True, "released": []}
        out = []
        for name in pc_lease_names():
            r = self.run("engine-release", "--lease-name", name, "--all", timeout=90)
            if _unknown_command(r, "engine-release") or _unknown_option(r, "--lease"):
                return {"ok": True, "released": out, "old_helper": True}
            if r.get("error"):
                return {"error": str(r["error"]), "released": out}
            out.append(r)
        return {"ok": True, "released": out}

    # --- devices -------------------------------------------------------------------
    @property
    def device(self) -> str | None:
        """The card the user prefers on this host (None = the host's default)."""
        return self._device

    def set_device(self, device_id: str | None) -> None:
        self._device = device_id or None
        save_node_field(self.id, "device", self._device)

    def devices(self, refresh: bool = False, max_age: float = 120.0) -> dict:
        """The host's cards as this client should see them:

          gpus      cards the host lets images run on and that work (picker order)
          all_gpus  everything the host found, each with `assigned` (what it is used for)
          default   the host's default image card id (or None)
          error     plain message when the host couldn't be asked
        """
        with self._view_lock:
            if self._view and self._view[1].get("error"):
                max_age = min(max_age, 10.0)     # a host that was asleep may be back: ask again soon
            if not refresh and self._view and time.time() - self._view[0] < max_age:
                return self._view[1]
            g = self.gpus(refresh)
            if g.get("error") or not isinstance(g.get("gpus"), list):
                view = {"gpus": [], "all_gpus": [], "default": None,
                        "error": g.get("error") or f"{self.label} didn't list its graphics cards."}
                self._view = (time.time(), view)
                return view
            # The host's gpus answer carries its assignment; older hosts need a config call.
            assign = g.get("assign") if isinstance(g.get("assign"), dict) else None
            if assign is None:
                cfg = self.config()
                assign = (cfg.get("assign") or {}) if not cfg.get("error") else {}
            order = list(assign.get("image") or [])
            recs = [{k: v for k, v in d.items() if k != "bind"} for d in g["gpus"] if isinstance(d, dict)]
            for d in recs:
                if not isinstance(d.get("assigned"), list):
                    d["assigned"] = ["image"] if d.get("id") in order else []
            image = [d for d in recs if d.get("usable") and "image" in d["assigned"]]
            if not image and not order and not any(d.get("assigned") for d in recs):
                # An older host without assignments: any working graphics card will do.
                image = [d for d in recs if d.get("usable") and d.get("vendor") != "cpu"]
                image.sort(key=lambda d: -(d.get("vram_bytes") or 0))
            rank = {i: n for n, i in enumerate(order)}
            image.sort(key=lambda d: rank.get(d.get("id"), len(rank)))
            default = image[0]["id"] if image else None
            for d in recs:
                d["label"] = device_label(d)
                d["short"] = short_gpu_name(d.get("name"))
                d["default"] = d.get("id") == default
            view = {"gpus": image, "all_gpus": recs, "default": default, "error": None,
                    "assign": assign, "torch": g.get("torch")}
            self._view = (time.time(), view)
            return view

    def device_record(self, device_id: str | None) -> dict | None:
        """The host's record for a card, from the cached view (no host call if cached)."""
        if not device_id:
            return None
        view = self._view[1] if self._view else self.devices()
        return next((d for d in view.get("all_gpus") or [] if d.get("id") == device_id), None)

    def effective_device(self) -> str | None:
        """The preferred card if the host still allows it, else the host's default."""
        view = self.devices()
        if view.get("error"):
            return self._device
        ids = [d.get("id") for d in view["gpus"]]
        return self._device if self._device in ids else view.get("default")

    # --- engines -------------------------------------------------------------------
    def engine(self, device: str | None = None) -> Engine:
        """The Engine object for a card (one per card, kept for the session)."""
        dev = device or self.effective_device()
        rec = self.device_record(dev) if dev else None      # may ask the host: outside the lock
        with self._lock:
            e = self._engines.get(dev or "")
            if e is None and dev:
                # An engine first opened without a known card may already run it.
                e = next((x for x in self._engines.values() if x.device == dev), None)
                if e is not None:
                    self._engines[dev] = e
            if e is None and not dev:
                # The host couldn't say which card is its default just now (asleep, a
                # network hiccup): an engine already up on this host is the best guess,
                # rather than a second Engine object for a card that has one.
                live = [x for x in self._engines.values() if x.state in ("running", "starting")]
                e = live[0] if live else next((x for x in self._engines.values() if x.started_here), None)
            if e is None:
                e = self._engines[dev or ""] = Engine(self, dev)
            e = e.current()
            if rec and not e.device_name:
                e.device_name = short_gpu_name(rec.get("name"))
            return e

    def engine_objects(self) -> list:
        with self._lock:
            return list(self._engines.values())

    # --- chat (LLM) ----------------------------------------------------------------
    def llm(self, device: str | None = None) -> LlmEngine:
        """The host's chat engine (one object per card, kept for the session). device:
        a card for a local private Ollama (None = the host's chat card, assign.llm);
        ssh and LAN hosts run their own Ollama, so it is ignored there."""
        key = device or ""
        with self._lock:
            e = self._llms.get(key)
            if e is None and device:
                e = next((x for x in self._llms.values() if x.device == device), None)
            if e is None:
                e = self._llms[key] = LlmEngine(self, device)
            return e

    def llm_objects(self) -> list:
        with self._lock:
            return list({id(e): e for e in self._llms.values()}.values())

    def ollama_tunnel_port(self) -> int:
        """ssh hosts: this computer's end of the tunnel to the host's Ollama (Chat-Bot's
        TUNNEL_LOCAL_PORT, 11435 here). Never 11434: that is where an Ollama app on THIS
        computer listens, and it would be taken for the host's (config.py's default when .env
        doesn't set TUNNEL_LOCAL_PORT)."""
        p = self.cfg.get("ollama_port")
        if not p:
            try:
                import config
                p = getattr(config, "TUNNEL_LOCAL_PORT", None)
            except Exception:  # noqa: BLE001 - config needs .env; missing is fine
                p = None
        try:
            p = int(p or OLLAMA_TUNNEL_PORT)
        except (TypeError, ValueError):
            return OLLAMA_TUNNEL_PORT
        if p == OLLAMA_APP_PORT:
            return OLLAMA_TUNNEL_PORT
        return p if 0 < p < 65536 else OLLAMA_TUNNEL_PORT

    # --- the host's stored texts (axioms, dogmas, prefs, theme) -------------------------
    def host_home(self) -> str | None:
        """This computer's host folder (local hosts only): where host.py and the agent keep state."""
        if self.kind != "local":
            return None
        return os.path.abspath(os.path.expanduser(self.cfg.get("home") or os.path.join("~", "ai-host")))

    def store_get(self, name: str):
        """The host's stored text `name` (axioms | dogmas | prefs | theme), or None when the host
        has none. Raises HostError (plain message) when the host couldn't be asked — so a
        failure is never mistaken for "not set" (which would let a seed overwrite real text)."""
        if name not in STORE_NAMES:
            raise HostError(f"Unknown stored text '{name}'.")
        if self.kind == "http":
            return self.transport.store_get(name)
        if self.kind == "ssh":
            return self._agent_store_get(name)[0]
        return self._file_store_get(name)

    def store_read(self, name: str) -> tuple:
        """(text, version) for a save that must not overwrite someone else's: the stored text
        (None = nothing stored) and the host's own version of it, to hand back as
        store_set(if_version=...). version is None when the host can't compare-and-swap (an older
        host server or helper): a save then can only check, not guarantee. Raises HostError like
        store_get. This computer's text is read through its host helper (the one writer every
        program here shares), or straight from the file when the helper can't run."""
        if name not in STORE_NAMES:
            raise HostError(f"Unknown stored text '{name}'.")
        if self.kind == "http":
            return self.transport.store_read(name)
        if self.kind == "local" and (self._no_store_versions or not self._local_agent_ok()):
            return self._file_store_get(name), None
        try:
            return self._agent_store_get(name)
        except HostError:
            if self.kind != "local":
                raise
            return self._file_store_get(name), None

    def _local_agent_ok(self) -> bool:
        # (the agent runs with ComfyUI's Python or, without ComfyUI, this app's own: LocalTransport.run)
        t = self.transport
        return os.path.isfile(os.path.join(t.agent_dir, "agent.py"))

    def _agent_store_get(self, name: str) -> tuple:
        r = self.run("store-get", name, timeout=60)
        if r.get("error"):
            raise HostError(str(r["error"]))
        if "text" not in r:
            raise HostError(f"{self.label} gave an answer this app doesn't understand.")
        t = r.get("text")
        v = r.get("version") if isinstance(r.get("version"), str) else None
        if v is None and not self._no_store_versions:
            self._no_store_versions = True
            _log(f"{self.id}: its host helper doesn't keep versions of stored texts yet")
        return (None if t is None else str(t)), v

    def _file_store_get(self, name: str):
        path = os.path.join(self.host_home(), "store", name + ".txt")
        try:
            with open(path, "rb") as f:
                return f.read().decode("utf-8", "replace")
        except FileNotFoundError:
            return None
        except OSError as e:
            _log(f"store_get {path}: {e}")
            raise HostError(f"Couldn't read the saved {name} on this computer ({e.strerror or e}).") from None

    def store_set(self, name: str, text: str, if_missing: bool = False, if_version: str | None = None):
        """Save the host's text `name`. (ok, message); message is "saved", or "kept" when
        if_missing found a text already there (seeding a new host never overwrites).

        if_version (a version store_read gave): compare-and-swap — the host writes only if its
        text is still that version, in one step on the host (host.py If-Match, the helper's
        store-set --if-version), so an edit saved from elsewhere in between is never overwritten.
        When it changed, nothing is written and StoreChanged is raised (with the host's text now,
        when it said). A host that can't compare-and-swap yet saves as before."""
        if name not in STORE_NAMES:
            return False, f"Unknown stored text '{name}'."
        data = (text or "").encode("utf-8")
        if len(data) > STORE_MAX:
            return False, f"That's too long to save on the host (the limit is {STORE_MAX // 1024} KB)."
        if self.kind == "http":
            if if_missing:
                # Look first (a host from before If-None-Match would overwrite), then write only if
                # still nothing is stored (If-None-Match: *), so a text saved meanwhile stays.
                try:
                    if self.transport.store_get(name) is not None:
                        return True, "kept"
                except HostError as e:
                    return False, str(e)
                return self.transport.store_set(name, text or "", if_missing=True)
            return self.transport.store_set(name, text or "", if_version=if_version)
        cas = if_version is not None and not if_missing
        # Through the helper whenever it can run here: it writes under the store lock host.py's
        # If-Match PUT takes too, so a save without a version can't race a guest's edit. (Seeding
        # with if_missing never replaces a text, so the direct write below is safe for it.)
        if self.kind == "ssh" or (not if_missing and self._local_agent_ok()):
            args = ["store-set", name, "--b64", "-"] + (["--if-missing"] if if_missing else [])
            if cas:
                args += ["--if-version", if_version]
            r = self.run(*args, timeout=60, stdin=base64.b64encode(data))
            if cas and _unknown_option(r, "--if-version"):
                # A helper from before compare-and-swap: the caller's own check has to do.
                self._no_store_versions = True
                _log(f"{self.id}: its host helper can't compare-and-swap stored texts; saving {name} without")
                r = self.run(*args[:-2], timeout=60, stdin=base64.b64encode(data))
            elif cas and _store_conflict(r):
                raise StoreChanged.from_answer(r, self.label)
            if r.get("error"):
                return False, str(r["error"])
            if not r.get("ok"):
                return False, f"{self.label} didn't save it."
            return True, "kept" if r.get("kept") else "saved"
        folder = os.path.join(self.host_home(), "store")
        path = os.path.join(folder, name + ".txt")
        if if_missing and os.path.exists(path):
            return True, "kept"
        tmp = f"{path}.{os.getpid()}-{threading.get_ident()}.tmp"
        try:
            os.makedirs(folder, exist_ok=True)
            with open(tmp, "wb") as f:
                f.write(data)
            if if_missing:
                try:
                    os.link(tmp, path)               # fails when the name exists: never replaces
                    os.remove(tmp)
                    return True, "saved"
                except FileExistsError:
                    os.remove(tmp)
                    return True, "kept"
                except OSError:
                    if os.path.exists(path):         # no hard links on this disk
                        os.remove(tmp)
                        return True, "kept"
            for attempt in range(5):
                try:
                    os.replace(tmp, path)
                    return True, "saved"
                except PermissionError:          # Windows: a reader has it open for a moment
                    if attempt == 4:
                        raise
                    time.sleep(0.1)
        except OSError as e:
            _log(f"store_set {path}: {e}")
            try:
                os.remove(tmp)
            except OSError:
                pass
            return False, f"Couldn't save the {name} on this computer ({e.strerror or e})."
        return False, "Couldn't save it."


# --------------------------------------------------------------------------- nodes.json
def own_python() -> str:
    """The Python this app runs with (its .venv's, else this one). The host agent and the host server
    are standard library only, so this runs them on a computer that has no ComfyUI."""
    try:
        return _osbits.venv_python(APP_DIR)
    except Exception:  # noqa: BLE001 - (osbits missing)
        return sys.executable


def _find_local_python() -> str | None:
    """ComfyUI's own Python on this computer: portable builds first, then venvs."""
    home = os.path.expanduser("~")
    cands = []
    root = os.environ.get("VB_COMFY_ROOT")
    if root:
        cands += [os.path.join(root, "..", "python_embeded", "python.exe"),
                  os.path.join(root, ".venv", "Scripts", "python.exe"),
                  os.path.join(root, "venv", "Scripts", "python.exe"),
                  os.path.join(root, ".venv", "bin", "python"), os.path.join(root, "venv", "bin", "python")]
    if os.name == "nt":
        for base in (r"D:\ComfyUI_windows_portable", r"C:\ComfyUI_windows_portable",
                     r"E:\ComfyUI_windows_portable", os.path.join(home, "ComfyUI_windows_portable"),
                     os.path.join(home, "Desktop", "ComfyUI_windows_portable")):
            cands.append(os.path.join(base, "python_embeded", "python.exe"))
        for base in (r"D:\ComfyUI", r"C:\ComfyUI", os.path.join(home, "ComfyUI")):
            cands += [os.path.join(base, ".venv", "Scripts", "python.exe"),
                      os.path.join(base, "venv", "Scripts", "python.exe")]
    else:
        # (macOS / Linux: a git checkout in the home folder, comfy-cli's ~/comfy/ComfyUI, the ComfyUI
        # desktop app's ~/Documents/ComfyUI)
        for base in (os.path.join(home, "ComfyUI"), os.path.join(home, "comfy", "ComfyUI"),
                     os.path.join(home, "Documents", "ComfyUI"), os.path.join(home, "Desktop", "ComfyUI")):
            cands += [os.path.join(base, ".venv", "bin", "python"), os.path.join(base, "venv", "bin", "python")]
    for c in cands:
        if os.path.isfile(c):
            return os.path.normpath(c)
    return None


def _ssh_alias(alias: str) -> dict:
    """host/user/key/port for an alias in config.SSH_HOSTS (the same place suite._mac() reads)."""
    try:
        import config
        return dict((config.SSH_HOSTS or {}).get(alias) or {})
    except Exception:  # noqa: BLE001 - config needs .env; missing is fine
        return {}


# A node with "ssh_alias" takes these from config.SSH_HOSTS[alias] (MAC_SSH_* in .env)
# on every load, so Chat-Bot and the Suite always reach the Mac the same way.
# To make nodes.json win for some of them, list them: "override": ["host"] (or true).
_ALIAS_FIELDS = ("host", "user", "key_path", "port")


def default_nodes() -> list:
    """The first nodes.json: this computer, plus an ssh Mac only when .env names one (MAC_SSH_HOST) -
    a fresh copy on anyone else's computer starts with just "This computer" and the hosts it pairs
    with on the network. (An existing nodes.json is never changed by this.)"""
    mac = [{"id": "mac", "label": os.environ.get("MAC_SSH_LABEL") or "Mac Studio", "kind": "ssh",
            "ssh_alias": "mac-studio", "python": "~/ComfyUI/.venv/bin/python", "agent_dir": "~/ai-host/node",
            "device": None, "tunnel_base": 18188}] if (_ssh_alias("mac-studio").get("host") or "").strip() else []
    return mac + [
        {"id": "pc", "label": "This computer", "kind": "local",
         "python": _find_local_python(), "agent_dir": NODE_DIR, "home": None, "device": None},
    ]


class _FileBusy(OSError):
    """nodes.json is there but couldn't be read just now (another program has it open)."""


def _read_file():
    """nodes.json's contents, or None when there is none (or it is broken: then it is moved
    aside to nodes.json.bad). Raises _FileBusy when the file is there but can't be read even
    after about a second of trying (Windows: another program is swapping it in), so a caller
    never takes "couldn't read it" for "there is none" and writes the defaults over it."""
    last = None
    for _ in range(12):
        try:
            with open(NODES_FILE, encoding="utf-8") as f:
                data = json.load(f)
        except FileNotFoundError:
            return None
        except ValueError as e:                  # not JSON (or not UTF-8): broken
            problem = e
        except OSError as e:                     # there, but not readable this moment
            last = e
            time.sleep(0.1)
            continue
        else:
            nodes = data.get("nodes") if isinstance(data, dict) else None
            if isinstance(nodes, list) and all(isinstance(n, dict) and n.get("id") for n in nodes):
                return data
            problem = "no node list"
        # Keep a broken file for the user to look at, then start over with defaults.
        _log(f"nodes.json unreadable ({problem}); moved aside")
        try:
            os.replace(NODES_FILE, NODES_FILE + ".bad")
        except OSError:
            pass
        return None
    _log(f"nodes.json couldn't be read just now: {last}")
    raise _FileBusy(f"nodes.json couldn't be read ({last})")


def _write_file(data: dict) -> None:
    """Replace nodes.json in one step. Every writer has its own temp file (the AI Suite and
    Chat-Bot may save at the same moment), and the swap is tried again for a second
    while Windows says the file is in use (another program is reading it)."""
    tmp = f"{NODES_FILE}.{os.getpid()}-{threading.get_ident()}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
        for attempt in range(10):
            try:
                os.replace(tmp, NODES_FILE)
                return
            except PermissionError:
                if attempt == 9:
                    raise
                time.sleep(0.1)
    except BaseException:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


def _os_lock(path: str, wait: float):
    """An exclusive OS lock on `path` (made if missing): the open file, or None when another
    program still held it after `wait` seconds. The OS drops it if its holder dies, so it is
    never left stale."""
    try:
        fh = open(path, "a+b")
    except OSError as e:
        _log(f"nodes.json lock {path}: {e}")
        return None
    deadline = time.time() + wait
    while True:
        try:
            if os.name == "nt":
                import msvcrt
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return fh
        except OSError:
            if time.time() >= deadline:
                _log(f"nodes.json lock still held by another program after {wait:.0f} s; going on without it")
                fh.close()
                return None
            time.sleep(0.05)


def _os_unlock(fh) -> None:
    try:
        if os.name == "nt":
            import msvcrt
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    except OSError:
        pass
    finally:
        fh.close()


@contextlib.contextmanager
def _nodes_file_locked(wait: float = 5.0):
    """Hold nodes.json for a read-modify-write: against this process's other threads and
    against the other programs that change it (the AI Suite and Chat-Bot), so neither
    saves over a change the other just made (a newly paired host, the switcher's choice)."""
    global _os_lock_depth
    with _file_lock:
        fh = _os_lock(NODES_FILE + ".lock", wait) if _os_lock_depth == 0 else None
        _os_lock_depth += 1
        try:
            yield
        finally:
            _os_lock_depth -= 1
            if fh is not None:
                _os_unlock(fh)


def save_node_field(node_id: str, key: str, value) -> bool:
    """Change one field of one node in nodes.json, keeping everything else as it is.
    False when it couldn't be saved (logged)."""
    with _nodes_file_locked():
        try:
            data = _read_file() or {"nodes": default_nodes()}
        except _FileBusy:
            return False
        for n in data["nodes"]:
            if n.get("id") == node_id:
                n[key] = value
        try:
            _write_file(data)
            return True
        except OSError as e:
            _log(f"couldn't save nodes.json: {e}")
            return False


def _complete(cfg: dict) -> dict:
    """Fill what the file leaves out (or what went stale) without writing it back."""
    cfg = dict(cfg)
    if cfg.get("kind") == "ssh" and cfg.get("ssh_alias"):
        alias = _ssh_alias(cfg["ssh_alias"])
        keep = cfg.get("override")
        keep = (set(_ALIAS_FIELDS) if keep is True
                else {str(k) for k in keep} if isinstance(keep, (list, tuple)) else set())
        for k in _ALIAS_FIELDS:
            # .env wins over what nodes.json holds (older files hold a copy made on
            # first run), unless nodes.json says to keep its own value.
            if alias.get(k) and (k not in keep or not cfg.get(k)):
                cfg[k] = alias[k]
    if cfg.get("kind", "local") == "local":
        if not cfg.get("python") or not os.path.isfile(cfg["python"]):
            cfg["python"] = _find_local_python() or cfg.get("python")
        ad = cfg.get("agent_dir")
        if not ad or not os.path.isfile(os.path.join(ad, "agent.py")):
            cfg["agent_dir"] = NODE_DIR          # the app folder moved: use this install's copy
    return cfg


_NODES = None
_NODES_FROM_DEFAULTS = False        # built while nodes.json was busy: sync_nodes() takes its saved fields
_nodes_lock = threading.Lock()


def load_nodes(reload: bool = False) -> dict:
    """{node id: Node}. Creates nodes.json with defaults on first use. The same
    Node objects are returned on every call (engines live on them) unless reload."""
    global _NODES, _NODES_FROM_DEFAULTS
    with _nodes_lock:
        if _NODES is not None and not reload:
            return _NODES
        busy = False
        with _nodes_file_locked():
            try:
                data = _read_file()
            except _FileBusy:
                # Just for now, without writing anything: sync_nodes() adds the paired hosts
                # once the file can be read again.
                data = {"nodes": default_nodes()}
                busy = True
            if data is None:
                data = {"nodes": default_nodes()}
                try:
                    _write_file(data)
                except OSError as e:
                    _log(f"couldn't create nodes.json: {e}")
        nodes = {}
        for cfg in data["nodes"]:
            try:
                n = Node(_complete(cfg))
                nodes[n.id] = n
            except Exception as e:  # noqa: BLE001 - one bad entry shouldn't hide the rest
                _log(f"node {cfg.get('id')!r} skipped: {e}")
        _NODES = nodes
        _NODES_FROM_DEFAULTS = busy
        return nodes


def _busy(node) -> bool:
    return any(e.state != "stopped" or e.started_here for e in node.engine_objects() + node.llm_objects())


def sync_nodes() -> dict:
    """Bring this process's nodes in step with nodes.json, which another process (the AI Suite
    or Chat-Bot) may have changed: hosts paired there are added, re-paired or renamed ones
    take their new address/key/name, removed ones are dropped (unless an engine of theirs is in
    use here). The same Node objects are kept, so engines aren't lost. Returns {id: Node}."""
    global _NODES_FROM_DEFAULTS
    nodes = load_nodes()
    with _file_lock:
        try:
            data = _read_file()
        except _FileBusy:
            data = None                          # can't tell right now: keep what we have
    if data is None:
        return nodes
    with _nodes_lock:
        # Built from the defaults while nodes.json was busy: take this computer's and the ssh
        # hosts' saved choices (card, sharing) now that it can be read.
        from_defaults, _NODES_FROM_DEFAULTS = _NODES_FROM_DEFAULTS and nodes is _NODES, False
        seen = set()
        for cfg in data["nodes"]:
            nid = cfg.get("id")
            seen.add(nid)
            n = nodes.get(nid)
            try:
                full = _complete(cfg)
                if n is None:
                    nodes[nid] = Node(full)
                elif n.kind == full.get("kind", "local") and n.kind == "http" and any(
                        n.cfg.get(k) != full.get(k) for k in ("url", "token", "label", "host_id")):
                    n._update(full)
                elif from_defaults and n.kind != "http" and n.kind == full.get("kind", "local"):
                    n.cfg, n._device = full, full.get("device") or None
            except Exception as e:  # noqa: BLE001
                _log(f"node {nid!r} not refreshed: {e}")
        for nid in [i for i in nodes if i not in seen]:
            if not _busy(nodes[nid]):
                nodes.pop(nid, None)
    return nodes


# --------------------------------------------------------------------------- the target
def _default_selected(ids) -> str | None:
    """No choice saved yet: the Mac (where AI ran before there was a choice), else this computer."""
    ids = list(ids)
    for nid in ("mac", "pc"):
        if nid in ids:
            return nid
    return ids[0] if ids else None


def selected_id() -> str | None:
    """The id of the target the whole Suite works on (re-read from nodes.json every time:
    the hub and Chat-Bot share it)."""
    global _last_selected
    nodes = sync_nodes()
    with _file_lock:
        try:
            _last_selected = (_read_file() or {}).get("selected")
        except _FileBusy:
            pass                                 # can't tell right now: the last known choice
        sid = _last_selected
    return sid if sid in nodes else _default_selected(nodes)


def get_selected() -> Node | None:
    """The Node the whole Suite works on: the hub switcher's choice (nodes.json "selected")."""
    sid = selected_id()
    return load_nodes().get(sid) if sid else None


def set_selected(node_id: str) -> Node | None:
    """Make node_id the Suite-wide target (saved in nodes.json). None if there's no such host."""
    global _last_selected
    nodes = sync_nodes()
    if node_id not in nodes:
        return None
    with _nodes_file_locked():
        try:
            data = _read_file() or {"nodes": default_nodes()}
        except _FileBusy:
            return nodes[node_id]                # logged; the choice isn't saved this time
        if data.get("selected") != node_id:
            data["selected"] = node_id
            try:
                _write_file(data)
            except OSError as e:
                _log(f"couldn't save nodes.json: {e}")
                return nodes[node_id]
        _last_selected = node_id
    return nodes[node_id]


# --------------------------------------------------------------------------- LAN hosts
def _own_host_id() -> str | None:
    """This computer's own host id (its host.py identity), so discovery doesn't list it."""
    try:
        with open(os.path.join(os.path.expanduser("~"), "ai-host", "host.json"), encoding="utf-8") as f:
            return (json.load(f) or {}).get("host_id")
    except (OSError, ValueError, AttributeError):
        return None


def _local_ipv4s() -> list:
    """This computer's private IPv4 addresses (one per network it is on)."""
    ips = set()
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ips.add(info[4][0])
    except OSError:
        pass
    try:                                   # the address of the default route (no packet is sent)
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(("192.0.2.1", 9))
            ips.add(s.getsockname()[0])
        finally:
            s.close()
    except OSError:
        pass
    return sorted(ip for ip in ips if _ip_private(ip) and not ip.startswith("127."))


def discover(timeout: float = 1.5, port: int = DISCOVERY_PORT, loopback: bool = False) -> list:
    """Ask the LAN for AI hosts: UDP "AIHOST-DISCOVER 1" to 255.255.255.255 and each local
    subnet's broadcast (sent from each of this computer's addresses, so every network card
    is asked). loopback=True also asks this computer (127.0.0.1). One question, answers
    gathered for `timeout` seconds — nothing keeps listening afterwards.

    -> [{name, url, host_id, os, address, paired: <node id or None>}] sorted by name.
    This computer's own host isn't listed."""
    socks, sends = [], []

    def sock(bind_ip):
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            if os.name == "nt" and hasattr(socket, "SIO_UDP_CONNRESET"):
                try:      # don't turn a "port unreachable" reply into an error on the next read
                    s.ioctl(socket.SIO_UDP_CONNRESET, False)
                except (OSError, ValueError):
                    pass
            s.bind((bind_ip, 0))
            s.setblocking(False)
        except OSError:
            s.close()
            raise
        socks.append(s)
        return s

    try:
        for ip in _local_ipv4s():
            try:
                s = sock(ip)
            except OSError:
                continue
            sends += [(s, "255.255.255.255"), (s, ".".join(ip.split(".")[:3] + ["255"]))]
        if not socks:
            try:
                sends.append((sock("0.0.0.0"), "255.255.255.255"))
            except OSError:
                pass
        if loopback:
            try:
                sends.append((sock("127.0.0.1"), "127.0.0.1"))
            except OSError:
                pass
        found: dict = {}
        own = _own_host_id()
        deadline = time.time() + max(0.2, float(timeout))
        resend = time.time() + min(0.5, float(timeout) / 3)
        for s, dst in sends:
            try:
                s.sendto(DISCOVER_MSG, (dst, int(port)))
            except OSError:
                pass
        while socks:
            left = deadline - time.time()
            if left <= 0:
                break
            if resend and time.time() >= resend:      # UDP can drop one: ask once more
                resend = 0
                for s, dst in sends:
                    try:
                        s.sendto(DISCOVER_MSG, (dst, int(port)))
                    except OSError:
                        pass
            try:
                ready, _, _ = select.select(socks, [], [], min(left, 0.25))
            except (OSError, ValueError):
                break
            for s in ready:
                try:
                    data, addr = s.recvfrom(4096)
                except OSError:
                    continue
                ip = str(addr[0])
                if not _ip_private(ip):
                    continue
                try:
                    obj = json.loads(data.decode("utf-8"))
                except (ValueError, UnicodeDecodeError):
                    continue
                if not isinstance(obj, dict) or obj.get("app") != "ai-host" or not obj.get("host_id"):
                    continue
                hid = str(obj["host_id"])
                if hid == own or (hid in found and not found[hid]["address"].startswith("127.")):
                    continue
                try:
                    hport = int(obj.get("port") or HOST_PORT)
                except (TypeError, ValueError):
                    hport = HOST_PORT
                name = re.sub(r"[\x00-\x1f\x7f]", "", str(obj.get("name") or ip))[:60] or ip
                found[hid] = {"name": name, "url": f"http://{ip}:{hport}", "host_id": hid,
                              "os": str(obj.get("os") or ""), "address": ip}
    finally:
        for s in socks:
            try:
                s.close()
            except OSError:
                pass
    paired = {}
    with _file_lock:
        try:
            data = _read_file()
        except _FileBusy:
            data = None
    for n in (data or {}).get("nodes") or []:
        if n.get("kind") == "http" and n.get("host_id"):
            paired[str(n["host_id"])] = n.get("id")
    rows = list(found.values())
    for r in rows:
        r["paired"] = paired.get(r["host_id"])
    return sorted(rows, key=lambda r: (r["name"].lower(), r["address"]))


def _clean_label(text, fallback: str) -> str:
    s = re.sub(r"[\x00-\x1f\x7f]", "", str(text or "")).strip()[:60]
    return s or fallback


def _pair_by_ip(base: str, where: str, hello: dict):
    """pair(): the host refused the name it was asked by (421, its guard against web pages
    reaching it through DNS tricks). Ask it again by the private IPv4 address that name stands
    for. -> (base, transport, hello). HostError with a plain "use its IP address" otherwise."""
    plain = HostError(f"The host at {where} only answers when it's asked by its IP address. "
                      "Type the host's IP address instead (for example 192.168.1.20).")
    if _ip_private(where) is not None:           # already an address: nothing else to try
        _log(f"pair: {where} refused its own address (421): {hello.get('error')}")
        raise plain
    try:
        ip = socket.gethostbyname(where)
    except (OSError, UnicodeError):
        raise plain from None
    if not _ip_private(ip):
        raise plain
    try:
        new_base = normalize_host_url(f"{ip}:{urllib.parse.urlsplit(base).port or HOST_PORT}")
    except ValueError:
        raise plain from None
    t = HttpTransport(new_base, None, label=f"the host at {where}")
    h = t.hello()
    if h.get("status") == 421 or (h.get("error") and h.get("status") is None):
        raise plain
    _log(f"pair: {where} is only answered by its address; using {new_base}")
    return new_base, t, h


def _check_nodes_writable() -> None:
    """pair(): HostError now, before the single-use code is spent, when this computer couldn't
    save the key it buys (nodes.json in use, read-only, or its folder read-only)."""
    with _file_lock:
        try:
            _read_file()
        except _FileBusy:
            raise HostError("This computer's list of hosts (nodes.json) is in use by another program right "
                            "now. Give it a minute, then try again.") from None
    probe = f"{NODES_FILE}.{os.getpid()}-{threading.get_ident()}.tmp"
    try:
        if os.path.exists(NODES_FILE) and not os.access(NODES_FILE, os.W_OK):
            raise PermissionError("nodes.json is read-only")
        with open(probe, "w", encoding="utf-8"):
            pass
        os.remove(probe)
    except OSError as e:
        _log(f"pair: can't save nodes.json: {e}")
        raise HostError("This computer can't save its list of hosts (nodes.json). Check that the AI Suite "
                        "folder isn't read-only, then try again.") from None


def pair(url: str, code: str, client_name: str | None = None) -> Node:
    """Pair this computer with the LAN host at `url` using the 6-digit code its owner made
    (Host settings › Clients). Saves the host to nodes.json (a host paired before is updated,
    not added twice) and returns its Node. A name the host refuses (a router's "pc.lan") is
    tried again by its IP address, and that address is saved. Raises HostError with a plain
    message."""
    try:
        base = normalize_host_url(url)
    except ValueError as e:
        raise HostError(str(e)) from None
    digits = re.sub(r"[\s-]", "", str(code or ""))
    if not re.fullmatch(r"[0-9]{6}", digits):
        raise HostError("The code is the 6 digits shown in the host's settings (Clients › Pair a computer).")
    where = urllib.parse.urlsplit(base).hostname or base
    t = HttpTransport(base, None, label=f"the host at {where}")
    hello = t.hello()
    if hello.get("status") == 421:
        # The host only answers requests addressed to its IP address (or localhost / its .local
        # name / its own name): a router's name for it (pc.lan, pc.home) is refused. Ask it again
        # by the address that name stands for; that address is what gets saved.
        base, t, hello = _pair_by_ip(base, where, hello)
    if hello.get("error"):
        if hello.get("status") is None:          # nothing answered at all
            raise HostError(f"Couldn't reach a host at {where}. Check the address, and that the host is "
                            "switched on and shared on the network.")
        raise HostError(str(hello["error"]))
    if hello.get("app") != "ai-host" or not hello.get("host_id"):
        raise HostError(f"Something answered at {where}, but it isn't an AI host.")
    # The code can be used only once: make sure the key it buys can be saved here before using it.
    _check_nodes_writable()
    name = _clean_label(client_name or socket.gethostname(), "A computer")
    r = t.call("POST", "/v1/pair", {"code": digits, "client_name": name}, timeout=20, auth=False)
    if r.get("error"):
        raise HostError(str(r["error"]))
    token = r.get("token")
    if not token or not isinstance(token, str):
        raise HostError(f"{where} didn't hand out a key. Try again with a new code.")
    # The key this computer saw on the connection must be the one the host says it has.
    if not t.pin or (r.get("tls_pin") and r.get("tls_pin") != t.pin):
        _log(f"pair: {where}'s key check failed (seen {t.pin}, host says {r.get('tls_pin')})")
        raise HostError(f"The connection to {where} wasn't the host's own encrypted one, so this computer "
                        "didn't pair with it. Try again; if it keeps happening, something on the network may "
                        "be getting in between.")
    host_id = str(r.get("host_id") or hello.get("host_id"))
    label = _clean_label(r.get("name") or hello.get("name"), where)
    cfg = {"label": label, "kind": "http", "url": base, "token": token, "host_id": host_id,
           "role": "owner" if r.get("role") == "admin" else (r.get("role") or "user"),
           "client_id": r.get("client_id"), "os": str(hello.get("os") or ""), "device": None,
           "tls_pin": t.pin}
    with _nodes_file_locked():
        data = None
        for attempt in range(4):                 # the code is spent: try harder than usual to save
            try:
                data = _read_file() or {"nodes": default_nodes()}
                break
            except _FileBusy:
                time.sleep(0.5)
        if data is None:
            raise HostError("Paired, but this computer couldn't save it (nodes.json is in use by another "
                            "program). Make a new code on the host and add it again.")
        entry = next((n for n in data["nodes"] if n.get("kind") == "http" and n.get("host_id") == host_id), None)
        ids = {n.get("id") for n in data["nodes"]}
        labels = {n.get("label") for n in data["nodes"] if n is not entry}
        if cfg["label"] in labels:
            cfg["label"] = _clean_label(f"{label} · {where}", label)
        if entry is not None:
            cfg["device"] = entry.get("device")
            entry.update(cfg)
            cfg = entry
        else:
            nid = "h-" + re.sub(r"[^0-9a-f]", "", host_id.lower())[:8]
            while not nid[2:] or nid in ids:
                nid = "h-" + uuid.uuid4().hex[:8]
            cfg = dict(cfg, id=nid)
            data["nodes"].append(cfg)
        try:
            _write_file(data)
        except OSError as e:
            _log(f"couldn't save nodes.json after pairing: {e}")
            raise HostError("Paired, but this computer couldn't save it (nodes.json). "
                            "Check the AI Suite folder isn't read-only.") from None
    _log(f"paired with {base} as {cfg['id']} ({cfg['label']}), security code {tlsconn.short_code(t.pin)}")
    nodes = sync_nodes()
    return nodes[cfg["id"]]


def forget(node_id: str) -> bool:
    """Remove a paired LAN host from this computer's list (nodes.json). This computer and
    ssh hosts can't be removed this way. If it was the target, the default target is used."""
    nodes = load_nodes()
    n = nodes.get(node_id)
    with _nodes_file_locked():
        try:
            data = _read_file()
        except _FileBusy:
            return False
        if data is None:
            return False
        entry = next((x for x in data["nodes"] if x.get("id") == node_id), None)
        if entry is None or entry.get("kind") != "http":
            return False
        data["nodes"].remove(entry)
        if data.get("selected") == node_id:
            data.pop("selected", None)
        try:
            _write_file(data)
        except OSError as e:
            _log(f"couldn't save nodes.json: {e}")
            return False
    with _nodes_lock:
        if n is not None and nodes.get(node_id) is n:
            nodes.pop(node_id, None)
    _log(f"forgot host {node_id}")
    return True


def chat_usable(d: dict) -> bool:
    """Can the host's chat engine (Ollama) use this card? Hosts from before chat engines only
    say "usable" (ComfyUI's answer), which then stands for both."""
    return bool(d.get("llm_usable")) if "llm_usable" in d else bool(d.get("usable"))


def summarize_cards(view: dict) -> str:
    """One line for a host's configured cards, from Node.devices(): "RTX 4050 → images + chat ·
    RTX 5070 Ti → not shared". '' when nothing is known."""
    if not view or view.get("error"):
        return ""
    parts = []
    recs = [d for d in view.get("all_gpus") or [] if d.get("vendor") != "cpu" and d.get("id") != "cpu"]
    if not recs:
        recs = list(view.get("all_gpus") or [])
    for d in recs:
        name = d.get("short") or short_gpu_name(d.get("name")) or d.get("id") or "?"
        # Images run on ComfyUI's PyTorch ("usable"), chat on Ollama ("llm_usable"): a card can
        # do one and not the other. A role the card can't do isn't listed.
        img, chat = bool(d.get("usable")), chat_usable(d)
        roles = [{"image": "images", "llm": "chat"}.get(a, a) for a in d.get("assigned") or []
                 if (a != "image" or img) and (a != "llm" or chat)]
        if not (img or chat):
            what = "can't run AI"
        elif roles:
            what = " + ".join(roles)
        else:
            what = "not shared"
        parts.append(f"{name} → {what}")
    return " · ".join(parts)
