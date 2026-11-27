"""Troubleshooter: step-by-step checks from "is this PC online" to "does a model
actually answer", stopping at the first failure with a plain-English diagnosis
and, where it can be automated, a fix. The steps depend on the host Bootleg
Claude runs on (host_link):

This computer (local):
  1 ollama_installed  the Ollama program is on this computer
  2 chat_card         the host settings give chat a working graphics card
  3 engine            the private chat engine starts on that card
  4 models / 5 reply  as below
A host on the network (http):
  1 hello      the host answers on the network
  2 key        it accepts this computer's key (still paired)
  3 host_ollama its chat models are running (/ollama/api/version)
  4 models / 5 reply  as below
The Mac over ssh (the original ten):
  1 network    this PC has a network connection
  2 resolve    the Mac's name (MAC_SSH_HOST) resolves to an address
  3 ping       the Mac answers ping (a Mac in stealth mode ignores ping but
               still answers SSH: then it's a warning and we continue)
  4 ssh_port   the Mac's SSH port accepts connections
  5 ssh_login  the app's key logs in (BatchMode, never prompts)
  6 ollama     Ollama answers on the Mac itself
  7 tunnel     the PC->Mac tunnel reaches Ollama (localhost:TUNNEL_LOCAL_PORT)
  8 models     models are installed (and the active one is among them)
  9 reply      the active model answers a tiny test message
 10 health     Mac memory / disk / Ollama version (warnings only)

run() yields one dict per step: {id, title, state: running|ok|warn|fail|skip,
detail, fix: {label, action}|None, ms}. Fix actions are carried out by the GUI
(restart_tunnel, start_engine go through host_link); start_ollama is done here.
"""
from __future__ import annotations

import json
import os
import re
import socket
import subprocess
import time
import urllib.error
import urllib.request

import config
import host_link
import model_registry

_NO_WINDOW = {"creationflags": 0x08000000} if os.name == "nt" else {}

STEPS_LOCAL = [
    ("ollama_installed", "Ollama is installed on this computer"),
    ("chat_card", "A graphics card is set up for chat"),
    ("engine", "The chat engine starts"),
    ("models", "Models are installed"),
    ("reply", "A model answers a test message"),
]
STEPS_HTTP = [
    ("hello", "The host answers on the network"),
    ("key", "The host accepts this computer's key"),
    ("host_ollama", "Chat models are running on the host"),
    ("models", "Models are installed"),
    ("reply", "A model answers a test message"),
]
STEPS = [
    ("network", "This PC is on a network"),
    ("resolve", "Find the Mac on the network"),
    ("ping", "Ping the Mac"),
    ("ssh_port", "Mac's SSH port is open"),
    ("ssh_login", "Log in to the Mac with the app's key"),
    ("ollama", "Ollama is running on the Mac"),
    ("tunnel", "Tunnel from this PC to Ollama"),
    ("models", "Models are installed"),
    ("reply", "A model answers a test message"),
    ("health", "Mac health: memory, disk, Ollama version"),
]


class StepFailed(Exception):
    def __init__(self, detail: str, fix: dict | None = None):
        super().__init__(detail)
        self.detail, self.fix = detail, fix


class Warn(Exception):
    def __init__(self, detail: str):
        super().__init__(detail)
        self.detail = detail


def _mac() -> dict:
    return (config.SSH_HOSTS or {}).get("mac-studio", {})


def _tunnel_port() -> int:
    n = host_link.current()
    if n is not None and n.kind == "ssh":
        return n.ollama_tunnel_port()
    t = host_link.tunnel()
    if t is not None:
        return int(t.local_port)
    return int(getattr(config, "TUNNEL_LOCAL_PORT", 11435) or 11435)


def _base() -> str:
    """The target's Ollama (the tunnel's local end for the Mac)."""
    return host_link.ollama_base() or f"http://127.0.0.1:{_tunnel_port()}"


