"""browser_host: the helper the browser starts for the AI Suite extension (browser_ext/).

The side panel opens it with native messaging and it lives exactly as long as that panel: the browser
talks to it over stdin/stdout (a 4-byte length, then JSON), closing the panel closes stdin, and it lets
go of everything and ends. It opens no port and nothing else on this computer can reach it; the browser
only starts it for the one extension ID in its registration (browser_setup.py).

It runs the same parts as Chat-Bot: host_link (which host: the Mac over ssh, this computer's own
Ollama on its chat card, a paired host on the network), ModelManager (models, effort, context windows)
and the brains. The host is the AI Suite's choice unless the panel picked its own; the model is
"whatever is loaded" unless the panel picked one. Both are kept in prefs.json (browser_*).

  panel -> helper: hello, refresh, set {model|host|effort}, prepare, run, result, stop, new, suggest
  helper -> panel: state, status, stream, tool, done, suggestions, fatal

    python browser_host.py --check     is everything there, and which model would it use?
"""
from __future__ import annotations

import json
import os
import queue
import re
import struct
import sys
import threading
import time
import traceback

APP_DIR = os.path.dirname(os.path.abspath(__file__))
CHECK = "--check" in sys.argv
os.chdir(APP_DIR)                                # config.py reads .env from the current folder
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)


def _take_pipes():
    """Keep stdin/stdout for the browser alone: a stray print, or a program started from here, would
    otherwise write into the conversation (the browser then drops the connection)."""
    inp, out = os.fdopen(os.dup(0), "rb"), os.fdopen(os.dup(1), "wb")
    null = os.open(os.devnull, os.O_RDWR)
    os.dup2(null, 0)
    os.dup2(null, 1)
    sys.stdin, sys.stdout = open(os.devnull, encoding="utf-8"), open(os.devnull, "w", encoding="utf-8")
    return inp, out


def _free_port() -> int:
    import socket
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


INP = OUT = None
if __name__ == "__main__" and not CHECK:
    INP, OUT = _take_pipes()
# This helper's own end of the tunnel to an ssh host. Chat-Bot's (11435) closes with
# Chat-Bot, and this one with the panel: neither may cut the other off.
os.environ["TUNNEL_LOCAL_PORT"] = str(_free_port())

import osbits  # noqa: E402

# Finished every multi-step task on pages in our own runs (tests/browser/ask.py, 2026-12-24).
GOOD = ("flint", "nemotron-3.5-lightning", "nemotron-3.5-bolt", "granite4.1-abliterated:8b")

LOG = os.path.join(osbits.app_data_dir(), "browser.log")


def log(msg: str) -> None:
    """Errors and state changes only: never what a page or a person wrote."""
    try:
        if os.path.isfile(LOG) and os.path.getsize(LOG) > 500_000:
            os.replace(LOG, LOG + ".old")
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + msg.rstrip() + "\n")
    except OSError:
        pass


def theme_vars() -> dict:
    """The colours Chat-Bot and the hub wear (theme.json over gui.py's palettes, read as text:
    importing gui.py would need a window)."""
    import theme
    t = theme.get_theme()
    out = {}
    try:
        with open(os.path.join(APP_DIR, "gui.py"), encoding="utf-8") as f:
            block = re.search(r"\nconst THEMES=\{(.*?)\n\};", f.read(), re.S)
        for want in (t["name"], "paper"):
            m = re.search(r"^\s*" + re.escape(want) + r":\{(.*?)\},?\s*$", block.group(1), re.M) if block else None
            if m:
                out = {k: v for k, v in re.findall(r"'?([\w-]+)'?:'(#[0-9a-fA-F]{3,8})'", m.group(1))}
                break
    except OSError:
        pass
    out.update({k: v for k, v in (t.get("custom") or {}).items() if re.fullmatch(r"#[0-9a-fA-F]{3,8}", str(v))})
    return out