def ssh(command: str, timeout: float = 15.0):
    mac = _mac()
    cmd = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=6",
           "-o", "StrictHostKeyChecking=accept-new", "-p", str(mac.get("port") or 22)]
    key = os.path.expanduser(mac.get("key_path") or "")
    if key and os.path.isfile(key):
        cmd += ["-i", key]
    cmd += [f"{mac.get('user')}@{mac.get('host')}" if mac.get("user") else mac.get("host", ""),
            command]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout,
                           stdin=subprocess.DEVNULL, **_NO_WINDOW)
        return r.returncode, r.stdout, r.stderr
    except subprocess.TimeoutExpired:
        return 124, "", "timed out"
    except OSError as e:
        return 127, "", str(e)


_DIRECT = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _http_json(url: str, payload=None, timeout: float = 5.0):
    data = json.dumps(payload).encode() if payload is not None else None
    headers = {"Content-Type": "application/json"}
    headers.update(host_link.ollama_headers())
    req = urllib.request.Request(url, data=data, method="POST" if data else "GET", headers=headers)
    with _DIRECT.open(req, timeout=timeout) as r:
        return json.loads(r.read().decode() or "{}")


class Diagnostics:
    def __init__(self, active_model: str | None = None, node=None, num_ctx: int | None = None):
        self.active_model = active_model
        # The window chat uses for this model: the test reply asks for the same one, so it
        # never reloads a model chat already loaded (a different num_ctx means a reload).
        self.num_ctx = num_ctx
        self.node = node if node is not None else host_link.current()
        self.ip: str | None = None
        self.ping_failed = False
        self.where = host_link.where(self.node)

    @property
    def steps(self) -> list:
        k = getattr(self.node, "kind", "ssh")
        return STEPS_LOCAL if k == "local" else STEPS_HTTP if k == "http" else STEPS

    # --- this computer ------------------------------------------------------ #
    def ollama_installed(self):
        if not host_link.ollama_installed():
            raise StepFailed("Ollama isn't installed on this computer, so it can't run chat models here. "
                             "Get it from ollama.com (the installer is free), then run this again — or "
                             "switch to another host with \"Running on\" at the top.")
        disk = host_link.local_models()
        n = len(disk or {})
        return f"Found Ollama · {n} model{'s' if n != 1 else ''} in its folder"

    def chat_card(self):
        info = host_link.card_info(refresh=True)
        if info.get("error"):
            raise StepFailed(info["error"])
        if not info.get("card"):
            raise StepFailed("No graphics card on this computer is set up for chat. Open the AI Suite → "
                             "Host settings and switch on \"Chat (LLM)\" for a card (for example the RTX 4050).")
        return info.get("text") or info["card"]

    def engine(self):
        ok, msg = host_link.ensure_llm()
        if not ok:
            raise StepFailed(msg, fix={"label": "Try starting it again", "action": "start_engine"})
        e = self.node.llm() if self.node is not None else None
        card = getattr(e, "device_name", "") or host_link.engine_card() or "its card"
        ver = getattr(e, "version", None)
        note = getattr(e, "note", None)
        return f"Running on {card}" + (f" · Ollama {ver}" if ver else "") + (
            " · stops when Bootleg Claude closes") + (f" · {note}" if note else "")

    # --- a host on the network ---------------------------------------------- #
    def hello(self):
        tr = getattr(self.node, "transport", None)
        ans = tr.hello() if tr is not None else {"error": "no host"}
        if not isinstance(ans, dict) or ans.get("error"):
            raise StepFailed(f"{self.node.label} doesn't answer at {getattr(tr, 'url', '?')}. It may be off "
                             "or asleep, its AI Suite may be closed, or it isn't sharing on the network.")
        return f"{ans.get('name') or self.node.label} answered ({ans.get('os') or 'host'})"

    def key(self):
        m = self.node.me(refresh=True)
        if m.get("error"):
            raise StepFailed(str(m["error"]))
        return "Paired as the owner" if self.node.role == "owner" else "Paired (chat only; the owner manages models)"

    def host_ollama(self):
        ok, msg = host_link.ensure_llm()
        if not ok:
            raise StepFailed(msg)
        try:
            v = _http_json(f"{_base()}/api/version", timeout=6).get("version")
        except (urllib.error.URLError, OSError, ValueError) as e:
            raise StepFailed(f"{self.node.label} answered, but its chat models didn't "
                             f"({getattr(e, 'reason', e)}).")
        return f"Ollama {v} on {self.node.label}"

    # --- steps ------------------------------------------------------------ #
    def network(self):
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.connect(("192.0.2.1", 9))           # no packet is sent for UDP connect
            ip = s.getsockname()[0]
            s.close()
        except OSError as e:
            raise StepFailed(f"This PC has no network connection ({e}). Check Wi-Fi.")
        if ip.startswith(("127.", "169.254.")):
            raise StepFailed(f"This PC only has a self-assigned address ({ip}): Wi-Fi is "
                             "connected but didn't get an address from the router. "
                             "Reconnect to Wi-Fi.")
        return f"This PC is at {ip}"

    def resolve(self):
        host = _mac().get("host")
        if not host:
            raise StepFailed("No Mac is configured: set MAC_SSH_HOST in gemini-agent\\.env.")
        try:
            self.ip = socket.getaddrinfo(host, 22, socket.AF_INET)[0][4][0]
        except OSError:
            raise StepFailed(
                f"Couldn't find '{host}' on the network. The Mac is asleep or off, on a "
                "different network, or .local names (Bonjour) are being blocked. Wake the "
                "Mac; if it's awake, put its IP address in MAC_SSH_HOST instead.")
        return f"{host} → {self.ip}"

    def ping(self):
        flag = "-n" if os.name == "nt" else "-c"
        rc, out = 1, ""
        try:
            r = subprocess.run(["ping", flag, "2", "-w", "1500", self.ip], capture_output=True,
                               text=True, timeout=10, **_NO_WINDOW)
            rc, out = r.returncode, r.stdout
        except (subprocess.TimeoutExpired, OSError) as e:
            out = str(e)
        m = re.search(r"time[=<]\s*(\d+)\s*ms", out)
        if rc == 0 and "TTL=" in out.upper():
            return f"Replies in {m.group(1) if m else '?'} ms"
        self.ping_failed = True
        # A Mac with stealth mode on never answers ping; SSH tells us if it's up.
        try:
            socket.create_connection((self.ip, int(_mac().get("port") or 22)), timeout=3).close()
        except OSError:
            raise StepFailed(
                f"The Mac ({self.ip}) doesn't answer at all: it's asleep, shut down, or "
                "off the network. Wake it (press a key on its keyboard) and run this again.")
        raise Warn("The Mac ignores ping (stealth mode) but its SSH port answers, so it's on. "
                   "Continuing.")

    def ssh_port(self):
        port = int(_mac().get("port") or 22)
        t = time.time()
        try:
            socket.create_connection((self.ip, port), timeout=4).close()
        except OSError as e:
            raise StepFailed(
                f"The Mac is on, but port {port} (SSH) refused or timed out ({e}). Turn on "
                "System Settings → General → Sharing → Remote Login on the Mac.")
        return f"Port {port} open ({int((time.time() - t) * 1000)} ms)"

    def ssh_login(self):
        code, out, err = ssh("echo OK; sw_vers -productVersion; uptime", timeout=20)
        if code == 0 and out.startswith("OK"):
            lines = out.splitlines()
            up = re.search(r"up\s+(.+?),\s+\d+\s+user", lines[-1] if lines else "")
            return f"Logged in · macOS {lines[1] if len(lines) > 1 else '?'}" + (
                f" · up {up.group(1)}" if up else "")
        low = (err or "").lower()
        if "permission denied" in low or "publickey" in low:
            raise StepFailed("The Mac rejected the app's SSH key (MAC_SSH_KEY). Its public key "
                             "isn't in ~/.ssh/authorized_keys on the Mac any more.")
        if "host key" in low:
            raise StepFailed("The Mac's identity changed (host key mismatch). If the Mac was "
                             "reinstalled, remove its old line from ~/.ssh/known_hosts on this PC.")
        raise StepFailed(f"SSH login failed: {(err or out or 'no output').strip()[:200]}")

    def ollama(self):
        code, out, _ = ssh("curl -s -m 4 localhost:11434/api/version", timeout=15)
        try:
            v = json.loads(out).get("version")
        except ValueError:
            v = None
        if v:
            return f"Ollama {v} is running"
        raise StepFailed(
            "Ollama isn't running on the Mac. If the Mac restarted it may be sitting at the "
            "login screen (no auto-login), so the Ollama app never opened.",
            fix={"label": "Start Ollama on the Mac", "action": "start_ollama"})

    def tunnel(self):
        port = _tunnel_port()
        try:
            v = _http_json(f"{_base()}/api/version", timeout=4).get("version")
            return f"localhost:{port} → Mac Ollama {v}"
        except (urllib.error.URLError, OSError, ValueError) as e:
            raise StepFailed(
                f"Ollama works on the Mac, but the tunnel from this PC (localhost:{port}) "
                f"doesn't reach it ({getattr(e, 'reason', e)}). The app's SSH tunnel dropped.",
                fix={"label": "Restart the tunnel", "action": "restart_tunnel"})

    def models(self):
        tags = _http_json(f"{_base()}/api/tags", timeout=6).get("models") or []
        names = [m.get("name") for m in tags]
        if not names:
            raise StepFailed(f"Ollama is up on {self.where} but has no models. Use Settings → Discover "
                             "to get one.")
        detail = f"{len(names)} models installed"
        if self.active_model and not any(
                n == self.active_model or n.split(":")[0] == self.active_model or
                n == f"{self.active_model}:latest" for n in names):
            raise Warn(detail + f", but the selected model '{self.active_model}' isn't one of "
                       "them — pick another in the model menu.")
        return detail

    def reply(self):
        model = self.active_model
        if not model:
            raise Warn("No model selected, skipped the test message.")
        t = time.time()
        # A model whose template always opens a thinking block (qwen3 pulled long ago)
        # can't stop thinking: asking it not to only puts the reasoning into the answer.
        # Let it think (Ollama keeps that apart) with room to finish.
        forced = False
        try:
            show = _http_json(f"{_base()}/api/show", {"model": model}, timeout=10)
            forced = model_registry.forces_thinking(show.get("template"))
        except (urllib.error.URLError, OSError, ValueError, AttributeError):
            pass                          # the chat call below reports what's wrong
        opts = {"num_predict": 400 if forced else 12}
        if self.num_ctx:
            opts["num_ctx"] = int(self.num_ctx)
        msgs = [{"role": "user", "content": "Reply with just the word OK."}]
        try:
            d = _http_json(f"{_base()}/api/chat", {
                "model": model, "stream": False, "think": bool(forced),
                "messages": msgs, "options": opts}, timeout=240)
        except urllib.error.HTTPError as e:
            body = e.read().decode(errors="replace")
            if "think" in body.lower():   # model without a thinking switch: retry plainly
                d = _http_json(f"{_base()}/api/chat", {
                    "model": model, "stream": False, "messages": msgs,
                    "options": opts}, timeout=240)
            else:
                raise StepFailed(self._explain_error(model, body))
        except (urllib.error.URLError, OSError) as e:
            raise StepFailed(f"{model} didn't answer within 4 minutes ({getattr(e, 'reason', e)}). "
                             "It may be too big for the memory that's free; "
                             + ("check the next run's Mac health or pick a smaller model."
                                if self.where == "the Mac" else "pick a smaller model."))
        if d.get("error"):
            raise StepFailed(self._explain_error(model, d["error"]))
        load = (d.get("load_duration") or 0) / 1e9
        msg = d.get("message") or {}
        content = (msg.get("content") or "").strip()
        if content.startswith("<think>") and "</think>" not in content:
            text = "(still thinking)"     # reasoning inline and cut off: never quote it
        else:
            # Reasoning left inline sits before "</think>"; the answer comes after it.
            text = content.split("</think>")[-1].strip()[:40]
            if not text and (msg.get("thinking") or content):
                text = "(still thinking)"
        return f"{model} replied “{text}” in {time.time() - t:.1f}s" + (
            f" (loading took {load:.0f}s)" if load > 1 else "")

    def _explain_error(self, model: str, err: str) -> str:
        low = err.lower()
        if "not found" in low:
            return f"'{model}' isn't installed on {self.where}. Pick another model or download it."
        if "memory" in low or "insufficient" in low:
            w = self.where[:1].upper() + self.where[1:]
            return (f"{w} doesn't have enough free memory to load {model}. Close ComfyUI or "
                    "pick a smaller model.")
        return f"{model} failed: {err.strip()[:220]}"

    def health(self):
        code, out, _ = ssh("memory_pressure 2>/dev/null | tail -1; echo '@@'; df -g / | tail -1; "
                           "echo '@@'; curl -s -m 3 localhost:11434/api/ps", timeout=15)
        parts = out.split("@@")
        notes, warn = [], False
        m = re.search(r"(\d+)%", parts[0] if parts else "")
        if m:
            free = int(m.group(1))
            notes.append(f"{free}% memory free")
            warn |= free < 10
        disk = (parts[1].split() if len(parts) > 1 else [])
        if len(disk) >= 4 and disk[3].isdigit():
            notes.append(f"{disk[3]} GB disk free")
            warn |= int(disk[3]) < 30
        try:
            loaded = json.loads(parts[2].strip() or "{}").get("models") or []
            notes.append("loaded: " + (", ".join(
                f"{x['name']} ({x.get('size', 0) / 1e9:.0f} GB)" for x in loaded) or "nothing"))
        except (ValueError, IndexError):
            pass
        try:
            import model_updates
            v = model_updates.server_versions()
            if model_updates.version_newer(v.get("latest"), v.get("current")):
                notes.append(f"Ollama {v['current']} (update {v['latest']} available)")
        except Exception:  # noqa: BLE001
            pass
        detail = " · ".join(notes) or "no data"
        if warn:
            raise Warn(detail + " — running low; big models may fail to load.")
        return detail

    # --- runner ------------------------------------------------------------ #
    def run(self, cancel=None):
        failed = False
        for sid, title in self.steps:
            if failed or (cancel is not None and cancel.is_set()):
                yield {"id": sid, "title": title, "state": "skip", "detail": "", "fix": None, "ms": 0}
                continue
            yield {"id": sid, "title": title, "state": "running", "detail": "", "fix": None, "ms": 0}
            t = time.time()
            try:
                detail = getattr(self, sid)()
                state, fix = "ok", None
            except Warn as w:
                detail, state, fix = w.detail, "warn", None
            except StepFailed as f:
                detail, state, fix = f.detail, "fail", f.fix
                failed = True
            except Exception as e:  # noqa: BLE001 - an unexpected error is a failure too
                detail, state, fix = f"Something unexpected went wrong here: {e}", "fail", None
                failed = True
            yield {"id": sid, "title": title, "state": state, "detail": detail, "fix": fix,
                   "ms": int((time.time() - t) * 1000)}


def start_ollama() -> tuple[bool, str]:
    """Open the Ollama app on the Mac; if no one is logged in (no GUI session),
    run the server directly so the models still work."""
    code, out, err = ssh(
        "open -a Ollama 2>/dev/null || nohup /Applications/Ollama.app/Contents/Resources/ollama "
        "serve >/tmp/ollama-serve.log 2>&1 & for i in $(seq 1 20); do "
        "curl -s -m 2 localhost:11434/api/version && exit 0; sleep 1; done; exit 1", timeout=40)
    return (code == 0, (out or err).strip()[:200])