class Session:
    def __init__(self, send):
        import host_link
        import model_manager
        self.hl, self.mm = host_link, model_manager
        self.send = send
        self.m = None                            # ModelManager, once the host was asked
        self.agent = None
        self.error = ""
        self.cancel = None                       # the running task's stop signal
        self.run_id = ""
        self.slots = {}                          # call id -> {"ev", "r"}: waiting for the extension
        self.n = 0
        self.idea_cancel = None
        self.busy = threading.Lock()             # one task at a time
        self.model_lock = threading.RLock()      # host / model changes
        self.jobs = queue.Queue()
        self.loaded = []
        self.closing = False
        threading.Thread(target=self._chores, daemon=True).start()

    # ------------------------------------------------------------------ prefs
    def _pref(self, key, default=None):
        return self.mm.load_prefs().get(key, default)

    def _pinned(self):
        by = self._pref("browser_model")
        return by.get(self.hl.current_id()) if isinstance(by, dict) else None

    # ------------------------------------------------------------------ host and models
    def _sync_host(self) -> bool:
        """Be on the panel's own host, or the one AI Suite is on now. True when it changed."""
        want = self._pref("browser_host")
        if not self.hl.available():
            return False
        if want and want not in {t["id"] for t in self.hl.targets()}:
            want = None
        want = want or self.hl.suite_choice()
        if not want or want == self.hl.current_id():
            return False
        ok, msg = self.hl.switch(want, save=False)
        if not ok:
            log(f"host {want}: {msg}")
        return ok

    def _connect(self) -> str:
        """Reach the host and read its models. '' or what went wrong, in plain words."""
        from model_registry import build_model_registry
        with self.model_lock:
            changed = self._sync_host()
            if self.hl.kind() == "ssh":
                ok, msg = self.hl.start_tunnel(12.0)
                if not ok:
                    log(f"tunnel: {msg}")
                    return f"Can't reach {self.hl.label()}. Is it on?"
            if self.m is None:
                self.m = self.mm.ModelManager(registry=build_model_registry(True), status_cb=lambda s: None)
                e = self._pref("browser_effort")
                if e:
                    self.m.set_effort(e, persist=False)
            elif changed or self.m.registry.node_id != self.hl.current_id():
                self.m.retarget(build_model_registry(True))
            elif not self.m.registry.ollama_reachable or not self.m.registry.available():
                self.m.registry.reconcile()
            if self.m.registry.ollama_reachable is False:
                return (f"Ollama isn't answering on {self.hl.label()}." if self.hl.kind() != "local"
                        else "Ollama isn't installed on this computer.")
            self.loaded = self._loaded_records()
            if self._pick() is None:
                return f"There are no chat models on {self.hl.label()} yet."
        return ""

    def _loaded_records(self) -> list:
        names = [x.get("name") or x.get("model") for x in (self.m.loaded_models() or [])]
        recs = [self.m.registry.get(n) for n in names if n]
        return [r for r in recs if r is not None and r.is_available]

    def _pick(self):
        """The model to use: the one picked in the panel, else what is loaded on the host (one that can
        act before one that can't, Chat-Bot's own first), else what Chat-Bot last used there,
        or, when that one can't act, one that can."""
        reg = self.m.registry

        def ok(r):
            return r if r is not None and r.is_available and r.provider == "ollama" else None
        pinned = self._pinned()
        r = ok(reg.get(pinned)) if pinned else None
        if r:
            return r
        last = self.mm.remembered_model(self.hl.current_id())
        last = ok(reg.get(last)) if last else None
        able = [x for x in self.loaded if x.is_tool_capable] or self.loaded
        if able:
            return last if last is not None and last in able else able[0]
        base = last or ok(self.m.active_record())
        if base is not None and base.is_tool_capable:
            return base
        here = [x for x in reg.available() if x.provider == "ollama"]
        can = [x for x in here if x.is_tool_capable]
        light = [x for x in can if not x.heavy] or can
        return max(light, key=lambda x: (any(g in x.tag for g in GOOD), x.approx_ram_gb or 0)) if light else base or next(iter(here), None)

    def state(self) -> None:
        out = {"type": "state", "ext_version": self._ext_version(), "error": self.error, "host": self.hl.current_id(), "host_label": self.hl.label(),
               "hosts": [{"id": t["id"], "label": t["label"]} for t in self.hl.targets()],
               "own_host": self._pref("browser_host") or None, "models": [], "using": None, "pinned": None,
               "effort": self.m.effort if self.m else self._pref("browser_effort") or self._pref("effort") or "medium"}
        sid = self.hl.suite_choice() if self.hl.available() else None
        out["suite_label"] = next((t["label"] for t in out["hosts"] if t["id"] == sid), "")
        if self.m is not None and not self.error:
            hot = {r.tag for r in self.loaded}
            recs = [r for r in self.m.registry.available() if r.provider == "ollama"]
            recs.sort(key=lambda r: (r.tag not in hot, not r.is_tool_capable, r.heavy, -(r.expected_tok_s or 0)))
            from model_registry import describe
            out["models"] = [{"tag": r.tag, "name": r.human_name, "loaded": r.tag in hot, "vision": bool(r.vision),
                              "tools": bool(r.is_tool_capable), "gb": r.approx_ram_gb, "blurb": describe(r), "good": any(g in r.tag for g in GOOD),
                              "uncensored": bool(r.uncensored)} for r in recs]
            u = self._pick()
            pinned = self._pinned()
            out["pinned"] = u.tag if u is not None and pinned and self.m.registry.get(pinned) is u else None
            if u is not None:
                out["using"] = {"tag": u.tag, "name": u.human_name, "loaded": u.tag in hot, "vision": bool(u.vision),
                                "tools": bool(u.is_tool_capable), "uncensored": bool(u.uncensored)}
        self.send(out)

    @staticmethod
    def _ext_version() -> str:
        """The extension's version on disk: after an update the browser still runs the old one until it's reloaded."""
        try:
            with open(os.path.join(APP_DIR, "browser_ext", "manifest.json"), encoding="utf-8") as f:
                return json.load(f)["version"]
        except (OSError, ValueError, KeyError):
            return ""

    # ------------------------------------------------------------------ small jobs, one after another
    def _chores(self) -> None:
        while True:
            fn = self.jobs.get()
            try:
                fn()
            except Exception:  # noqa: BLE001
                log("job: " + traceback.format_exc())
                self.error = "Something went wrong talking to your models."
                self.state()

    def hello(self) -> None:
        self.send({"type": "state", "theme": theme_vars(), "host_label": self.hl.label()})
        self.error = self._connect()
        self.state()

    def refresh(self) -> None:
        if self.m is None or self.error or self.hl.selected_elsewhere_for(self._pref("browser_host")):
            self.error = self._connect()
        else:
            self.loaded = self._loaded_records()
        self.state()

    def set(self, m: dict) -> None:
        if "effort" in m:
            e = self.mm.normalize_effort(m["effort"])
            self.mm.save_prefs(browser_effort=e)
            if self.m:
                self.m.set_effort(e, persist=False)
        if "host" in m:
            self.mm.save_prefs(browser_host=m["host"] or None)
            self.error = self._connect()
        if "model" in m:
            by = self._pref("browser_model")
            by = dict(by) if isinstance(by, dict) else {}
            if m["model"]:
                by[self.hl.current_id()] = m["model"]
            else:
                by.pop(self.hl.current_id(), None)
            self.mm.save_prefs(browser_model=by)
        self.state()

    def prepare(self) -> None:
        """The first keystroke (or pointing at something): have the model in memory by the time it's needed."""
        if self.busy.locked():
            return
        if self.m is None or self.error:
            self.error = self._connect()
        if not self.error:
            self._load(lambda t: self.send({"type": "status", "text": t}))
        self.state()

    def _load(self, say) -> str:
        """Make the model ready. '' or what went wrong."""
        with self.model_lock:
            if self.hl.lazy_pending():
                say(f"Starting chat on {self.hl.label()}")
            ok, msg = self.m.ensure_engine()
            if not ok:
                return msg
            self.loaded = self._loaded_records()
            rec = self._pick()
            if rec is None:
                return f"There are no chat models on {self.hl.label()} yet."
            r = self.m.switch_to(rec.tag, warm=False)
            if not r.ok:
                return r.message
            if rec not in self.loaded:
                say(f"Loading {rec.human_name}")
                t0 = time.time()
                if self.m.warm(rec.tag):
                    self.m.registry.record_load(rec.tag, time.time() - t0)
                self.loaded = self._loaded_records()
        return ""

    # ------------------------------------------------------------------ a task
    def run(self, m: dict) -> None:
        cancel = threading.Event()
        self.cancel, self.run_id = cancel, str(m.get("id") or "")
        if self.idea_cancel:
            self.idea_cancel.set()
        threading.Thread(target=self._run, args=(m, cancel, self.run_id), daemon=True).start()

    def _run(self, m: dict, cancel, rid: str) -> None:
        from browser_agent import BrowserAgent
        out = {"text": "", "error": "Something went wrong running this."}
        name, unfiltered = "", False

        def status(text):
            if not cancel.is_set():
                self.send({"type": "status", "text": text})
        with self.busy:
            try:
                if cancel.is_set():
                    return
                if self.m is None or self.error or self._sync_needed():
                    status(f"Connecting to {self.hl.label()}")
                    self.error = self._connect()
                err = self.error or self._load(status)
                if err:
                    out = {"text": "", "error": err}
                    return
                self.state()
                if cancel.is_set():
                    return
                if self.agent is None:
                    self.agent = BrowserAgent(self.m, None)
                a = self.agent
                if m.get("fresh"):
                    a.reset()
                a.m = self.m
                a.call = lambda n, args, view: self._call(rid, cancel, n, args, view)
                a.emit = lambda kind, text: None if cancel.is_set() else self.send({"type": "stream", "run": rid, "kind": kind, "text": text})
                a.on_usage = self.m.record_usage
                status("Reading the page")
                rec = self.m.active_record()
                name, unfiltered = rec.human_name, bool(rec.uncensored)
                out = a.run(str(m.get("text") or ""), m.get("picks") or [], cancel)
            except Exception:  # noqa: BLE001
                log("run: " + traceback.format_exc())
            finally:
                if self.cancel is cancel:
                    self.cancel = None
                if not out.get("stopped") and not cancel.is_set():
                    self.send({"type": "done", "run": rid, "model": name, "uncensored": unfiltered, **out})

    def _sync_needed(self) -> bool:
        return bool(self.hl.selected_elsewhere_for(self._pref("browser_host")))

    def _call(self, rid: str, cancel, name: str, args: dict, view: int):
        """One tool call in the browser and back. None when the task was stopped."""
        self.n += 1
        cid, slot = self.n, {"ev": threading.Event(), "r": None}
        self.slots[cid] = slot
        self.send({"type": "tool", "run": rid, "id": cid, "name": name, "args": args, "view": view})
        try:
            while not slot["ev"].wait(0.25):       # (the person may take their time to say yes)
                if cancel.is_set() or self.closing:
                    return None
        finally:
            self.slots.pop(cid, None)
        r = slot["r"] or {}
        return None if r.get("stopped") or cancel.is_set() else r

    def result(self, m: dict) -> None:
        slot = self.slots.get(m.get("id"))
        if slot:
            slot["r"] = m
            slot["ev"].set()

    def stop(self) -> None:
        if self.cancel:
            self.cancel.set()

    def new(self) -> None:
        self.stop()
        if self.agent:
            self.agent.reset()

    def suggest(self, m: dict) -> None:
        """A few ideas for what was pointed at - only when the model is already in memory."""
        if self.idea_cancel:
            self.idea_cancel.set()
        cancel = self.idea_cancel = threading.Event()

        def work():
            from browser_agent import suggest
            try:
                if self.m is None or self.error or self.busy.locked():
                    return
                rec = self._pick()
                if rec is None or not self.m.is_resident(rec.tag) or not self.m.switch_to(rec.tag, warm=False).ok:
                    return
                items = suggest(self.m, m.get("pick") or {}, str(m.get("title") or ""), str(m.get("site") or ""), cancel)
                if items and not cancel.is_set():
                    self.send({"type": "suggestions", "id": m.get("id"), "items": items})
            except Exception:  # noqa: BLE001 - only ideas: the ready-made ones are there
                if not cancel.is_set():
                    log("suggest: " + traceback.format_exc())
        threading.Thread(target=work, daemon=True).start()

    def close(self) -> None:
        self.closing = True
        for c in (self.cancel, self.idea_cancel):
            if c:
                c.set()
        self.hl.shutdown()                         # the tunnel, and this process's hold on a chat card

    # ------------------------------------------------------------------ what the panel says
    def on(self, m: dict) -> None:
        t = m.get("type")
        if t == "result":
            self.result(m)
        elif t == "stop":
            self.stop()
        elif t == "run":
            self.run(m)
        elif t == "new":
            self.new()
        elif t == "suggest":
            self.suggest(m)
        elif t == "hello":
            self.jobs.put(self.hello)
        elif t in ("refresh", "prepare"):
            self.jobs.put(getattr(self, t))
        elif t == "set":
            self.jobs.put(lambda: self.set(m))


def read_message(inp):
    head = inp.read(4)
    if len(head) < 4:
        return None
    n = struct.unpack("<I", head)[0]
    data = inp.read(n)
    return json.loads(data.decode("utf-8")) if len(data) == n else None


def main() -> None:
    lock = threading.Lock()

    def send(m: dict) -> None:
        data = json.dumps(m, ensure_ascii=False).encode("utf-8")
        with lock:
            try:
                OUT.write(struct.pack("<I", len(data)) + data)
                OUT.flush()
            except (OSError, ValueError):
                pass                               # the panel is gone: the read loop ends too

    session = None
    try:
        import official
        if official.needs_agreement():
            send({"type": "fatal", "text": "Open AI Suite once and answer its question first, then try again."})
        else:
            session = Session(send)
    except Exception as e:  # noqa: BLE001
        log("start: " + traceback.format_exc())
        send({"type": "fatal", "text": f"AI Suite's files couldn't be loaded ({type(e).__name__}). Start AI Suite once to repair its setup."})
    while True:
        try:
            m = read_message(INP)
        except (OSError, ValueError) as e:
            log(f"read: {type(e).__name__}: {e}")
            m = None
        if m is None:
            break
        if session and isinstance(m, dict):
            session.on(m)
    if session:
        threading.Timer(60, os._exit, (0,)).start()     # never outlive the panel by more than this
        try:
            session.close()
        except Exception:  # noqa: BLE001
            log("close: " + traceback.format_exc())
    os._exit(0)


def check() -> int:
    s = Session(lambda m: None)
    s.error = s._connect()
    rec = s._pick() if s.m and not s.error else None
    print(f"Host:   {s.hl.label()}")
    print(f"Models: {len([r for r in s.m.registry.available() if r.provider == 'ollama']) if s.m else 0}")
    print(f"Uses:   {rec.human_name if rec else '-'}{' (loaded)' if rec and rec in s.loaded else ''}")
    if s.error:
        print(f"Problem: {s.error}")
    s.close()
    return 1 if s.error else 0


if __name__ == "__main__":
    if CHECK:
        code = check()
        sys.stdout.flush()
        os._exit(code)
    main()
