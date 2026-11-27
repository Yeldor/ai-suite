"""Bootleg Claude - a desktop chat GUI (pywebview) wrapping the local agent.

This file lives in the gemini-agent/ ROOT so the flat engine modules
(`switching_agent`, `model_manager`, `router`, `config`, ...) import cleanly.

It REUSES the existing engine unchanged:
  build_model_registry -> ModelRegistry   (catalog + reconcile against Ollama)
  ModelManager                            (owns history + active brain, warm state)
  Router (RouterMode.MANUAL)              (human owns the active model here)
  SwitchingAgent(...).run(goal, reset=..) (one turn per sent message)
  ConversationStore                       (per-thread persisted history)

Threading contract (see the integration notes):
  * webview.start() BLOCKS the main thread -> every agent run is on a daemon
    thread so the window never freezes.
  * printer(StepLog) is invoked FROM the agent thread; we marshal each line to
    the DOM via window.evaluate_js(fn(json...)) -- never string-concat user text.
  * confirm(prompt)->bool is invoked FROM the agent thread; it pushes an approval
    card and BLOCKS on a threading.Event until resolve_confirm() fires from the
    UI thread. If the window closes while blocked, it unblocks with a deny.
  * model switching (which may warm/preload for up to ~120s) also runs on a
    daemon thread so the UI thread is never blocked.
  * a per-run threading.Event drives the engine's cooperative cancellation so the
    Stop button ends a run promptly (see Api._run_agent / cancel_run).
  * live tokens arrive on the agent thread via _stream(); they are batched (~45ms)
    before each evaluate_js so a 90 tok/s model doesn't mean 90 bridge calls/s.
    The page reveals them smoothly and fades each new run of text in.
  * token stats from every model call go to _on_usage() -> the top-bar meter.
  * Settings -> Updates: check_updates() asks the server which installed models
    have a newer build (see model_updates); start_updates() pulls them one at a
    time on a daemon thread, pushing updateProgress / updatesState to the page.
  * "Running on" (top bar): the host chat runs on (host_link): the Mac over its
    auto SSH tunnel, This computer (a private Ollama on the host's chat card,
    started on the first model load, stopped on switch / close), or a host on
    the network. switch_target() re-points everything on a daemon thread
    (targetSwitching / targetDone); the open conversation is kept.

The whole HTML/CSS/JS is embedded below as a raw string and handed to
create_window(html=...). That deliberately sidesteps PyInstaller data-file /
sys._MEIPASS path juggling for a single-page UI (the pywebview freezing guide
calls this out as the simplest option).
"""
from __future__ import annotations

import inspect
import itertools
import json
import os
import sys
import threading
import time
import traceback

import webview

import config
from conversations import ConversationStore, auto_title
from core.permissions import Mode, parse_mode
import host_link
import model_updates
from model_manager import (
    EFFORTS, ModelManager, estimate_tokens, load_prefs, normalize_effort, remember_model,
    save_prefs,
)
import hf_discover
from model_registry import HEAVY_RAM_GB, build_model_registry, native_base_url
from model_registry import pretty_name as mr_pretty
import research
import official  # is this the original AI Suite? (LICENSE section 2)
import attachments as attach_mod
from router import Router, RouterMode
from switching_agent import SwitchingAgent
from tools.registry import build_registry
import workspace

# The engine's cancellation phase exports STOPPED (the sentinel string a
# cancelled run returns). Import it if present; fall back to the documented
# literal so this GUI works whether or not that engine change has landed yet.
try:
    from core.agent import STOPPED  # type: ignore
except Exception:  # noqa: BLE001
    STOPPED = "[stopped]"


_STREAM_FLUSH_S = 0.045   # batch live tokens this long before pushing to the page


def _empty_usage() -> dict:
    return {"input_tokens": 0, "output_tokens": 0, "cached_tokens": 0, "calls": 0}


def _empty_updates() -> dict:
    return {"models": {}, "server": {}, "checked_at": None,
            "checking": False, "running": None, "queue": [], "error": None}


def _seed_files() -> dict:
    import dogmas
    return dict(dogmas.SEED_FILES)


# --------------------------------------------------------------------------- #
# The JS bridge. Every public (non-underscore) method is callable from JS as
# window.pywebview.api.<name>(...). Underscore-prefixed members stay private.
# --------------------------------------------------------------------------- #
class Api:
    def __init__(self, default_model: str | None = None):
        # Window + concurrency state FIRST. build_model_registry(reconcile=True)
        # and ModelManager(...) below can fire the status_cb -> self._js, which
        # reads self._closing / self._window; those must exist beforehand or
        # startup crashes with AttributeError('_closing').
        self._window = None
        self._closing = False
        self._lock = threading.Lock()
        self._working = False           # one agent run OR one switch at a time
        # A host switch is running (set with _working, under _warm_lock + _ulock, so a
        # keystroke's model load, an update check or the troubleshooter can't start on the
        # old host while it is being let go).
        self._switching = False
        # The troubleshooter's checks (until its very last step) / one of its fixes is running.
        # Both are set and checked under _ulock, as _switching is: a switch and either of them
        # never overlap.
        self._diag_running = False
        self._diag_fixing = False
        self._run_id = ""               # current run's DOM id (single run at a time)
        # Per-run cancel signal for the engine's cooperative stop. Created fresh
        # in send_message (BEFORE the worker starts) so a fast Stop targets the
        # live run; set by cancel_run() and _on_closing().
        self._cancel: threading.Event | None = None
        # Pending approval slots: id -> {"event": Event, "approved": bool}.
        self._pending: dict[str, dict] = {}
        self._ids = itertools.count(1)
        # Live-token batching (see _stream) and token-meter state.
        self._sbuf = {"think": "", "text": ""}
        self._sflush = 0.0
        self._chat_usage = _empty_usage()      # the open thread's running totals
        self._session_usage = _empty_usage()   # since the app started
        self._last_usage: dict | None = None   # the most recent model call
        # Model-update state (Settings -> Updates). Guarded by _ulock; the pull
        # worker is separate from the chat lock so updating never blocks chatting.
        self._ulock = threading.Lock()
        self._updates = _empty_updates()
        self._ucancel: threading.Event | None = None
        self._engine_error = ""         # why this computer's chat engine didn't start (last try)
        # Lazy model loading (prepare_model / _ensure_loaded): at most one
        # background load at a time; _warm_done is set whenever none is running.
        self._warm_lock = threading.Lock()
        self._warm_tag: str | None = None
        self._warm_done = threading.Event()
        self._warm_done.set()

        # Restore the last-opened Code Mode project folder so it persists across
        # restarts (else the file tools reset to the default workspace/ each launch).
        try:
            workspace.restore()
        except Exception:  # noqa: BLE001
            pass

        # One engine for the whole session -> model/mode/warm state persist.
        self._registry = build_model_registry(reconcile=True)
        self._manager = ModelManager(
            registry=self._registry,
            status_cb=lambda s: self._js("modelStatus", s),
        )
        self._router = Router(self._manager, mode=RouterMode.MANUAL)
        self._tools = build_registry()
        self._mode: Mode = _safe_mode(config.DEFAULT_MODE)

        # Conversation persistence. ONE store; each thread owns its own history
        # snapshot. self._conv is the currently-open thread (None => an unsaved
        # blank "new chat" whose messages live only in manager.history).
        self._store = ConversationStore()
        self._conv = None  # type: ignore  # conversations.Conversation | None

        # A startup default model is warmed AFTER the window exists (a cold warm
        # can take ~120s and must never block the main thread before the window
        # is shown). Stashed here; consumed by _bind_window on a daemon thread.
        self._default_model = default_model

    # --- window wiring (called from main, not JS) ------------------------- #
    def _bind_window(self, window) -> None:
        self._window = window
        window.events.closing += self._on_closing
        # Self-heal the model list: the startup reconcile can run BEFORE the auto
        # SSH tunnel finishes its first handshake, leaving local models greyed. Once
        # the window exists, re-reconcile on a daemon thread and push fresh state so
        # the dropdown un-greys itself when the tunnel comes up a beat late.
        threading.Thread(target=self._startup_refresh, daemon=True).start()
        # Axioms / dogmas live on the host: read them into the cache now (and give a
        # host that has none a copy of this computer's), so the first run never waits.
        threading.Thread(target=host_link.prefetch, args=(_seed_files(),), daemon=True).start()
        # Warm the startup model (if any) off the main thread so cold start
        # never blocks. Status streams to the composer via modelStatus.
        if self._default_model:
            threading.Thread(
                target=self._warm_default, args=(self._default_model,), daemon=True
            ).start()

    def _startup_refresh(self) -> None:
        """Re-reconcile a few times after launch (the tunnel may connect late),
        then push fresh model availability to the UI. Best-effort, never raises.
        The initial delay also lets the page DOM finish loading so the pushed
        applyState lands. `active` in the pushed state is the manager's current
        model, so this never clobbers a model the user picked in the meantime."""
        import time as _t
        _t.sleep(2.0)
        for _ in range(5):
            try:
                self._registry.reconcile()
            except Exception:  # noqa: BLE001
                pass
            if self._registry.ollama_reachable:
                break
            _t.sleep(2.0)
        self._js("applyState", self._state())
        # Optional update check on launch (on by default; installs only if the
        # user turned on automatic installs). Not on this computer before its chat
        # engine has started (launching never starts it), nor on a host where this
        # computer may not download.
        settings = self._update_settings()
        if (settings["check_on_launch"] and self._registry.ollama_reachable
                and not host_link.lazy_pending() and host_link.can_download()):
            res = self.check_updates()
            todo = [m["name"] for m in res.get("models", []) if m.get("status") == "update"]
            if settings["auto_install"] and todo:
                self.start_updates(todo)

    def _warm_default(self, tag: str) -> None:
        # Serialize through the same guard as any other switch; if a user action
        # already grabbed it, just skip (the user's pick wins).
        if not self._try_begin():
            return
        self._js("modelStatus", f"warming {tag}…")
        self._do_switch(tag)  # _do_switch releases the guard via _end()

    def _on_closing(self):
        # Unblock any agent thread parked in confirm() so it can exit cleanly.
        self._closing = True
        # Ask any in-flight run to wind down (between-step / mid-tool / mid-gen).
        c = self._cancel
        if c is not None:
            c.set()
        # Stop a model download too (the tunnel is about to close anyway).
        if self._ucancel is not None:
            self._ucancel.set()
        with self._lock:
            for slot in self._pending.values():
                slot["approved"] = False
                slot["event"].set()
        # Tear down the auto-started SSH tunnel (if any) with the window. This
        # computer's chat engine is stopped by main() once the window is gone
        # (host_link.shutdown), so closing never waits on it.
        host_link.close_tunnel()
        return True

    # --- Python -> JS marshalling ----------------------------------------- #
    def _js(self, fn: str, *args) -> bool:
        """Call a JS function with json-encoded args. Safe off the UI thread and
        after the window is gone (best-effort, never raises). Returns True iff the
        evaluate_js call was actually dispatched without raising -- callers that
        depend on a UI element appearing (e.g. the approval card) use this to
        detect a failed/late push instead of blocking forever."""
        if self._closing or self._window is None:
            return False
        payload = ",".join(json.dumps(a) for a in args)
        try:
            self._window.evaluate_js(f"{fn}({payload})")
            return True
        except Exception:
            return False  # window torn down mid-call; ignore.

    # --- concurrency guard ------------------------------------------------ #
    def _try_begin(self) -> bool:
        with self._lock:
            if self._working:
                return False
            self._working = True
            return True

    def _end(self) -> None:
        with self._lock:
            self._working = False

    # --- state snapshot for the UI ---------------------------------------- #
    def _rows(self) -> list[dict]:
        rows = self._registry.summary_rows()
        for row in rows:
            row["effort_map"] = self._manager.effort_preview(self._registry.get(row["tag"]))
        return rows

    def _state(self) -> dict:
        return {
            "rows": self._rows(),
            "active": self._manager.active_model,
            "mode": self._mode.value,
            "effort": self._manager.effort,
            "efforts": list(EFFORTS),
            "heavy_gb": HEAVY_RAM_GB,
            "ollama_reachable": self._registry.ollama_reachable,
            "native_url": native_base_url(),
            "workspace": workspace.get_root(),
            "usage": self._usage_payload(),
            "target": host_link.describe(),
        }

    # --- token meter ------------------------------------------------------ #
    def _usage_payload(self) -> dict:
        rec = self._manager.active_record()
        num_ctx = self._manager._num_ctx_for(rec) if rec else None
        last = self._last_usage
        names = {self._manager.active_model, getattr(rec, "installed_name", None)}
        if last and last.get("model") in names:
            used = (last.get("prompt_tokens") or 0) + (last.get("output_tokens") or 0)
            estimated = False
        else:
            used, estimated = estimate_tokens(self._manager.history), True
        return {
            "model": self._manager.active_model,
            "num_ctx": num_ctx,
            "model_ctx": rec.context_length if rec else None,
            "budget": self._manager.context_budget_tokens(rec) if rec else None,
            "used": used,
            "estimated": estimated,
            "last": last,
            "chat": dict(self._chat_usage),
            "session": dict(self._session_usage),
        }

    def _on_usage(self, usage: dict) -> None:
        """Called FROM the agent thread after every model call with real stats."""
        self._last_usage = usage
        for tot in (self._chat_usage, self._session_usage):
            tot["input_tokens"] += usage.get("prompt_tokens") or 0
            tot["output_tokens"] += usage.get("output_tokens") or 0
            tot["cached_tokens"] += usage.get("cached_tokens") or 0
            tot["calls"] += 1
        self._js("usageUpdate", self._usage_payload())

    # --- troubleshooter --------------------------------------------------- #
    def run_diagnostics(self) -> dict:
        """Run the step-by-step checks on a daemon thread; each step is pushed to
        the page as it starts and finishes (diagStep), then diagDone. The run counts as
        running (no host switch, no second run, no fix) until its very last step — the
        refresh after a clean run included, since that may start this host's chat engine."""
        with self._ulock:
            if self._diag_running or self._diag_fixing or self._switching:
                return {"busy": True}
            self._diag_running = True

        def work():
            failed = None
            try:
                import diagnose
                rec = self._manager.active_record()
                # The test reply uses the window chat uses, so it never reloads the model.
                num_ctx = self._manager._num_ctx_for(rec, ask=True) if rec else None
                for step in diagnose.Diagnostics(self._manager.active_model, host_link.current(),
                                                 num_ctx=num_ctx).run():
                    if step["state"] == "fail":
                        failed = step
                    self._js("diagStep", step)
                # Something may have come back (e.g. after a fix): refresh the dot.
                if failed is None:
                    try:
                        if (getattr(self._registry, "listed_from_disk", False)
                                and not host_link.lazy_pending()):
                            self._manager.ensure_engine()   # engine came up: real model details
                        else:
                            self._registry.reconcile()
                    except Exception:  # noqa: BLE001
                        pass
            except Exception as e:  # noqa: BLE001 - never report "everything checks out" after a crash
                failed = {"id": "internal", "state": "fail", "title": "Running the checks", "ms": 0,
                          "detail": f"The troubleshooter stopped unexpectedly ({type(e).__name__}). Try again."}
                self._js("diagStep", failed)
            finally:
                with self._ulock:
                    self._diag_running = False
                self._js("diagDone", failed)
                if failed is None:
                    self._js("applyState", self._state())

        try:
            threading.Thread(target=work, daemon=True).start()
        except Exception:  # noqa: BLE001 - couldn't start: never leave the flag stuck
            with self._ulock:
                self._diag_running = False
            raise
        return {"started": True}

    def diag_fix(self, action: str) -> dict:
        """Carry out a fix the troubleshooter offered, then the page re-runs it. A fix never
        runs during a host switch, and a switch waits until the fix is done (both claim under
        _ulock): a fix half-way through on the host being let go would act on the wrong one."""
        import diagnose
        with self._ulock:
            if self._switching:
                return {"ok": False, "message": "Switching hosts — run the troubleshooter again when it's done."}
            if self._diag_fixing:
                return {"ok": False, "message": "A fix is already running — wait for it to finish."}
            if self._diag_running:
                return {"ok": False, "message": "The troubleshooter is still running — wait for it to finish."}
            self._diag_fixing = True
        try:
            if action == "restart_tunnel":
                ok, msg = host_link.restart_tunnel(wait=10.0)
                return {"ok": ok, "message": msg}
            if action == "start_ollama":
                ok, msg = diagnose.start_ollama()
                return {"ok": ok, "message": msg}
            if action == "start_engine":
                ok, msg = self._manager.ensure_engine()
                return {"ok": ok, "message": msg}
            return {"ok": False, "message": "That fix isn't available here."}
        finally:
            with self._ulock:
                self._diag_fixing = False

    def usage_info(self) -> dict:
        return self._usage_payload()

    # --- model updates (Settings -> Updates) ----------------------------- #
    def _update_settings(self) -> dict:
        p = load_prefs()
        return {"check_on_launch": bool(p.get("updates_check_on_launch", True)),
                "auto_install": bool(p.get("updates_auto_install", False))}

    def get_update_settings(self) -> dict:
        return self._update_settings()

    def set_update_settings(self, data) -> dict:
        data = data or {}
        changes = {}
        if "check_on_launch" in data:
            changes["updates_check_on_launch"] = bool(data["check_on_launch"])
        if "auto_install" in data:
            changes["updates_auto_install"] = bool(data["auto_install"])
        if changes:
            save_prefs(**changes)
        return self._update_settings()

    # --- research before answering (Settings -> System) ------------------- #
    # --- is this the original? (official.py, LICENSE section 2) ------------ #
    def official(self) -> dict:
        """Bootleg Claude started on its own: a modified copy asks for the agreement first (the hub
        asks it when Bootleg Claude is opened from there)."""
        try:
            return official.view()
        except Exception:  # noqa: BLE001 - the check must never stop the app from opening
            return {"kind": "modified", "ask": False, "label": ""}

    def official_agree(self) -> dict:
        return {"ok": official.accept()}

    def official_quit(self) -> dict:
        w = self._window
        if w is not None:
            threading.Thread(target=w.destroy, daemon=True).start()
        return {"ok": True}

    def get_research(self) -> dict:
        return {"mode": research.get_mode(), "modes": list(research.MODES)}

    def set_research(self, mode) -> dict:
        """auto | always | off. Applies from the next message sent."""
        return {"ok": True, "mode": research.set_mode(mode), "modes": list(research.MODES)}

    def _updates_payload(self) -> dict:
        order = {"updating": 0, "queued": 1, "update": 2, "error": 3,
                 "updated": 4, "current": 5, "unavailable": 6}
        with self._ulock:
            u = self._updates
            models = sorted((dict(m) for m in u["models"].values()),
                            key=lambda m: (order.get(m.get("status"), 9), m["title"].lower()))
            out = {k: u[k] for k in ("server", "checked_at", "checking", "running", "error")}
            out["queue"] = list(u["queue"])
        out["models"] = models
        out["available"] = sum(1 for m in models if not m.get("fresh")
                               and m.get("status") in ("update", "queued", "updating"))
        srv = out["server"] or {}
        out["server_update"] = model_updates.version_newer(srv.get("latest"), srv.get("current"))
        out["settings"] = self._update_settings()
        t = host_link.describe()
        out["can_download"] = t["can_download"]
        out["where"] = t["where"]
        return out

    def _download_refusal(self):
        """A plain message when this computer may not download models on the host, else None."""
        if host_link.can_download():
            return None
        return (f"Only the owner of {host_link.label()} can check for and download models there. "
                "You can still chat with the models it has.")

    # --- discover (Settings -> Discover) ---------------------------------- #
    @staticmethod
    def _installed_quants(repo: str) -> list[str]:
        prefix = f"hf.co/{repo}:".lower()
        return sorted(m["name"].split(":")[-1].upper()
                      for m in (model_updates.installed_models() or [])
                      if m["name"].lower().startswith(prefix))

    def hf_search(self, query: str = "", sort: str = "trending", unfiltered: bool = False) -> dict:
        """Search Hugging Face for chat GGUFs; marks repos already on the host."""
        res = hf_discover.search(query, sort, bool(unfiltered))
        installed = [m["name"].lower() for m in (model_updates.installed_models() or [])]
        for r in res["results"]:
            prefix = f"hf.co/{r['id']}:".lower()
            r["installed"] = sorted(n.split(":")[-1].upper() for n in installed
                                    if n.startswith(prefix))
        return res

    def hf_quants(self, repo: str) -> dict:
        res = hf_discover.quants(repo, host_link.memory_budget_gb())
        have = set(self._installed_quants(repo))
        for q in res["quants"]:
            q["installed"] = q["quant"] in have
        return res

    def hf_download(self, pull_name: str) -> dict:
        """Queue an hf.co/<repo>:<quant> pull on the host (same queue as updates)."""
        if not isinstance(pull_name, str) or not pull_name.lower().startswith("hf.co/"):
            return {"error": "not a Hugging Face model"}
        return self.start_updates([pull_name])

    def get_updates(self) -> dict:
        return self._updates_payload()

    def check_updates(self) -> dict:
        """Ask the server which installed models have a newer build. Blocks the
        calling js_api worker thread for a few seconds (checks run 4 at a time)."""
        refusal = self._download_refusal()
        if refusal:
            with self._ulock:
                self._updates["error"] = refusal
            payload = self._updates_payload()
            self._js("updatesState", payload)
            return payload
        with self._ulock:
            if self._updates["checking"]:
                return {"busy": True}
            if self._switching:
                return {"busy": True, "message": "Switching hosts — check again when it's done."}
            u = self._updates            # this host's tab; a switch starts a new one
            u["checking"] = True
            busy = set(u["queue"]) | {u["running"]}
        self._js("updatesState", self._updates_payload())
        try:
            # This computer: checking asks its Ollama, so it starts here (you asked for it;
            # nothing is loaded). It stops again when you switch hosts or close the app.
            ok, msg = self._manager.ensure_engine()
            installed = model_updates.installed_models() if ok else None
            if installed is None:
                where = host_link.where()
                with self._ulock:
                    u["error"] = (msg if not ok else
                                  f"Can't reach Ollama on {where}"
                                  + (" (is the tunnel up?)" if where == "the Mac" else ""))
            else:
                names = [m["name"] for m in installed if m["name"] not in busy]
                results = model_updates.check_all(names)
                server = model_updates.server_versions()
                registry = self._registry
                with self._ulock:
                    rows = {}
                    for m in installed:
                        name = m["name"]
                        rec = registry.get(name)
                        row = {"name": name, "size": m.get("size") or 0,
                               "title": rec.human_name if rec else name,
                               "uncensored": bool(rec and rec.uncensored)}
                        row.update(u["models"].get(name, {}) if name in busy
                                   else results.get(name, {"status": "error"}))
                        row["name"] = name
                        rows[name] = row
                    # Written into the tab this check started on: if the host changed
                    # meanwhile, these rows stay with the old host and never show on the new one.
                    u.update(models=rows, server=server, checked_at=time.time(), error=None)
        except Exception as e:  # noqa: BLE001 - a failed check must not wedge the tab
            with self._ulock:
                u["error"] = f"The check didn't finish: {e}"
        finally:
            with self._ulock:
                u["checking"] = False
        payload = self._updates_payload()
        self._js("updatesState", payload)
        return payload

    def start_updates(self, names) -> dict:
        """Queue models for updating; one pull at a time on a daemon thread."""
        refusal = self._download_refusal()
        if refusal:
            with self._ulock:
                self._updates["error"] = refusal
            payload = self._updates_payload()
            self._js("updatesState", payload)
            return payload
        start = False
        with self._ulock:
            switching = self._switching
            u = self._updates
            for name in ([] if switching else names or []):
                if not isinstance(name, str) or name == u["running"] or name in u["queue"]:
                    continue
                u["queue"].append(name)
                if name not in u["models"]:
                    # A first-time download (Discover), not an update of an
                    # installed model: don't count it toward the update badge.
                    u["models"][name] = {"name": name, "title": mr_pretty(name),
                                         "size": 0, "fresh": True}
                u["models"][name]["status"] = "queued"
            if u["running"] is None and u["queue"]:
                u["running"] = u["queue"][0]   # claim the worker slot
                start = True
        if start:
            threading.Thread(target=self._update_worker, daemon=True).start()
        payload = self._updates_payload()
        if switching:                  # nothing queued: it would land on the host being left
            payload.update(busy=True, message="Switching hosts — try again when it's done.")
            return payload
        self._js("updatesState", payload)
        return payload

    def cancel_updates(self) -> dict:
        with self._ulock:
            for name in self._updates["queue"]:
                self._updates["models"][name]["status"] = "update"
            self._updates["queue"].clear()
            ev = self._ucancel
        if ev is not None:
            ev.set()
        payload = self._updates_payload()
        self._js("updatesState", payload)
        return payload

    @staticmethod
    def _digest_of(name: str):
        for m in model_updates.installed_models() or []:
            if m.get("name") == name:
                return m.get("digest")
        return None

    def _update_worker(self) -> None:
        changed = False
        while True:
            with self._ulock:
                u = self._updates
                if not u["queue"] or self._closing:
                    u["running"] = None
                    break
                name = u["queue"].pop(0)
                u["running"] = name
                u["models"][name]["status"] = "updating"
                u["models"][name]["progress"] = {"status": "starting", "completed": 0, "total": 0}
                cancel = self._ucancel = threading.Event()
            self._js("updatesState", self._updates_payload())

            def progress(p, _name=name):
                with self._ulock:
                    self._updates["models"][_name]["progress"] = p
                self._js("updateProgress", _name, p)

            # This computer: downloading goes through its Ollama, so it starts now.
            eok, emsg = self._manager.ensure_engine()
            before = self._digest_of(name) if eok else None
            ok, msg = model_updates.pull(name, progress, cancel) if eok else (False, emsg)
            # A pull that found nothing new leaves the digest alone: that model
            # was already current, so keep its learned speed and load time.
            new_build = ok and self._digest_of(name) != before
            with self._ulock:
                row = self._updates["models"][name]
                row.pop("progress", None)
                if ok:
                    row.update(status="updated" if new_build else "current", error=None)
                    changed = changed or new_build
                elif msg == "cancelled":
                    row["status"] = "update"
                else:
                    row.update(status="error", error=msg)
                self._ucancel = None
            if new_build:
                self._registry.forget_measurements(name)
            self._js("updatesState", self._updates_payload())
        if changed:
            # New builds can change capabilities (thinking levels, context).
            try:
                self._registry.reconcile()
            except Exception:  # noqa: BLE001
                pass
            self._js("rowsUpdated", self._rows())
        self._js("updatesState", self._updates_payload())

    # --- live token streaming -------------------------------------------- #
    def _stream(self, kind: str, text: str) -> None:
        """Called FROM the agent thread for every streamed piece, plus
        ("end", "") after each model turn. Batches pieces so the page gets at
        most ~22 updates/s; thinking is flushed before text to keep order."""
        if kind == "end":
            self._flush_stream()
            self._js("streamEnd", self._run_id)
            return
        self._sbuf[kind] = self._sbuf.get(kind, "") + text
        if time.monotonic() - self._sflush >= _STREAM_FLUSH_S:
            self._flush_stream()

    def _flush_stream(self) -> None:
        self._sflush = time.monotonic()
        for kind in ("think", "text"):
            chunk = self._sbuf.get(kind)
            if chunk:
                self._sbuf[kind] = ""
                self._js("streamDelta", self._run_id, kind, chunk)

    # --- transcript reconstruction for a loaded thread -------------------- #
    @staticmethod
    def _role_of(m) -> str:
        r = getattr(m, "role", None)
        return getattr(r, "value", r) or ""

    def _transcript(self, messages) -> list[dict]:
        """Turn a saved message history into renderable turns: user bubbles and
        assistant FINAL answers (assistant messages with text and no pending
        tool calls). Intermediate reasoning/tool steps are ephemeral logs and are
        not replayed."""
        out: list[dict] = []
        for m in messages or []:
            role = self._role_of(m)
            content = m.content if isinstance(getattr(m, "content", ""), str) else ""
            if role == "user":
                shown = getattr(m, "shown", None)
                turn = {"role": "user", "text": content if shown is None else shown}
                atts = getattr(m, "attachments", None)
                if atts:
                    turn["attachments"] = [
                        {k: a.get(k) for k in ("name", "kind", "size", "thumb", "note", "info", "pages")}
                        for a in atts if isinstance(a, dict)]
                out.append(turn)
            elif role == "assistant":
                if content.strip() and not getattr(m, "tool_calls", None):
                    out.append({"role": "assistant", "text": content})
        return out

    # ===================================================================== #
    # Public API (callable from JS)
    # ===================================================================== #
    def list_models(self) -> dict:
        """Full snapshot: catalog rows + active model + mode + reasoning + dot."""
        return self._state()

    def refresh_status(self) -> dict:
        """Re-reconcile against the live Ollama and return the fresh snapshot.
        Runs on a pywebview js_api WORKER thread (not the GUI/render thread), so
        it never blocks rendering; reconcile also fails fast when the tunnel is
        down (connection refused is immediate, ~3s urlopen timeout otherwise)."""
        if not self._try_begin():
            return {"busy": True}
        try:
            self._registry.reconcile()
        finally:
            self._end()
        return self._state()

    def set_mode(self, name: str) -> dict:
        """Set the permission mode for subsequent runs. Cheap + atomic; a run
        already in flight keeps the mode it started with."""
        try:
            self._mode = parse_mode(name)
            if self._conv is not None:
                self._conv.mode = self._mode.value
                self._save_conv()
            return {"ok": True, "mode": self._mode.value}
        except ValueError as e:
            return {"ok": False, "error": str(e)}

    def set_effort(self, effort) -> dict:
        """The effort ("smartness") scale: low | medium | high | xhigh | max.
        Applied to every built brain at once (so a change mid-run hits the next
        model call), remembered globally for new chats, and saved on the thread."""
        e = self._manager.set_effort(effort)
        if self._conv is not None:
            self._conv.reasoning_depth = e
            self._save_conv()
        return {"ok": True, "effort": e}

    set_reasoning_depth = set_effort   # old JS name

    def set_model(self, tag: str) -> dict:
        """Pick the model for the next turn. This only moves the pointer (instant);
        the model is loaded into memory later, when the user starts typing
        (prepare_model) or sends — and only if it isn't loaded already. So browsing
        models/chats never triggers loads or constant switching."""
        if self._working:
            return {"busy": True}
        res = self._manager.switch_to(tag, warm=False)
        if res.ok and self._conv is not None and self._manager.active_model:
            self._conv.model = self._manager.active_model
            self._save_conv()
        if res.ok:
            # Coming back to this host later picks this model again.
            remember_model(self._registry.node_id, self._manager.active_model)
            rec = self._manager.active_record()
            if rec is not None and rec.vision:
                try:   # pictures go to this one when the selected model can't see
                    save_prefs(vision_model=rec.tag)
                except Exception:  # noqa: BLE001
                    pass
        return {"ok": res.ok, "active": self._manager.active_model or "",
                "message": "" if res.ok else res.message}

    # --- lazy model loading ------------------------------------------------ #
    def prepare_model(self) -> dict:
        """The user started typing: load the selected model in the background if it
        isn't resident yet, so it's usually ready by the time they hit Enter. The
        composer and the sidebar stay usable while it loads."""
        with self._warm_lock:
            # A host switch (or a run) is under way: loading now could start or restart
            # chat on the host being let go. The page asks again on the next keystroke.
            if self._working:
                return {"status": "busy"}
            if self._warm_tag is not None:
                return {"status": "loading"}
            tag = self._manager.active_model
            rec = self._registry.get(tag) if tag else None
            if not rec or rec.provider != "ollama":
                return {"status": "ready"}
            self._warm_tag = tag
            self._warm_done.clear()
        threading.Thread(target=self._warm_worker, args=(tag,), daemon=True).start()
        return {"status": "checking"}

    def _warm_worker(self, tag: str) -> None:
        try:
            self._load_if_needed(tag)
        finally:
            with self._warm_lock:
                self._warm_tag = None
                self._warm_done.set()

    def _start_engine(self) -> bool:
        """This computer is the target and its chat engine isn't running: start it now
        (the first model load), showing it on the loading card. True when it runs."""
        t0 = time.monotonic()
        card = host_link.describe().get("card") or ""
        self._js("switchStart", {
            "tag": "", "name": host_link.label(), "gb": 0, "resident": False, "expected_s": 4.0,
            "title": "Starting chat" + (f" on {card}" if card else " on this computer"),
            "sub": "Ollama starts on this computer's graphics card",
        })
        try:
            ok, msg = self._manager.ensure_engine()
        except Exception as e:  # noqa: BLE001
            ok, msg = False, f"Something went wrong starting chat here: {e}"
        self._engine_error = "" if ok else msg
        if not ok:
            self._js("switchDone", {"ok": False, "message": msg, "title": "Chat didn't start",
                                    "elapsed_s": round(time.monotonic() - t0, 1)})
            return False
        # The list came from disk until now: show the real details, and the card it runs on.
        self._js("rowsUpdated", self._rows())
        self._js("targetInfo", host_link.describe())
        return True

    def _load_if_needed(self, tag: str) -> bool:
        """Load `tag` into the server's memory unless it's already there, showing the
        loading card while it loads. Returns True when the model is ready. On this
        computer the first load also starts its chat engine."""
        rec = self._registry.get(tag)
        if not rec or rec.provider != "ollama":
            return True
        if host_link.lazy_pending():
            if not self._start_engine():
                return False
            rec = self._registry.get(tag)
            if rec is None:
                self._js("switchDone", {"ok": False, "message": f"{tag} isn't installed here",
                                        "elapsed_s": 0})
                return False
            if self._manager.is_resident(tag):
                self._js("switchDone", {"ok": True, "message": "", "elapsed_s": 0})
                return True
        if self._manager.is_resident(tag):
            return True
        t0 = time.monotonic()
        self._js("switchStart", {
            "tag": tag, "name": rec.human_name, "gb": rec.approx_ram_gb,
            "resident": False, "expected_s": self._registry.expected_load_s(rec),
        })
        ok, message = False, ""
        try:
            ok = bool(self._manager.warm(tag))
            message = f"{rec.human_name} is loaded" if ok else f"couldn't load {rec.human_name}"
            if ok:
                self._registry.record_load(rec.tag, time.monotonic() - t0)
        except Exception as e:  # noqa: BLE001 - a failed preload just means a slower first reply
            message = f"couldn't load {rec.human_name}: {e}"
        self._js("switchDone", {"ok": ok, "message": message,
                                "elapsed_s": round(time.monotonic() - t0, 1)})
        return ok

    def _ensure_loaded(self) -> None:
        """Before a turn: wait for a typing-triggered load, then load the active
        model if it still isn't resident (the run's first reply would load it
        anyway; this just shows the progress card instead of a silent wait)."""
        if self._warm_tag is not None:
            self._warm_done.wait(timeout=900)
        tag = self._manager.active_model
        if tag:
            self._load_if_needed(tag)

    # --- code mode: project folder --------------------------------------- #
    def open_project_folder(self) -> dict:
        """CODE MODE: pick a project folder; the file tools (read_file/edit_file/
        list_dir) then operate on THAT tree instead of the default workspace/.
        Gated behind the single-run lock so the sandbox root can't change mid-run.
        Runs on a js_api worker thread, so create_file_dialog can block for the
        user's pick without freezing the UI thread. Containment is unchanged — the
        file tools still reject '..'/absolute-outside/symlink escapes vs the root."""
        if not self._try_begin():
            return {"busy": True}
        try:
            result = None
            if self._window is not None:
                result = self._window.create_file_dialog(webview.FOLDER_DIALOG)
            if not result:  # user cancelled the dialog
                return {"ok": False, "cancelled": True, "workspace": workspace.get_root()}
            folder = result[0] if isinstance(result, (list, tuple)) else result
            return {"ok": True, "workspace": workspace.set_root(folder)}
        except Exception as e:  # noqa: BLE001 - bad path / dialog failure
            return {"ok": False, "error": str(e), "workspace": workspace.get_root()}
        finally:
            self._end()

    def reset_project_folder(self) -> dict:
        """Reset the file-tool sandbox back to the default workspace/ folder."""
        if not self._try_begin():
            return {"busy": True}
        try:
            return {"ok": True, "workspace": workspace.reset_root()}
        finally:
            self._end()

    # --- agent dogmas (persistent custom instructions) ------------------- #
    # Kept on the host Bootleg Claude runs on (dogmas -> host_link store). Each tab
    # opening reads them fresh; each save names the version it edits ("version"), and
    # a save over a change made from another computer is refused ("conflict") with the
    # newer text sent back, so nobody's edit is overwritten.
    @staticmethod
    def _save_error(e, field: str) -> dict:
        import dogmas
        out = {"ok": False, "error": str(e), **dogmas.where()}
        if getattr(e, "conflict", False):
            out.update(conflict=True, version=e.version)
            out[field] = e.current
        return out

    def get_dogmas(self) -> dict:
        import dogmas
        r = dogmas.read_dogmas()
        return {"dogmas": r["text"], "version": r["version"], "source": r["source"], **dogmas.where()}

    def set_dogmas(self, text: str, version=None) -> dict:
        import dogmas
        try:
            saved = dogmas.set_dogmas(text or "", expect=version)
            return {"ok": True, "dogmas": saved, "version": dogmas.version(saved), **dogmas.where()}
        except dogmas.SaveError as e:
            return self._save_error(e, "dogmas")

    # --- axioms (the baked-in behavioral rules, editable + revertable) --- #
    def get_axioms(self) -> dict:
        import dogmas
        r = dogmas.read_axioms()
        return {"axioms": r["text"], "version": r["version"], "source": r["source"], **dogmas.where()}

    def set_axioms(self, text: str, version=None) -> dict:
        import dogmas
        try:
            saved = dogmas.set_axioms(text or "", expect=version)
            return {"ok": True, "axioms": saved, "version": dogmas.version(saved), **dogmas.where()}
        except dogmas.SaveError as e:
            return self._save_error(e, "axioms")

    def reset_axioms(self, version=None) -> dict:
        import dogmas
        try:
            return {"ok": True, "axioms": dogmas.reset_axioms(expect=version),
                    "version": dogmas.version(""), **dogmas.where()}
        except dogmas.SaveError as e:
            out = self._save_error(e, "axioms")
            out.setdefault("axioms", dogmas.get_axioms())
            return out

    # --- theme (colorway + custom color overrides) ----------------------- #
    def get_theme(self) -> dict:
        import theme
        return theme.get_theme()

    def set_theme(self, data) -> dict:
        import theme
        return theme.set_theme(data or {})

    # --- system info: memory (loaded models) + context-window usage ------ #
    def system_info(self) -> dict:
        from model_manager import estimate_tokens
        rec = self._manager.active_record()
        hist = self._manager.history
        # The System tab was opened (a js_api worker thread): may ask which card does chat.
        ctx = self._manager.ctx_info(rec, ask=True)
        return {
            "active": self._manager.active_model,
            "context_length": rec.context_length if rec else None,
            "num_ctx": ctx["num_ctx"],
            "ctx_why": ctx["why"],
            "ctx_configured": ctx["configured"],
            "budget_tokens": self._manager.context_budget_tokens(rec) if rec else None,
            "used_tokens": estimate_tokens(hist),
            "msg_count": len(hist),
            "loaded": self._manager.loaded_models(),   # None if Ollama unreachable
            "target": host_link.describe(),
        }

    # --- the host chat runs on ("Running on" switcher) ------------------- #
    def list_targets(self) -> dict:
        """What the switcher lists (This computer, the Mac, paired hosts) + the target."""
        return {"targets": host_link.targets(), "target": host_link.describe(),
                "busy": bool(self._working)}

    def target_info(self, refresh: bool = False) -> dict:
        """Ask the target which card does its chat (one host call, then cached), and
        whether this computer may download models there."""
        host_link.card_info(refresh=bool(refresh))
        host_link.can_download(refresh=bool(refresh))
        return host_link.describe()

    def switch_target(self, node_id: str) -> dict:
        """Run chat on another host. The open conversation stays; the model list, the
        status dot and Settings follow the new host. Works on a daemon thread; the page
        hears targetSwitching, then targetDone."""
        if not isinstance(node_id, str) or not node_id:
            return {"ok": False, "message": "Pick a host from the list."}
        if node_id == host_link.current_id():
            return {"ok": True, "same": True, "state": self._state()}
        # Every check and the claim happen under the same locks prepare_model, the update
        # check and the troubleshooter take, so none of them can start on the old host
        # once the switch has begun.
        with self._warm_lock:
            if self._warm_tag is not None:
                return {"busy": True, "message": "A model is still loading. Switch when it's ready."}
            with self._ulock:
                if self._updates["running"] or self._updates["queue"]:
                    return {"ok": False, "message": f"A model is downloading on {host_link.label()}. "
                                                    "Wait for it to finish or cancel it, then switch."}
                if self._updates["checking"]:
                    return {"ok": False, "message": "Checking for updates — switch when it finishes."}
                if self._diag_running:
                    return {"ok": False, "message": "The troubleshooter is running — switch when it finishes."}
                if self._diag_fixing:
                    return {"ok": False, "message": "The troubleshooter is fixing something — switch when it's done."}
                if not self._try_begin():
                    return {"busy": True}
                self._switching = True
        try:
            threading.Thread(target=self._switch_worker, args=(node_id,), daemon=True).start()
        except Exception:  # noqa: BLE001 - couldn't start the worker: let go again
            self._switching = False
            self._end()
            raise
        return {"started": True}

    def sync_target(self) -> dict:
        """The window got focus: if the AI Suite hub picked another host meanwhile, follow it
        (the choice is shared). One small file read; nothing runs in between."""
        sid = host_link.selected_elsewhere()
        if not sid or self._working or self._warm_tag is not None:
            return {"changed": False}
        r = self.switch_target(sid)
        return {"changed": bool(r.get("started")), "id": sid}

    def _switch_worker(self, node_id: str) -> None:
        res = {"ok": False, "message": ""}
        try:
            row = next((t for t in host_link.targets() if t["id"] == node_id), None)
            self._js("targetSwitching", {"id": node_id, "label": row["label"] if row else node_id})
            ok, msg = host_link.switch(node_id)     # stops this computer's engine / closes the tunnel
            if not ok:
                res["message"] = msg
                return
            cok, cmsg = host_link.connect(wait=8.0)  # the Mac: its tunnel; elsewhere nothing starts
            registry = build_model_registry(reconcile=True)
            self._registry = registry
            self._manager.retarget(registry)
            self._last_usage = None
            with self._ulock:
                self._updates = _empty_updates()
            note = ""
            if not cok:
                note = f" — can't reach its models yet ({cmsg})"
            elif registry.ollama_reachable is False:
                note = " — can't reach its models right now"
            res = {"ok": True, "message": f"Now running on {host_link.label()}{note}"}
            # Coming back to a host reads its axioms / dogmas again: they may have been
            # changed from another computer while this app was elsewhere.
            host_link.forget_cache(host_link.current_id())
            threading.Thread(target=host_link.prefetch, args=(_seed_files(),), daemon=True).start()
        except Exception as e:  # noqa: BLE001 - a failed switch must never wedge the app
            res = {"ok": False, "message": f"Couldn't switch hosts: {e}"}
        finally:
            with self._ulock:
                self._switching = False
            self._end()
            try:
                res["state"] = self._state()
            except Exception:  # noqa: BLE001
                pass
            self._js("targetDone", res)
            self._js("updatesState", self._updates_payload())
            if res.get("ok"):
                threading.Thread(target=self._push_target_info, daemon=True).start()

    def _push_target_info(self) -> None:
        try:
            self._js("targetInfo", self.target_info())
        except Exception:  # noqa: BLE001
            pass

    # --- conversations ---------------------------------------------------- #
    def list_conversations(self) -> dict:
        return {
            "conversations": self._store.list(),
            "current": self._conv.id if self._conv else None,
        }

    def new_chat(self) -> dict:
        """Start a fresh, empty thread. Nothing is written until the first turn
        is sent (auto-titled from that message)."""
        if self._working:
            return {"busy": True}
        self._conv = None
        self._manager.reset_history([])
        self._chat_usage = _empty_usage()
        self._last_usage = None
        return {"ok": True, "usage": self._usage_payload()}

    def load_conversation(self, conv_id: str) -> dict:
        """Open a saved thread: swap manager.history to its snapshot, restore its
        mode + reasoning, return its transcript, and switch model if needed.
        Threads never bleed history: each owns its own message list."""
        if self._working:
            return {"busy": True}
        conv = self._store.load(conv_id)
        if not conv:
            return {"ok": False, "error": "not found"}
        self._conv = conv
        # Each thread owns its own history snapshot; swapping it in is what keeps
        # follow-ups scoped to this thread (SwitchingAgent.run(reset=False)).
        self._manager.reset_history(list(conv.messages))
        if conv.mode:
            self._mode = _safe_mode(conv.mode)
        # A thread remembers its effort; old threads (no value) keep the current one.
        if conv.reasoning_depth:
            self._manager.set_effort(normalize_effort(conv.reasoning_depth), persist=False)
        self._chat_usage = {**_empty_usage(), **(conv.usage or {})}
        self._last_usage = None
        resp = {
            "ok": True,
            "id": conv.id,
            "title": conv.title,
            "mode": self._mode.value,
            "effort": self._manager.effort,
            "model": conv.model,
            "active": self._manager.active_model,
            "turns": self._transcript(conv.messages),
            "usage": self._usage_payload(),
        }
        # Point at the thread's model WITHOUT loading it: browsing chats must not
        # trigger loads. It loads when the user starts typing or sends (and only
        # if it isn't loaded already). A model that's gone keeps the current one.
        if conv.model and conv.model != self._manager.active_model:
            res = self._manager.switch_to(conv.model, warm=False)
            if not res.ok:
                resp["model_note"] = res.message
            resp["active"] = self._manager.active_model
        return resp

    def rename_conversation(self, conv_id: str, title: str) -> dict:
        # Guard on the single-run lock like new_chat/load_conversation: renaming
        # touches store state and (for the open thread) self._conv, so it must
        # not race a run or a model warm (which holds _working without the JS
        # sidebar lock).
        if self._working:
            return {"busy": True}
        title = (title or "").strip() or "Untitled"
        self._store.rename(conv_id, title)
        if self._conv and self._conv.id == conv_id:
            self._conv.title = title
        return {"ok": True, "conversations": self._store.list()}

    def delete_conversation(self, conv_id: str) -> dict:
        # Guard on the single-run lock: delete mutates shared engine state
        # (reset_history + self._conv) and must not run concurrently with a run
        # or a model warm (_do_switch holds _working WITHOUT setting the JS
        # sidebar-busy class, so the CSS click-block alone is not sufficient).
        if self._working:
            return {"busy": True}
        self._store.delete(conv_id)
        cleared = False
        if self._conv and self._conv.id == conv_id:
            self._conv = None
            self._manager.reset_history([])
            self._chat_usage = _empty_usage()
            self._last_usage = None
            cleared = True
        return {
            "ok": True,
            "conversations": self._store.list(),
            "current": self._conv.id if self._conv else None,
            "cleared": cleared,
        }

    def send_message(self, text: str, run_id: str, attachments=None) -> dict:
        """Run one agent turn for `text` WITH MEMORY (reset=False) so follow-ups
        remember the thread. The DOM containers for this run were created by JS
        under `run_id` before this call. Executes on a daemon thread so the UI
        stays responsive. `attachments` = files and pictures dropped into the
        composer (the page's list; attachments.py reads them on the worker)."""
        items = attachments if isinstance(attachments, list) else []
        if (not text or not text.strip()) and not items:
            return {"ok": False, "error": "empty"}
        text = text or ""
        if not self._try_begin():
            return {"busy": True}
        self._run_id = run_id
        # Create the per-run cancel Event BEFORE spawning the worker (and before
        # JS reveals the Stop button) so a very fast Stop click always finds THIS
        # run's live Event rather than a stale None from the previous run.
        cancel = threading.Event()
        self._cancel = cancel
        threading.Thread(
            target=self._run_agent, args=(text, run_id, cancel, items), daemon=True
        ).start()
        return {"status": "started"}

    def resolve_confirm(self, cid: str, approved: bool) -> bool:
        """UI-thread callback for the approve/deny card; unblocks the agent."""
        with self._lock:
            slot = self._pending.get(cid)
        if slot is not None:
            slot["approved"] = bool(approved)
            slot["event"].set()
        return True

    def cancel_run(self) -> bool:
        """The UI's 'Stop' control. TWO things, so a run ends promptly no matter
        where it is parked:
          1. Signal the engine's per-run cancel Event -> the loop returns STOPPED
             at the next poll (between steps, after the model turn, before each
             tool call), killing an in-flight run_shell and aborting Ollama
             generation between chunks.
          2. Force-deny every pending confirm so a thread parked in the approve/
             deny gate unblocks (and _handle_call then re-checks cancel and skips
             execution). Either way run() returns and _end() clears _working."""
        c = self._cancel
        if c is not None:
            c.set()
        with self._lock:
            slots = list(self._pending.values())
        for slot in slots:
            slot["approved"] = False
            slot["event"].set()
        return True

    # ===================================================================== #
    # Worker-thread internals
    # ===================================================================== #
    def _do_switch(self, tag: str) -> None:
        # The page shows a loading card whose progress bar runs on the model's
        # expected load time (learned from past switches); switchDone settles it.
        done = {"ok": False, "message": ""}
        t0 = time.monotonic()
        try:
            try:
                rec = self._registry.get(tag)
                local = bool(rec and rec.provider == "ollama")
                resident = local and self._manager.is_resident(tag)
                self._js("switchStart", {
                    "tag": tag,
                    "name": rec.human_name if rec else tag,
                    "gb": rec.approx_ram_gb if local else 0,
                    "resident": resident,
                    "expected_s": self._registry.expected_load_s(rec)
                                  if local and not resident else 0.6,
                })
                result = self._manager.switch_to(tag)
                self._js("modelStatus", result.message)
                done = {"ok": result.ok, "message": result.message}
                if result.ok and result.loaded and not resident:
                    self._registry.record_load(rec.tag, time.monotonic() - t0)
            except Exception as e:
                done["message"] = f"switch failed: {type(e).__name__}: {e}"
                self._js("modelStatus", done["message"])
        finally:
            done["elapsed_s"] = round(time.monotonic() - t0, 1)
            self._js("switchDone", done)
            # ALWAYS re-sync the dropdown to what is actually active (a fallback
            # or the unchanged prior model) and release the guard. setActiveModel
            # is also the UI's "switch done" signal that re-enables the controls
            # AND reconfigures the reasoning-depth control for the new model, so
            # it must fire on every path.
            self._js("setActiveModel", self._manager.active_model or "")
            self._js("usageUpdate", self._usage_payload())
            if self._conv is not None and self._manager.active_model:
                self._conv.model = self._manager.active_model
                self._save_conv()
            self._end()

    def _printer(self, log) -> None:
        """Called FROM the agent thread for every StepLog. Marshal to the DOM.

        NOTE: self._run_id is safe to read here ONLY because runs are strictly
        serialized by the _working guard and every printer/confirm callback fires
        during agent.run() (which returns before _end() reopens the gate). If the
        single-run invariant is ever relaxed, thread run_id through a per-run
        closure (functools.partial) instead of this shared attribute."""
        self._js("appendLog", self._run_id, log.kind, log.text)

    # Safety net: auto-deny a sensitive gate if the user never answers within this
    # many seconds. Prevents a permanently parked agent thread (and a bricked app
    # with _working stuck True) if the approval card silently fails to render.
    _CONFIRM_TIMEOUT = 900.0  # 15 minutes

    def _confirm(self, prompt: str) -> bool:
        """Called FROM the agent thread for a sensitive tool call. Push an inline
        approval card and BLOCK until the user clicks (or the window closes).

        FOUR guaranteed escape paths, so this can never park the thread forever:
          1. resolve_confirm() / cancel_run() from the UI sets the event.
          2. _on_closing() sets the event with approved=False on window close.
          3. a bounded safety timeout auto-denies, AND if the card push itself
             fails (evaluate_js raised / element missing) we auto-deny at once so
             the user is never asked to click a button that isn't there.
          4. Stop signals the engine cancel Event too; after this gate returns,
             _handle_call re-checks cancel and skips execution."""
        cid = f"c{next(self._ids)}"
        event = threading.Event()
        slot = {"event": event, "approved": False}
        with self._lock:
            self._pending[cid] = slot

        pushed = self._js("showApproval", self._run_id, cid, prompt)
        if not pushed:
            # The approval card never made it to the DOM -> no buttons will ever
            # appear. Fail safe (deny) instead of blocking forever.
            self._js("appendLog", self._run_id, "system",
                     "[gate] approval card failed to render — auto-denied")
            with self._lock:
                self._pending.pop(cid, None)
            return False

        # Wake periodically so a window-close (which sets the event via
        # _on_closing) or a normal resolve both release us promptly; give up
        # (auto-deny) after _CONFIRM_TIMEOUT so a lost card can't park us.
        deadline = self._CONFIRM_TIMEOUT
        while not event.wait(0.25):
            if self._closing:
                slot["approved"] = False
                break
            deadline -= 0.25
            if deadline <= 0:
                slot["approved"] = False
                self._js("appendLog", self._run_id, "system",
                         "[gate] approval timed out — auto-denied")
                break
        with self._lock:
            self._pending.pop(cid, None)
        return slot["approved"]

    def _run_agent(self, text: str, run_id: str, cancel: threading.Event,
                   items: list | None = None) -> None:
        final = ""
        agent = None
        attached = None
        first = text
        # `cancel` is the per-run Event created synchronously in send_message so
        # a fast Stop always targets THIS run (Events don't reset; the next run
        # gets its own fresh Event).
        try:
            if items:
                attached = self._read_attachments(items, run_id)
                metas = attached.get("meta") or []
                if not text.strip() and metas:
                    first = metas[0].get("name") or "Attachment"
            # Load the selected model now if it isn't in memory yet (lazy loading).
            self._ensure_loaded()
            rec = self._manager.active_record()
            if host_link.lazy_pending() and rec is not None and rec.provider == "ollama":
                # This computer's chat engine couldn't start: say why, plainly.
                final = (f"Chat couldn't start on {host_link.label()}. "
                         f"{self._engine_error or 'Try again, or run the troubleshooter (the status dot).'}")
                return
            agent = SwitchingAgent(
                manager=self._manager,
                router=self._router,
                registry=self._tools,
                mode=self._mode,
                confirm=self._confirm,
                printer=self._printer,
                stream=self._stream,
                on_usage=self._on_usage,
                research=research.get_mode(),
            )
            # reset=False -> CONTINUE this thread's history (memory across turns).
            # cancel=... -> the engine's cooperative Stop. Both are passed only if
            # the live run() accepts them, so run.py / run_interactive.py and an
            # engine without the cancel change keep working unchanged.
            final = self._invoke_run(agent.run, text, reset=False, cancel=cancel,
                                     attached=attached)
        except Exception as e:  # never let a worker crash take down the app
            final = f"[error] {type(e).__name__}: {e}"
        finally:
            stopped = isinstance(final, str) and final.strip() == STOPPED
            # Persist the thread (messages + settings) after the turn, even on a
            # stop/error so partial progress isn't lost. (A turn that never reached
            # the agent adds nothing: don't create an empty saved chat for it.)
            try:
                if agent is not None or self._conv is not None:
                    self._persist_turn(first)
            except Exception:  # noqa: BLE001 - persistence must never brick a run
                pass
            self._cancel = None
            self._end()
            # finishRun renders the markdown answer (unless it already streamed in
            # live) + re-enables the composer.
            streamed = bool(getattr(agent, "final_streamed", False))
            self._js("finishRun", run_id, final or "", "stopped" if stopped else "", streamed)
            # Refresh the sidebar (new/auto-titled/updated thread bubbles to top).
            self._js("conversationsUpdated", self._store.list(),
                     self._conv.id if self._conv else None)
            # The run may have taught us a model's real speed; re-sort the picker.
            self._js("rowsUpdated", self._rows())

    # --- run invocation shim (signature-compatible with old + new engine) - #
    @staticmethod
    def _invoke_run(run_fn, goal: str, *, reset: bool, cancel, attached=None) -> str:
        """Call SwitchingAgent.run, passing `reset`/`cancel` ONLY if this build's
        signature accepts them. Keeps the GUI working against the pre-cancel
        engine (run(goal, reset=True)) and the post-cancel engine
        (run(goal, reset=True, cancel=None))."""
        try:
            params = inspect.signature(run_fn).parameters
        except (TypeError, ValueError):
            params = {}
        kwargs = {}
        if "reset" in params:
            kwargs["reset"] = reset
        if "cancel" in params:
            kwargs["cancel"] = cancel
        if attached and "attached" in params:
            kwargs["attached"] = attached
        return run_fn(goal, **kwargs)

    # --- attachments (drag and drop, paste, the paperclip) ------------------ #
    def _read_attachments(self, items: list, run_id: str) -> dict:
        """Read the dropped files on the worker thread, say plainly in the run's log
        what couldn't be read, and if pictures came along while the selected model
        can't see, move to a model that can (like picking it in the picker)."""
        rec = self._manager.active_record()
        try:
            budget = self._manager.context_budget_tokens(rec) if rec else 8000
        except Exception:  # noqa: BLE001
            budget = 8000
        # Files may fill about 60% of what the model can hold; the rest is the chat.
        max_chars = int(budget * 3.5 * 0.6)
        try:
            attached = attach_mod.prepare(items, max_chars=max_chars)
        except Exception as e:  # noqa: BLE001 - a bad file must never break the run
            self._js("appendLog", run_id, "system", f"Couldn't read the attachments: {e}")
            return {}
        for note in attached.get("notes") or []:
            self._js("appendLog", run_id, "system", note)
        if attached.get("images") and not (rec and rec.vision):
            pick = self._vision_pick()
            was = (rec.human_name if rec else "This model")
            if pick is None:
                self._js("appendLog", run_id, "system",
                         f"{was} can't see pictures, and no model on {host_link.label()} can. "
                         f"The pictures were left out.")
            else:
                res = self._manager.switch_to(pick.tag, warm=False)
                if res.ok:
                    self._js("appendLog", run_id, "system",
                             f"{was} can't see pictures, so {pick.human_name} is reading this message.")
                    self._js("modelChanged", self._manager.active_model)
        return attached

    def _vision_pick(self):
        """The model to read pictures with: the vision model last picked by hand, else
        the fastest one that isn't heavy or the tiny router, else any that can see."""
        seeing = [r for r in self._registry.available() if r.vision]
        if not seeing:
            return None
        same = [r for r in seeing if r.provider == "ollama"] or seeing
        tools = [r for r in same if r.is_tool_capable] or same
        try:
            last = load_prefs().get("vision_model")
        except Exception:  # noqa: BLE001
            last = None
        for r in tools:
            if last and r.tag == last:
                return r

        def rank(r):
            return (r.heavy, "router" in (r.roles or []), -(r.expected_tok_s or 0))
        return sorted(tools, key=rank)[0]

    # --- persistence helpers --------------------------------------------- #
    def _save_conv(self) -> None:
        if self._conv is not None:
            try:
                self._store.save(self._conv)
            except Exception:  # noqa: BLE001
                pass

    def _persist_turn(self, first_text: str) -> None:
        """Snapshot manager.history + settings onto the open thread and save it.
        Creates+auto-titles the thread on the first message of a blank chat."""
        if self._conv is None:
            self._conv = self._store.new(
                title=auto_title(first_text),
                model=self._manager.active_model,
                mode=self._mode.value,
                reasoning_depth=self._manager.effort,
            )
        self._conv.messages = list(self._manager.history)
        self._conv.usage = dict(self._chat_usage)
        self._conv.model = self._manager.active_model
        self._conv.mode = self._mode.value
        self._conv.reasoning_depth = self._manager.effort
        if self._conv.title in ("New chat", "", None):
            self._conv.title = auto_title(first_text)
        self._save_conv()


def _safe_mode(name: str) -> Mode:
    try:
        return parse_mode(name)
    except ValueError:
        return Mode.APPROVE_SENSITIVE


# --------------------------------------------------------------------------- #
# The UI. Raw string so JS backslashes (regex, newline, ) survive verbatim.
# --------------------------------------------------------------------------- #
HTML = r"""
<meta charset="utf-8">
<meta http-equiv="Content-Security-Policy"
      content="default-src 'none'; script-src 'unsafe-inline' 'unsafe-eval';
               style-src 'unsafe-inline'; img-src data:; font-src 'self' data:;
               connect-src 'none'">
<style>
  :root{
    --bg:#1f1e1d; --panel:#262523; --panel2:#2f2e2b; --line:#3a3835;
    --ink:#ecece9; --muted:#a6a29b; --faint:#7c7871;
    --accent:#d97757; --accent-ink:#fff;
    --user:#34322f; --chip:#232221; --gate:#3a2f22; --gate-line:#c9924e;
    --ok:#5fb87a; --bad:#e0665f;
    --mono:"SFMono-Regular",Consolas,"Liberation Mono",Menlo,monospace;
    --sans:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Helvetica,Arial,sans-serif;
  }
  *{box-sizing:border-box}
  html,body{margin:0;height:100%}
  body{background:var(--bg);color:var(--ink);font-family:var(--sans);
    font-size:15px;line-height:1.6;display:flex;flex-direction:row;height:100vh}

  /* Sidebar (conversations) */
  .sidebar{flex:none;width:250px;background:var(--panel);
    border-right:1px solid var(--line);display:flex;flex-direction:column;height:100vh}
  .sidebar.busy{pointer-events:none;opacity:.55}
  .newchat{margin:12px;padding:9px 12px;border:1px solid var(--line);border-radius:9px;
    background:var(--panel2);color:var(--ink);font-size:13px;font-weight:600;cursor:pointer;
    font-family:var(--sans)}
  .newchat:hover{border-color:#55524d}
  .newchat:disabled{opacity:.5;cursor:default}
  .sbhead{padding:6px 16px 4px;color:var(--faint);font-size:11px;
    text-transform:uppercase;letter-spacing:.6px}
  .threads{flex:1;overflow-y:auto;padding:2px 8px 12px}
  .dogmas{border-top:1px solid var(--line);padding:6px 8px 10px;flex-shrink:0}
  .dogmas textarea{width:100%;box-sizing:border-box;height:110px;resize:vertical;
    margin-top:4px;background:var(--panel2);color:var(--ink);
    border:1px solid var(--line);border-radius:8px;padding:8px;
    font-family:var(--sans);font-size:12px;line-height:1.45;outline:none}
  .dogmas textarea:focus{border-color:#55524d}
  .thread{display:flex;align-items:center;gap:6px;padding:8px 9px;border-radius:8px;
    cursor:pointer;color:var(--muted);font-size:13px}
  .thread:hover{background:var(--panel2)}
  .thread.active{background:var(--user);color:var(--ink)}
  .thread .t-title{flex:1;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;outline:none}
  .thread .t-title.editing{white-space:normal;overflow:visible;background:#0004;
    border-radius:4px;padding:1px 4px}
  .thread .t-del{flex:none;border:0;background:transparent;color:var(--faint);cursor:pointer;
    font-size:13px;padding:0 5px;border-radius:5px;min-width:22px}
  .thread .t-del:hover{color:var(--bad)}

  /* Main column */
  .main{flex:1;display:flex;flex-direction:column;min-width:0;height:100vh}

  /* Top bar */
  .top{display:flex;align-items:center;gap:14px;padding:10px 18px;
    background:var(--panel);border-bottom:1px solid var(--line);flex:none}
  .brand{font-weight:600;letter-spacing:.2px;margin-right:auto;min-width:0;
    white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
  .top>*:not(.brand){flex:none}
  #projectName{display:inline-block;max-width:140px;overflow:hidden;
    text-overflow:ellipsis;vertical-align:bottom}
  .brand .dim{color:var(--faint);font-weight:400}
  .ctl{display:flex;align-items:center;gap:6px;font-size:13px;color:var(--muted)}
  #model{max-width:210px}
  .ctl button{appearance:none;background:var(--panel2);color:var(--ink);
    border:1px solid var(--line);border-radius:7px;padding:6px 10px;
    font-size:13px;font-family:var(--sans);cursor:pointer;white-space:nowrap}
  .ctl button:hover{border-color:var(--muted)}
  select{appearance:none;background:var(--panel2);color:var(--ink);
    border:1px solid var(--line);border-radius:7px;padding:6px 26px 6px 9px;
    font-size:13px;font-family:var(--sans);cursor:pointer;max-width:340px;
    background-image:linear-gradient(45deg,transparent 50%,var(--muted) 50%),
      linear-gradient(135deg,var(--muted) 50%,transparent 50%);
    background-position:calc(100% - 15px) 52%,calc(100% - 10px) 52%;
    background-size:5px 5px,5px 5px;background-repeat:no-repeat}
  select:disabled{opacity:.5;cursor:default}
  .dot{width:10px;height:10px;border-radius:50%;background:var(--bad);
    box-shadow:0 0 0 3px rgba(224,102,95,.15);cursor:default}
  .dot.ok{background:var(--ok);box-shadow:0 0 0 3px rgba(95,184,122,.15)}

  /* "Running on" host switcher (top bar) */
  .hostsw{position:relative}
  .host-btn{display:flex;align-items:center;gap:5px;background:var(--panel2);color:var(--ink);
    border:1px solid var(--line);border-radius:8px;padding:5px 10px;font-size:12.5px;
    font-family:var(--sans);cursor:pointer;white-space:nowrap;max-width:240px}
  .host-btn:hover{border-color:var(--muted)}
  .host-btn:disabled{opacity:.55;cursor:default}
  .host-btn .k{color:var(--muted)}
  .host-btn b{font-weight:600;overflow:hidden;text-overflow:ellipsis;min-width:0}
  .host-btn .chev{color:var(--faint);font-size:10px}
  .host-btn.loading b{opacity:.6}
  @media (max-width:1180px){ .host-btn .k{display:none} .brand .dim{display:none} }
  .hostmenu{position:absolute;top:calc(100% + 8px);left:0;width:310px;z-index:56;background:var(--panel);
    border:1px solid var(--line);border-radius:12px;padding:6px;box-shadow:0 18px 50px #000a;
    display:none;font-family:var(--sans)}
  .hostmenu.show{display:block;animation:pop .14s ease-out}
  .h-row{display:flex;align-items:flex-start;gap:10px;padding:8px 10px;border-radius:9px;
    cursor:pointer;outline:none}
  .h-row:hover,.h-row:focus-visible{background:var(--panel2)}
  .h-row.active{background:var(--user)}
  .h-main{flex:1;min-width:0}
  .h-name{color:var(--ink);font-size:13px}
  .h-sub{color:var(--muted);font-size:11.5px;line-height:1.35}
  .h-check{flex:none;width:14px;color:var(--accent);text-align:center;font-size:13px}
  .h-foot{color:var(--faint);font-size:11px;line-height:1.4;padding:7px 10px 4px;
    border-top:1px solid var(--line);margin-top:4px}
  .wherenote{color:var(--faint);font-size:11.5px;margin-left:8px}

  /* Banner */
  .banner{display:none;align-items:center;gap:12px;margin:12px auto 0;
    max-width:760px;width:calc(100% - 36px);background:var(--gate);
    border:1px solid var(--gate-line);border-radius:10px;padding:11px 14px;
    font-size:13px;color:var(--ink)}
  .banner.show{display:flex}
  .banner code{font-family:var(--mono);background:#0003;padding:2px 6px;
    border-radius:5px;color:var(--ink);user-select:all}
  .banner .sp{margin-left:auto;display:flex;gap:8px}
  .banner button{background:var(--gate-line);color:#241c12;border:0;
    border-radius:6px;padding:5px 11px;font-size:12px;font-weight:600;cursor:pointer}
  .banner button.ghost{background:transparent;color:var(--ink);border:1px solid #ffffff33}

  /* Transcript */
  .scroll{flex:1;overflow-y:auto}
  .col{max-width:760px;margin:0 auto;padding:26px 18px 40px;width:100%}
  .empty{color:var(--faint);text-align:center;margin-top:16vh;font-size:15px}
  .empty h1{font-weight:600;font-size:22px;color:var(--muted);margin:0 0 6px}

  .turn{margin:22px 0}
  .user{display:flex;flex-direction:column;align-items:flex-end;gap:6px}
  .user .bubble{background:var(--user);border:1px solid var(--line);
    border-radius:14px 14px 4px 14px;padding:10px 14px;max-width:80%;
    white-space:pre-wrap;word-wrap:break-word}

  .asst{display:flex;flex-direction:column;gap:10px}
  .logs{display:flex;flex-direction:column;gap:6px}
  .answer :first-child{margin-top:0}
  .answer :last-child{margin-bottom:0}

  /* Log line kinds */
  .l-system{color:var(--faint);font-size:12px;font-family:var(--mono)}
  .l-brain{color:var(--muted);font-style:italic;white-space:pre-wrap;
    border-left:2px solid var(--line);padding-left:12px}
  .l-gate{background:var(--gate);border:1px solid var(--gate-line);
    border-radius:9px;padding:9px 12px;font-family:var(--mono);font-size:12.5px;
    color:var(--ink);white-space:pre-wrap;word-break:break-word}
  details.chip{background:var(--chip);border:1px solid var(--line);
    border-radius:9px;overflow:hidden}
  details.chip>summary{cursor:pointer;list-style:none;padding:7px 11px;
    font-family:var(--mono);font-size:12.5px;color:var(--muted);
    display:flex;align-items:center;gap:8px;user-select:none}
  details.chip>summary::-webkit-details-marker{display:none}
  details.chip>summary .tag{color:var(--accent);font-weight:600}
  details.chip>summary .car{margin-left:auto;color:var(--faint);
    transition:transform .12s}
  details.chip[open]>summary .car{transform:rotate(90deg)}
  details.chip pre{margin:0;padding:10px 12px;border-top:1px solid var(--line);
    background:#1b1a19;font-family:var(--mono);font-size:12px;color:#d8d4ce;
    white-space:pre-wrap;word-break:break-word;max-height:340px;overflow:auto}
  /* Thinking block: dim, collapsed by default, like Claude's thinking. */
  details.chip.think{background:var(--chip)}
  details.chip.think>summary{color:var(--muted)}
  details.chip.think>summary .tag{color:var(--muted);font-weight:600}
  details.chip.think pre{color:var(--muted);background:var(--panel2)}

  /* Approval card */
  .approve{background:var(--gate);border:1px solid var(--gate-line);
    border-radius:11px;padding:13px 15px}
  .approve .h{font-weight:600;color:var(--ink);margin-bottom:4px}
  .approve .p{font-family:var(--mono);font-size:12.5px;color:var(--ink);
    white-space:pre-wrap;word-break:break-word;margin-bottom:11px}
  .approve .btns{display:flex;gap:9px}
  .approve button{border:0;border-radius:7px;padding:7px 16px;font-size:13px;
    font-weight:600;cursor:pointer}
  .approve .yes{background:var(--ok);color:#0d2114}
  .approve .no{background:transparent;color:var(--ink);border:1px solid #ffffff40}
  .approve.done{opacity:.55;pointer-events:none}
  .approve.done .btns{display:none}
  .approve .verdict{font-size:12.5px;color:var(--ink);display:none}
  .approve.done .verdict{display:block}

  /* Markdown */
  .answer p{margin:.6em 0}
  .answer h1,.answer h2,.answer h3,.answer h4{margin:1em 0 .4em;line-height:1.3}
  .answer h1{font-size:20px}.answer h2{font-size:18px}.answer h3{font-size:16px}
  .answer ul,.answer ol{margin:.5em 0;padding-left:1.5em}
  .answer li{margin:.2em 0}
  .answer code{font-family:var(--mono);font-size:.88em;background:#00000038;
    padding:1px 5px;border-radius:4px}
  .answer pre.cb{background:var(--chip);border:1px solid var(--line);
    border-radius:9px;padding:12px 14px;overflow:auto;margin:.7em 0}
  .answer pre.cb code{background:none;padding:0;font-size:12.5px;color:var(--ink)}
  .answer blockquote{margin:.6em 0;padding:2px 14px;border-left:3px solid var(--line);
    color:var(--muted)}
  .answer a{color:var(--accent)}
  .answer hr{border:0;border-top:1px solid var(--line);margin:1em 0}

  /* spinner */
  .spin{display:inline-block;width:13px;height:13px;border:2px solid var(--line);
    border-top-color:var(--accent);border-radius:50%;animation:sp .7s linear infinite;
    vertical-align:-2px;margin-right:7px}
  @keyframes sp{to{transform:rotate(360deg)}}
  .working{color:var(--faint);font-size:12.5px;font-family:var(--mono)}
  .stopped{color:var(--gate-line);font-size:12.5px;font-family:var(--mono);font-weight:600}

  /* Composer: Claude-style box, toolbar row (effort + model + send) inside */
  .composer{flex:none;background:var(--bg);position:relative;z-index:20}
  .cwrap{max-width:760px;margin:0 auto;padding:8px 18px 4px}
  .cbox2{background:var(--panel2);border:1px solid var(--line);border-radius:16px;
    padding:10px 10px 8px 12px;box-shadow:0 3px 18px #0000002e;transition:border-color .15s}
  .cbox2:focus-within{border-color:#57534d}
  textarea{flex:1;resize:none;background:var(--panel2);color:var(--ink);
    border:1px solid var(--line);border-radius:12px;padding:11px 14px;
    font-family:var(--sans);font-size:15px;line-height:1.5;max-height:200px;
    overflow-y:auto;outline:none}
  textarea:focus{border-color:#55524d}
  textarea:disabled{opacity:.6}
  .send{flex:none;width:40px;height:40px;border-radius:11px;border:0;
    background:var(--accent);color:var(--accent-ink);cursor:pointer;
    font-size:17px;display:flex;align-items:center;justify-content:center}
  .send:disabled{background:var(--line);color:var(--faint);cursor:default}
  .stop{flex:none;height:40px;border-radius:11px;border:1px solid var(--gate-line);
    background:transparent;color:var(--ink);cursor:pointer;font-size:13px;
    font-weight:600;padding:0 14px;display:none}
  .stop.show{display:flex;align-items:center}
  .hint{max-width:760px;margin:0 auto;padding:0 18px 10px;color:var(--faint);
    font-size:11.5px;text-align:center}

  ::-webkit-scrollbar{width:11px;height:11px}
  ::-webkit-scrollbar-thumb{background:#4a4844;border-radius:6px;
    border:3px solid transparent;background-clip:content-box}
  /* Themes modal */
  .iconbtn{appearance:none;background:transparent;border:0;font-size:16px;
    cursor:pointer;padding:2px 5px;border-radius:6px}
  .iconbtn:hover{background:var(--panel2)}
  .modal{position:fixed;inset:0;background:#0009;align-items:center;
    justify-content:center;z-index:60}
  .modalcard{background:var(--panel);border:1px solid var(--line);border-radius:14px;
    padding:18px 20px;width:540px;max-width:92vw;max-height:86vh;overflow:auto;
    box-shadow:0 22px 64px #000a}
  .modalhead{display:flex;align-items:center;justify-content:space-between;
    color:var(--ink);font-size:15px}
  .modalhead .x,.modalhead .ghost{background:transparent;border:0;color:var(--muted);
    cursor:pointer;font-size:13px}
  .modalhead .x:hover,.modalhead .ghost:hover{color:var(--ink)}
  .themegrid{display:grid;grid-template-columns:repeat(2,1fr);gap:10px;margin-top:12px}
  .themecard{border:1px solid var(--line);border-radius:10px;padding:11px;
    cursor:pointer;background:var(--panel2)}
  .themecard:hover{border-color:var(--muted)}
  .themecard.active{border-color:var(--accent);box-shadow:inset 0 0 0 2px var(--accent)}
  .themecard .sw{display:flex;gap:5px;margin-bottom:8px}
  .themecard .dot2{width:17px;height:17px;border-radius:5px;border:1px solid #0005}
  .themecard .tn{color:var(--ink);font-size:13px}
  .customrow{display:flex;flex-wrap:wrap;gap:15px;margin-top:11px}
  .cust{display:flex;align-items:center;gap:6px;color:var(--muted);font-size:12px}
  .cust input[type=color]{width:30px;height:24px;border:1px solid var(--line);
    border-radius:5px;background:none;cursor:pointer;padding:0}
  .tabs{display:flex;gap:4px;border-bottom:1px solid var(--line);margin-top:12px}
  .tab{background:transparent;border:0;border-bottom:2px solid transparent;
    color:var(--muted);padding:8px 12px;cursor:pointer;font-size:13px;
    font-family:var(--sans)}
  .tab:hover{color:var(--ink)}
  .tab.active{color:var(--ink);border-bottom-color:var(--accent)}
  .tabpane{padding-top:14px}
  .hint{color:var(--faint);font-size:12px;margin-bottom:8px;line-height:1.45}
  #tab-dogmas textarea,#tab-axioms textarea{width:100%;box-sizing:border-box;
    height:300px;resize:vertical;background:var(--panel2);color:var(--ink);
    border:1px solid var(--line);border-radius:8px;padding:10px;
    font-family:var(--mono);font-size:12.5px;line-height:1.5;outline:none}
  #tab-dogmas textarea:focus,#tab-axioms textarea:focus{border-color:#55524d}
  button.danger{background:transparent;color:var(--bad);border:1px solid var(--bad);
    border-radius:7px;padding:6px 12px;cursor:pointer;font-size:13px;
    font-family:var(--sans)}
  button.danger:hover{background:var(--bad);color:#fff}
  .sysinfo{margin-top:8px;font-size:13px}
  .srow{display:flex;justify-content:space-between;gap:12px;padding:6px 2px;
    border-bottom:1px solid var(--line)}
  .srow .sk{color:var(--muted)}
  .srow .sv{color:var(--ink);text-align:right;font-family:var(--mono);font-size:12px}
  .sysinfo .bar{height:8px;background:var(--panel2);border:1px solid var(--line);
    border-radius:5px;overflow:hidden;margin:9px 0}
  .sysinfo .fill{height:100%;background:var(--accent);transition:width .3s}
  .sysinfo .note{color:var(--faint);font-size:12px;padding:6px 2px}
  /* composer internals */
  #ta{display:block;width:100%;background:transparent;border:0;border-radius:0;
    padding:3px 4px 8px;max-height:220px}
  .ctools{display:flex;align-items:center;gap:8px}
  .ctools .grow{flex:1}
  .ctools .send{width:34px;height:34px;border-radius:10px;font-size:16px}
  .ctools .stop{height:34px;border-radius:10px}

  /* attachments: paperclip, the tray above the text box, the sent row, drop overlay */
  .attach{flex:none;width:32px;height:32px;border-radius:9px;border:0;background:transparent;
    color:var(--muted);cursor:pointer;display:flex;align-items:center;justify-content:center;padding:0}
  .attach:hover{background:#8881;color:var(--ink)}
  .attach:disabled{opacity:.45;cursor:default}
  .atray{display:none;flex-wrap:wrap;gap:8px;padding:2px 2px 10px}
  .atray.show{display:flex}
  .att{position:relative;display:flex;align-items:center;gap:9px;height:52px;max-width:240px;
    padding:6px 28px 6px 6px;border:1px solid var(--line);border-radius:11px;background:var(--panel)}
  .att.pic{width:52px;padding:0;overflow:hidden}
  .att.pic img{width:100%;height:100%;object-fit:cover;display:block}
  .att-ic{flex:none;width:38px;height:38px;border-radius:8px;background:var(--accent);
    color:var(--accent-ink);font:600 10px/38px var(--sans);text-align:center;letter-spacing:.3px;overflow:hidden}
  .att-tx{min-width:0}
  .att-nm{font-size:12.5px;color:var(--ink);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
  .att-sz{font-size:11.5px;color:var(--muted);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
  .att.reading .att-sz{color:var(--faint)}
  .att.err,.att.warn{border-color:var(--gate-line)}
  .att.err .att-sz,.att.warn .att-sz{color:var(--gate-line)}
  .att-x{position:absolute;top:3px;right:3px;width:20px;height:20px;border-radius:50%;border:0;
    background:#000b;color:#fff;font-size:13px;line-height:20px;padding:0;cursor:pointer;opacity:.85}
  .att.pic .att-x{opacity:0}
  .att.pic:hover .att-x,.att-x:focus-visible{opacity:.95}
  .anote{width:100%;font-size:11.5px;color:var(--muted);padding:0 2px}
  .uatt{display:flex;flex-wrap:wrap;justify-content:flex-end;gap:8px;max-width:80%}
  .uatt img{max-height:150px;max-width:220px;border-radius:12px;border:1px solid var(--line);display:block}
  .uatt .att{padding-right:10px}
  .dropzone{position:fixed;inset:0;z-index:90;display:none;align-items:center;justify-content:center;
    background:#0007;pointer-events:none}
  .dropzone.show{display:flex}
  .dz-card{border:2px dashed var(--accent);border-radius:18px;background:var(--panel);color:var(--ink);
    padding:28px 40px;text-align:center;font-size:16px;box-shadow:0 22px 64px #000a;max-width:86vw}
  .dz-card span{display:block;color:var(--muted);font-size:12.5px;margin-top:6px}

  /* Effort ("smartness") scale */
  .effort{position:relative;display:flex;align-items:center;gap:9px;padding:4px 9px;
    border-radius:9px;color:var(--muted);font-size:12.5px;user-select:none;outline:none}
  .effort:hover,.effort:focus-visible{background:#ffffff0a}
  .e-track{position:relative;width:96px;height:16px;cursor:pointer;touch-action:none}
  .e-line,.e-fill{position:absolute;left:0;top:7px;height:2px;border-radius:2px}
  .e-line{right:0;background:var(--line)}
  .e-fill{background:var(--accent);transition:width .18s ease}
  .e-stop{position:absolute;top:3px;width:10px;height:10px;margin-left:-5px;padding:0;
    border-radius:50%;border:2px solid var(--line);background:var(--panel2);cursor:pointer;
    transition:transform .15s,background .15s,border-color .15s}
  .e-stop:nth-of-type(1){left:0}.e-stop:nth-of-type(2){left:25%}
  .e-stop:nth-of-type(3){left:50%}.e-stop:nth-of-type(4){left:75%}
  .e-stop:nth-of-type(5){left:100%}
  .e-stop.on{border-color:var(--accent);background:var(--accent)}
  .e-stop.cur{transform:scale(1.35);box-shadow:0 0 0 3px #0000003d}
  .e-stop:hover{transform:scale(1.35)}
  .e-val{min-width:62px;color:var(--ink);font-weight:600}
  .effort[data-level=max] .e-val{color:var(--accent)}
  .effort[data-level=max] .e-stop.cur{box-shadow:0 0 0 3px #0000003d,0 0 10px var(--accent)}
  .e-tip{position:absolute;bottom:calc(100% + 8px);left:0;white-space:nowrap;
    background:var(--panel);border:1px solid var(--line);border-radius:8px;
    padding:6px 10px;font-size:12px;color:var(--ink);box-shadow:0 8px 24px #0007;
    pointer-events:none;opacity:0;transform:translateY(3px);transition:opacity .12s,transform .12s}
  .e-tip.show{opacity:1;transform:none}

  /* Model picker (Gemini-style menu, fastest first) */
  .picker{position:relative}
  .pick-btn{display:flex;align-items:center;gap:7px;max-width:250px;background:transparent;
    color:var(--ink);border:1px solid transparent;border-radius:9px;padding:6px 9px;
    font-family:var(--sans);font-size:13px;cursor:pointer}
  .pick-btn:hover{background:#ffffff0a;border-color:var(--line)}
  .pick-btn:disabled{opacity:.5;cursor:default;background:transparent;border-color:transparent}
  .pick-name{white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
  .pick-btn .chev{color:var(--faint);font-size:11px}
  .menu{position:absolute;bottom:calc(100% + 10px);right:0;width:390px;max-height:64vh;
    overflow-y:auto;background:var(--panel);border:1px solid var(--line);border-radius:14px;
    padding:6px;box-shadow:0 18px 50px #000a;z-index:50;display:none;
    transform-origin:bottom right;animation:pop .14s ease-out}
  .menu.show{display:block}
  @keyframes pop{from{opacity:0;transform:translateY(6px) scale(.98)}to{opacity:1;transform:none}}
  .m-head{display:flex;align-items:center;justify-content:space-between;
    padding:8px 10px 6px;color:var(--ink);font-size:13px;font-weight:600}
  .m-head span{color:var(--faint);font-weight:400;font-size:12px}
  .m-head button{background:transparent;border:0;color:var(--muted);cursor:pointer;
    font-size:12px;padding:2px 6px;border-radius:6px}
  .m-head button:hover{color:var(--ink);background:var(--panel2)}
  .m-sec{padding:10px 10px 4px;color:var(--faint);font-size:11px;text-transform:uppercase;
    letter-spacing:.6px}
  .mrow{display:flex;align-items:center;gap:12px;padding:9px 10px;border-radius:10px;
    cursor:pointer;outline:none}
  .mrow:hover,.mrow:focus-visible{background:var(--panel2)}
  .mrow.active{background:var(--user)}
  .mrow.disabled{cursor:default;opacity:.55}
  .mrow.disabled:hover{background:transparent}
  .m-main{flex:1;min-width:0}
  .m-name{color:var(--ink);font-size:13.5px;display:flex;align-items:center;gap:6px;flex-wrap:wrap}
  .m-blurb{color:var(--muted);font-size:12px;line-height:1.35;margin-top:1px}
  .m-blurb code{font-family:var(--mono);font-size:11.5px}
  .m-badge{font-size:10px;font-weight:700;letter-spacing:.4px;text-transform:uppercase;
    padding:1px 6px;border-radius:5px;border:1px solid var(--line);color:var(--faint)}
  .m-badge.heavy{color:var(--gate-line);border-color:var(--gate-line)}
  .skull{font-size:13px;line-height:1;cursor:default}
  .m-side{flex:none;text-align:right;display:flex;flex-direction:column;align-items:flex-end;gap:2px}
  .m-speed{display:flex;align-items:center;gap:6px;font-size:11.5px;color:var(--muted)}
  .bars{display:inline-flex;gap:2px;align-items:flex-end;height:11px}
  .bars i{display:block;width:3px;border-radius:1px;background:var(--line)}
  .bars i:nth-child(1){height:4px}.bars i:nth-child(2){height:6px}
  .bars i:nth-child(3){height:8.5px}.bars i:nth-child(4){height:11px}
  .bars i.on{background:var(--ok)}
  .t2 .bars i.on{background:#b9b25a}.t1 .bars i.on{background:var(--gate-line)}
  .m-rate{color:var(--faint);font-size:11px;font-family:var(--mono)}
  .m-check{flex:none;width:14px;color:var(--accent);font-size:13px;text-align:center}

  /* Heavy-model confirm */
  .modalcard.heavy{width:430px;text-align:left}
  .hv-title{display:flex;align-items:center;gap:10px;font-size:16px;font-weight:600;color:var(--ink)}
  .hv-title .ic{display:inline-flex;align-items:center;justify-content:center;width:28px;
    height:28px;border-radius:8px;background:var(--gate);border:1px solid var(--gate-line);
    color:var(--gate-line);font-size:15px}
  .hv-body{margin:12px 0 6px;color:var(--ink);font-size:14px}
  .hv-detail{color:var(--muted);font-size:12.5px}
  .hv-btns{display:flex;justify-content:flex-end;gap:9px;margin-top:18px}
  .hv-btns button{border-radius:8px;padding:7px 15px;font-size:13px;font-weight:600;
    cursor:pointer;font-family:var(--sans)}
  .hv-btns .ghost{background:transparent;color:var(--ink);border:1px solid var(--line)}
  .hv-btns .primary{background:var(--accent);color:var(--accent-ink);border:0}

  /* Token meter (top bar) */
  .tok{position:relative;display:flex;align-items:center;gap:7px;padding:5px 9px;
    border:1px solid var(--line);border-radius:8px;background:var(--panel2);cursor:pointer;
    font-size:12px;color:var(--muted);font-family:var(--mono);user-select:none}
  .tok:hover{border-color:var(--muted)}
  .tok .ring{width:16px;height:16px;transform:rotate(-90deg)}
  .tok .ring circle{fill:none;stroke-width:2.6}
  .tok .rbg{stroke:var(--line)}
  .tok .rfg{stroke:var(--accent);stroke-linecap:round;transition:stroke-dashoffset .4s,stroke .3s}
  .tok #tokTxt{color:var(--ink)}
  .tok-rate{color:var(--faint)}
  .tok-rate:empty{display:none}
  .tokpop{position:absolute;top:calc(100% + 8px);right:0;width:310px;z-index:55;
    background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:12px 14px;
    box-shadow:0 18px 50px #000a;cursor:default;font-family:var(--sans);display:none}
  .tokpop.show{display:block;animation:pop .14s ease-out}
  .tp-h{color:var(--ink);font-size:12.5px;font-weight:600;margin:10px 0 4px}
  .tp-h:first-child{margin-top:0}
  .tp-r{display:flex;justify-content:space-between;gap:10px;padding:2px 0;font-size:12px}
  .tp-r .k{color:var(--muted)}
  .tp-r .v{color:var(--ink);font-family:var(--mono);font-size:11.5px;text-align:right}
  .tp-bar{height:6px;background:var(--panel2);border:1px solid var(--line);border-radius:4px;
    overflow:hidden;margin:6px 0 4px}
  .tp-bar div{height:100%;background:var(--accent);transition:width .3s}
  .tp-note{color:var(--faint);font-size:11px;margin-top:8px;line-height:1.4}

  /* Troubleshooter */
  .dot{cursor:pointer}
  .diag-steps{border:1px solid var(--line);border-radius:10px;overflow:hidden;margin-top:12px}
  .diag-steps:empty{display:none}
  .diag-step{display:flex;gap:11px;padding:9px 12px;border-bottom:1px solid var(--line);align-items:flex-start}
  .diag-step:last-child{border-bottom:0}
  .diag-step.skip{opacity:.45}
  .diag-step.fail{background:#e0665f14}
  .diag-ic{flex:none;width:18px;text-align:center;font-weight:700;font-size:13px;line-height:20px}
  .diag-ic.ok{color:var(--ok)} .diag-ic.warn{color:var(--gate-line)} .diag-ic.fail{color:var(--bad)}
  .diag-ic.skip{color:var(--faint)}
  .diag-main{flex:1;min-width:0}
  .diag-title{color:var(--ink);font-size:13px}
  .diag-detail{color:var(--muted);font-size:12px;line-height:1.45;margin-top:1px}
  .diag-ms{flex:none;color:var(--faint);font-size:11px;font-family:var(--mono);line-height:20px}
  .diag-verdict{margin-top:12px;padding:11px 13px;border-radius:10px;font-size:13px;line-height:1.5;
    border:1px solid var(--line);background:var(--panel2);color:var(--ink)}
  .diag-verdict:empty{display:none}
  .diag-verdict.fail{border-color:var(--bad)}
  .diag-verdict.ok{border-color:var(--ok)}
  .diag-verdict button{margin-top:9px}

  /* Settings -> Updates */
  #settingsBtn{position:relative}
  #settingsBtn.badge::after{content:"";position:absolute;top:1px;right:1px;width:8px;height:8px;
    border-radius:50%;background:var(--accent);box-shadow:0 0 0 2px var(--panel)}
  .upd-head{display:flex;align-items:center;gap:10px}
  .upd-head .grow{flex:1;min-width:0}
  .upd-title{color:var(--ink);font-size:14px;font-weight:600}
  .upd-sum{color:var(--muted);font-size:12.5px;margin-top:2px}
  .upd-sum.err{color:var(--bad)}
  .ubtn{background:var(--panel2);color:var(--ink);border:1px solid var(--line);border-radius:8px;
    padding:6px 12px;font-size:12.5px;cursor:pointer;font-family:var(--sans);white-space:nowrap}
  .ubtn:hover{border-color:var(--muted)}
  .ubtn.primary{background:var(--accent);color:var(--accent-ink);border-color:transparent}
  .ubtn.small{padding:4px 10px;font-size:12px}
  .ubtn:disabled{opacity:.5;cursor:default}
  .upd-opts{display:flex;flex-direction:column;gap:6px;margin:12px 0;font-size:12.5px;color:var(--ink)}
  .upd-opts label{display:flex;align-items:center;gap:8px;cursor:pointer}
  .upd-opts input{accent-color:var(--accent);width:15px;height:15px;margin:0}
  .upd-actions{display:flex;gap:8px;margin-bottom:10px}
  .upd-actions:empty{display:none}
  .upd-list{border:1px solid var(--line);border-radius:10px;overflow:hidden}
  .upd-list:empty{display:none}
  .upd-row{padding:10px 12px;border-bottom:1px solid var(--line)}
  .upd-row:last-child{border-bottom:0}
  .upd-row.hot{background:var(--panel2)}
  .upd-line{display:flex;align-items:center;gap:12px}
  .upd-main{flex:1;min-width:0}
  .upd-name{color:var(--ink);font-size:13px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
  .upd-tag{color:var(--faint);font-family:var(--mono);font-size:11px;white-space:nowrap;
    overflow:hidden;text-overflow:ellipsis}
  .upd-side{flex:none;display:flex;align-items:center;gap:8px;font-size:12px;color:var(--muted)}
  .pill{padding:2px 9px;border-radius:999px;font-size:11.5px;border:1px solid var(--line);
    color:var(--muted);white-space:nowrap}
  .pill.ok{color:var(--ok);border-color:var(--ok)}
  .pill.new{color:var(--accent);border-color:var(--accent)}
  .pill.bad{color:var(--bad);border-color:var(--bad)}
  .upd-prog{margin-top:8px}
  .upd-bar{height:6px;border-radius:4px;background:var(--bg);border:1px solid var(--line);overflow:hidden}
  .upd-bar div{height:100%;width:0;background:var(--accent);border-radius:4px;transition:width .3s linear}
  .upd-ptext{display:flex;justify-content:space-between;margin-top:4px;color:var(--muted);
    font-size:11.5px;font-family:var(--mono)}
  .upd-server{margin-top:12px;color:var(--muted);font-size:12px;line-height:1.45}
  .upd-server b{color:var(--ink);font-weight:600}
  .upd-note{margin-top:8px;color:var(--faint);font-size:11.5px;line-height:1.45}
  .dsc-bar{display:flex;gap:8px;align-items:center;margin:12px 0 10px}
  .dsc-bar input[type=search]{flex:1;min-width:0;background:var(--panel2);color:var(--ink);
    border:1px solid var(--line);border-radius:8px;padding:7px 10px;font-size:13px;outline:none;
    font-family:var(--sans)}
  .dsc-bar input[type=search]:focus{border-color:var(--muted)}
  .dsc-bar select{padding:6px 24px 6px 9px;font-size:12.5px}
  .dsc-unf{display:flex;align-items:center;gap:5px;font-size:12.5px;color:var(--ink);
    white-space:nowrap;cursor:pointer}
  .dsc-unf input{accent-color:var(--accent);margin:0}
  .dsc-meta{color:var(--faint);font-size:11.5px;margin-top:2px;white-space:nowrap;overflow:hidden;
    text-overflow:ellipsis}
  .dsc-get{display:flex;gap:8px;align-items:center;margin-top:8px}
  .dsc-get select{flex:1;min-width:0;padding:5px 24px 5px 8px;font-size:12px}
  .dsc-get .note{color:var(--muted);font-size:12px}
  .dsc-empty{padding:18px;text-align:center;color:var(--muted);font-size:12.5px}
  .themegroup{grid-column:1/-1;color:var(--faint);font-size:11px;text-transform:uppercase;
    letter-spacing:.6px;margin:8px 0 -2px}

  /* Model-switch loading card (floats above the composer box) */
  .cwrap{position:relative}
  .loadcard{position:absolute;right:18px;bottom:calc(100% - 4px);width:340px;
    background:var(--panel);border:1px solid var(--line);border-radius:13px;
    padding:11px 13px 12px;box-shadow:0 14px 40px #0000004d;z-index:30;
    opacity:0;transform:translateY(8px) scale(.98);pointer-events:none;
    transition:opacity .22s ease,transform .22s ease}
  .loadcard.show{opacity:1;transform:none}
  .lc-top{display:flex;align-items:center;gap:11px}
  .lc-icon{flex:none;width:30px;height:30px;border-radius:9px;background:var(--panel2);
    border:1px solid var(--line);display:flex;align-items:center;justify-content:center}
  .lc-eq{display:flex;align-items:flex-end;gap:2.5px;height:14px}
  .lc-eq i{display:block;width:3px;height:100%;border-radius:2px;background:var(--accent);
    transform-origin:bottom;animation:lceq .9s ease-in-out infinite}
  .lc-eq i:nth-child(2){animation-delay:-.25s}.lc-eq i:nth-child(3){animation-delay:-.5s}
  .lc-eq i:nth-child(4){animation-delay:-.7s}
  @keyframes lceq{0%,100%{transform:scaleY(.25)}50%{transform:scaleY(1)}}
  .lc-check{display:none;color:var(--ok);font-size:16px;font-weight:700}
  .loadcard.ok .lc-eq,.loadcard.err .lc-eq{display:none}
  .loadcard.ok .lc-check{display:block}
  .loadcard.err .lc-check{display:block;color:var(--bad)}
  .lc-text{flex:1;min-width:0}
  .lc-title{color:var(--ink);font-size:13.5px;font-weight:600;white-space:nowrap;
    overflow:hidden;text-overflow:ellipsis}
  .lc-sub{color:var(--muted);font-size:12px;margin-top:1px;white-space:nowrap;
    overflow:hidden;text-overflow:ellipsis}
  .lc-pct{flex:none;color:var(--muted);font-family:var(--mono);font-size:12px;min-width:36px;
    text-align:right}
  .lc-bar{position:relative;height:6px;margin-top:10px;border-radius:4px;overflow:hidden;
    background:var(--panel2);border:1px solid var(--line)}
  .lc-fill{position:absolute;left:0;top:0;bottom:0;width:0;border-radius:4px;
    background:var(--accent);transition:width .25s linear,background .3s}
  .lc-fill::after{content:"";position:absolute;inset:0;
    background:linear-gradient(90deg,transparent 0,#ffffff55 50%,transparent 100%);
    background-size:60px 100%;background-repeat:no-repeat;animation:lcsheen 1.2s linear infinite}
  @keyframes lcsheen{from{background-position:-60px 0}to{background-position:calc(100% + 60px) 0}}
  .loadcard.ok .lc-fill{background:var(--ok)}
  .loadcard.ok .lc-fill::after,.loadcard.err .lc-fill::after{animation:none;background:none}
  .loadcard.err .lc-fill{background:var(--bad)}
  .pick-btn.loading .bars i{animation:lceq .9s ease-in-out infinite;background:var(--accent);
    transform-origin:bottom}
  .pick-btn.loading .bars i:nth-child(2){animation-delay:-.25s}
  .pick-btn.loading .bars i:nth-child(3){animation-delay:-.5s}
  .pick-btn.loading .bars i:nth-child(4){animation-delay:-.7s}
  @media (prefers-reduced-motion: reduce){
    .lc-eq i,.lc-fill::after,.pick-btn.loading .bars i{animation:none}
  }

  /* Live streaming: each newly revealed run of text fades in (Claude-style) */
  .fd{animation:fdin 650ms cubic-bezier(.25,.6,.3,1) both}
  @keyframes fdin{from{opacity:0}to{opacity:1}}
  details.chip.think .tprev{color:var(--faint);font-family:var(--sans);font-style:italic;
    font-size:12px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;min-width:0;flex:1}
  details.chip.think.live>summary .tag{background:linear-gradient(90deg,var(--muted) 20%,
    var(--ink) 50%,var(--muted) 80%);background-size:220% 100%;-webkit-background-clip:text;
    background-clip:text;color:transparent;animation:shimmer 1.5s linear infinite}
  @keyframes shimmer{from{background-position:120% 0}to{background-position:-120% 0}}
  @media (prefers-reduced-motion: reduce){
    .fd{animation:none}
    details.chip.think.live>summary .tag{animation:none}
  }
</style>

<div class="sidebar" id="sidebar">
  <button class="newchat" id="newchat" onclick="newChat()">+ New chat</button>
  <div class="sbhead">Chats</div>
  <div class="threads" id="threads"></div>
</div>

<div class="main">
<div class="top">
  <div class="brand">Bootleg&nbsp;Claude <span class="dim">&nbsp;· local agent</span></div>
  <div class="hostsw" id="hostsw">
    <button class="host-btn" id="hostBtn" title="Which computer runs the AI models — click to change"><span class="k">Running on:</span> <b id="hostName">—</b><span class="chev">▾</span></button>
    <div class="hostmenu" id="hostmenu" role="listbox"></div>
  </div>
  <div class="tok" id="tok" title="Token usage — click for details">
    <svg class="ring" viewBox="0 0 20 20"><circle class="rbg" cx="10" cy="10" r="8"/><circle class="rfg" id="ringFg" cx="10" cy="10" r="8"/></svg>
    <span id="tokTxt">0 / —</span><span class="tok-rate" id="tokRate"></span>
    <div class="tokpop" id="tokpop"></div>
  </div>
  <div class="ctl">Mode
    <select id="mode" title="Permission mode">
      <option value="plan">plan</option>
      <option value="approve">approve</option>
      <option value="bypass">bypass</option>
    </select>
  </div>
  <div class="ctl">Project
    <button id="projectBtn" title="Open a project folder — the file tools operate on it (Code Mode)">&#128193; <span id="projectName">workspace</span></button>
  </div>
  <button id="settingsBtn" class="iconbtn" title="Settings (dogmas &amp; themes)">&#9881;</button>
  <div id="dot" class="dot" title="Ollama status"></div>
</div>

<div id="banner" class="banner">
  <div id="bannerText">Can't reach the AI models on the Mac Studio.</div>
  <div class="sp">
    <button onclick="openDiag(true)">Troubleshoot</button>
    <button class="ghost" onclick="doRetry(this)">Retry</button>
    <button class="ghost" onclick="document.getElementById('banner').classList.remove('show')">Dismiss</button>
  </div>
</div>

<div class="scroll" id="scroll">
  <div class="col" id="col">
    <div class="empty" id="empty">
      <h1>Bootleg Claude</h1>
      Ask the agent to do something. Watch it think, call tools, and report back.
    </div>
  </div>
</div>

<div class="composer">
  <div class="cwrap">
  <div class="loadcard" id="loadcard" role="status" aria-live="polite">
    <div class="lc-top">
      <div class="lc-icon"><span class="lc-eq"><i></i><i></i><i></i><i></i></span><span class="lc-check" id="lcCheck">✓</span></div>
      <div class="lc-text"><div class="lc-title" id="lcTitle">Loading…</div><div class="lc-sub" id="lcSub"></div></div>
      <span class="lc-pct" id="lcPct">0%</span>
    </div>
    <div class="lc-bar"><div class="lc-fill" id="lcFill"></div></div>
  </div>
  <div class="cbox2">
    <div class="atray" id="atray"></div>
    <textarea id="ta" rows="1" placeholder="Message the agent…  (Enter to send · Shift+Enter for newline)"></textarea>
    <div class="ctools">
      <button class="attach" id="attachBtn" type="button" onclick="pickFiles()" title="Add files or pictures (you can also drop or paste them)" aria-label="Add files or pictures"><svg viewBox="0 0 24 24" width="17" height="17" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M21.4 11.1l-9.2 9.2a6 6 0 0 1-8.5-8.5l9.2-9.2a4 4 0 0 1 5.7 5.7l-9.2 9.2a2 2 0 0 1-2.8-2.8l8.5-8.5"/></svg></button>
      <input type="file" id="fileIn" multiple hidden>
      <div class="effort" id="effort" tabindex="0" data-level="medium">
        <span>Effort</span>
        <div class="e-track" id="etrack">
          <div class="e-line"></div><div class="e-fill" id="efill"></div>
          <button class="e-stop" data-e="low" aria-label="Low effort"></button>
          <button class="e-stop" data-e="medium" aria-label="Medium effort"></button>
          <button class="e-stop" data-e="high" aria-label="High effort"></button>
          <button class="e-stop" data-e="xhigh" aria-label="Extra high effort"></button>
          <button class="e-stop" data-e="max" aria-label="Max effort"></button>
        </div>
        <span class="e-val" id="eval">Medium</span>
        <div class="e-tip" id="etip"></div>
      </div>
      <div class="grow"></div>
      <div class="picker" id="picker">
        <button class="pick-btn" id="pickBtn" title="Choose a model"><span class="bars" id="pickBars"></span><span class="pick-name" id="pickName">—</span><span class="chev">▾</span></button>
        <div class="menu" id="menu" role="listbox">
          <div class="m-head">Models <span>fastest first</span><button id="menuRefresh" title="Re-check what's installed on the Mac">↻ refresh</button></div>
          <div id="menuList"></div>
        </div>
      </div>
      <button class="stop" id="stop" onclick="stopRun()" title="Stop the run">Stop</button>
      <button class="send" id="send" onclick="send()" title="Send">↑</button>
    </div>
  </div></div>
  <div class="hint" id="status"></div>
</div>
</div>

<div class="dropzone" id="dropzone"><div class="dz-card">Drop files or pictures to add them<span>Pictures go to a model that can see. PDFs, Word, Excel, PowerPoint, code and text are read as text.</span></div></div>

<div id="officialModal" class="modal" style="display:none;z-index:90">
  <div class="modalcard heavy" role="alertdialog" aria-modal="true" aria-labelledby="ofTitle">
    <div class="hv-title"><span class="ic">⚠</span><span id="ofTitle">This isn’t the original AI Suite</span></div>
    <div class="hv-body" id="ofText"></div>
    <div class="hv-detail">The original is free for anyone to use, and published only at <b id="ofUrl"></b>.</div>
    <div class="hv-btns"><button class="ghost" onclick="officialQuit()">Quit</button><button class="primary" id="ofAgree" onclick="officialAgree()">I understand this isn’t the original</button></div>
  </div>
</div>

<div id="heavyModal" class="modal" style="display:none" onclick="if(event.target===this)closeHeavy()">
  <div class="modalcard heavy" role="dialog" aria-modal="true">
    <div class="hv-title"><span class="ic">⚠</span><span id="hvTitle">Load this model?</span></div>
    <div class="hv-body">Warning: this is a slower algorithm and is recommended for big tasks.</div>
    <div class="hv-detail" id="hvDetail"></div>
    <div class="hv-btns"><button class="ghost" id="hvCancel" onclick="closeHeavy()">Cancel</button><button class="primary" id="hvOk">Load it</button></div>
  </div>
</div>

<div id="diagModal" class="modal" style="display:none" onclick="if(event.target===this)closeDiag()">
  <div class="modalcard" style="width:560px">
    <div class="modalhead"><b>Troubleshooter</b>
      <span><button class="ghost" id="diagRun" onclick="runDiag()">Run again</button>
      <button class="x" onclick="closeDiag()">&#10005;</button></span></div>
    <div class="hint" style="margin-top:6px" id="diagIntro">Checks everything between this PC and the AI models on the Mac, basic to advanced, and stops at the first thing that's broken.</div>
    <div class="diag-steps" id="diagSteps"></div>
    <div id="diagVerdict"></div>
  </div>
</div>

<div id="settingsModal" class="modal" style="display:none" onclick="if(event.target===this)closeSettings()">
  <div class="modalcard">
    <div class="modalhead"><b>Settings</b><button class="x" onclick="closeSettings()">&#10005;</button></div>
    <div class="tabs">
      <button class="tab active" data-tab="dogmas" onclick="showTab('dogmas')">Agent Dogmas</button>
      <button class="tab" data-tab="axioms" onclick="showTab('axioms')">Axioms</button>
      <button class="tab" data-tab="themes" onclick="showTab('themes')">Themes</button>
      <button class="tab" data-tab="system" onclick="showTab('system')">System</button>
      <button class="tab" data-tab="updates" onclick="showTab('updates')">Updates</button>
      <button class="tab" data-tab="discover" onclick="showTab('discover')">Discover</button>
    </div>
    <div class="tabpane" id="tab-axioms" style="display:none">
      <div class="hint">The built-in behavioral rules ("no-shitters") baked into <b>every</b> chat — this is what makes it act like Claude. <b style="color:var(--bad)">Caution:</b> editing these changes the agent's core behavior. Auto-saves. Use Revert to restore the originals.</div>
      <textarea id="axioms" spellcheck="false"></textarea>
      <div style="margin-top:9px">
        <button id="revertBtn" class="danger" onclick="revertAxioms()">&#9762; Revert to original axioms</button>
        <span id="axiomState" class="dim"></span><span id="axiomWhere" class="wherenote"></span>
      </div>
    </div>
    <div class="tabpane" id="tab-dogmas">
      <div class="hint">Your standing rules — applied to every chat, on top of the built-in behavior. Auto-saves.</div>
      <textarea id="dogmas" spellcheck="false" placeholder="e.g. Be concise. Always confirm before deleting a file. Bump the version in CMakeLists.txt on VST builds."></textarea>
      <span id="dogmaState" class="dim"></span><span id="dogmaWhere" class="wherenote"></span>
    </div>
    <div class="tabpane" id="tab-themes" style="display:none">
      <div class="themegrid" id="themegrid"></div>
      <div class="modalhead" style="margin-top:16px"><b>Customize colors</b>
        <button class="ghost" onclick="resetCustom()">reset</button></div>
      <div class="customrow" id="customrow"></div>
    </div>
    <div class="tabpane" id="tab-discover" style="display:none">
      <div class="upd-title">Discover models on Hugging Face</div>
      <div class="upd-sum" id="dscSum">Chat models in GGUF format — the kind the Mac's Ollama can run. 💀 = unfiltered.</div>
      <div class="dsc-bar">
        <input type="search" id="dscQ" placeholder="Search (gemma, hermes, coder, 27b…)" spellcheck="false">
        <select id="dscSort" title="Order">
          <option value="trending">Trending</option>
          <option value="new">New this month</option>
          <option value="downloads">Most downloaded</option>
          <option value="likes">Most liked</option>
        </select>
        <label class="dsc-unf" title="Only abliterated / uncensored models"><input type="checkbox" id="dscUnf"> 💀 only</label>
      </div>
      <div class="upd-list" id="dscList"></div>
      <div class="upd-note" id="dscNote">Downloads go to the Mac and appear in the model picker when they finish (they also show under Updates while downloading). Only public, ungated repos are listed. Sizes marked ⚠ are too big for the Mac's memory; split files aren't supported by Ollama.</div>
    </div>
    <div class="tabpane" id="tab-updates" style="display:none">
      <div class="upd-head">
        <div class="grow"><div class="upd-title">Model updates</div><div class="upd-sum" id="updSum">Not checked yet.</div></div>
        <button class="ubtn" id="updCheck" onclick="checkUpdates()">Check for updates</button>
      </div>
      <div class="upd-opts">
        <label><input type="checkbox" id="updOnLaunch"> Check for updates when Bootleg Claude starts</label>
        <label><input type="checkbox" id="updAuto"> Install updates automatically when one is found</label>
      </div>
      <div class="upd-actions" id="updActions"></div>
      <div class="upd-list" id="updList"></div>
      <div class="upd-server" id="updServer"></div>
      <div class="upd-note" id="updNote">The check asks the Mac's Ollama directly, so it compares against the exact build the Mac uses (Apple MLX builds included). Updates only download what changed and apply the next time the model loads. Keep Bootleg Claude open while one downloads.</div>
    </div>
    <div class="tabpane" id="tab-system" style="display:none">
      <div class="modalhead"><b>Research before answering</b></div>
      <div class="hint" style="margin-top:6px">Before the model answers, it writes a few web searches about your message, reads the top pages and answers from those notes, citing them, instead of only from what it remembers. The effort level sets how much it reads (Low: search results only, Max: 5 pages).</div>
      <div class="upd-opts" id="researchOpts">
        <label><input type="radio" name="research" value="auto"> <span><b>Auto</b> — research when the message is about facts, products, news, docs or anything that changes; skip small talk and edits to your own files</span></label>
        <label><input type="radio" name="research" value="always"> <span><b>Always</b> — research every message</span></label>
        <label><input type="radio" name="research" value="off"> <span><b>Off</b> — answer from the model alone (it can still search when it decides to)</span></label>
      </div>
      <div class="modalhead" style="margin-top:14px"><b>Connection</b><button class="ghost" onclick="closeSettings(); openDiag(true)">Run troubleshooter</button></div>
      <div class="modalhead" style="margin-top:14px"><b>Context window</b><button class="ghost" onclick="loadSystem()">refresh</button></div>
      <div id="ctxInfo" class="sysinfo"></div>
      <div class="modalhead" style="margin-top:18px"><b>Memory — resident models</b></div>
      <div id="memInfo" class="sysinfo"></div>
    </div>
  </div>
</div>

<script>
// ------------------------------------------------------------------ helpers
function el(tag, cls, txt){ const e=document.createElement(tag);
  if(cls) e.className=cls; if(txt!=null) e.textContent=txt; return e; }
function byId(id){ return document.getElementById(id); }
function scrollBottom(){ const s=byId('scroll'); s.scrollTop=s.scrollHeight; }
function ready(){ return window.pywebview && window.pywebview.api; }

const EMPTY_HTML='<div class="empty" id="empty"><h1>Bootleg Claude</h1>'
  +'Ask the agent to do something. Watch it think, call tools, and report back.</div>';

// ------------------------------------------------------------- markdown (tiny)
function esc(s){ return String(s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;'); }
function inline(t){
  // Stash inline-code spans behind a NON-NUMERIC sentinel (NUL + 'C' + index +
  // NUL). The old placeholder was a bare digit, and the restore pass matched
  // /(\d+)/g -> ANY plain number in the answer (exit codes, ports, counts) got
  // fed to codes[n]=undefined and esc(undefined) THREW, freezing the UI. The
  // sentinel survives esc() (no &,<,>) and can't collide with ordinary digits.
  const codes=[];
  t = t.replace(/`([^`]+)`/g, function(_,c){ codes.push(c);
    return 'C'+(codes.length-1)+''; });
  t = esc(t);
  t = t.replace(/\[([^\]]+)\]\((https?:\/\/[^\s)]+)\)/g,
        function(_,txt,url){ return '<a href="'+url+'" target="_blank" rel="noopener">'+txt+'</a>'; });
  t = t.replace(/\*\*([^*]+)\*\*/g,'<strong>$1</strong>');
  t = t.replace(/__([^_]+)__/g,'<strong>$1</strong>');
  t = t.replace(/(^|[^\w*])\*([^*\n]+)\*/g,'$1<em>$2</em>');
  t = t.replace(/(^|[^\w_])_([^_\n]+)_/g,'$1<em>$2</em>');
  t = t.replace(/C(\d+)/g, function(_,n){
    return '<code>'+esc(codes[+n])+'</code>'; });
  return t;
}
function renderMarkdown(src){
  const lines=(src||'').replace(/\r\n/g,'\n').split('\n');
  let html='', i=0, inList=false, listType='';
  function closeList(){ if(inList){ html+=(listType==='ul'?'</ul>':'</ol>'); inList=false; } }
  const special=/^(```|#{1,4}\s|>\s?|[-*+]\s|\d+[.)]\s)/;
  while(i<lines.length){
    let line=lines[i];
    const fence=line.match(/^```(\w*)\s*$/);
    if(fence){ closeList(); i++; let code='';
      while(i<lines.length && !/^```\s*$/.test(lines[i])){ code+=lines[i]+'\n'; i++; }
      i++; html+='<pre class="cb"><code>'+esc(code)+'</code></pre>'; continue; }
    let h=line.match(/^(#{1,4})\s+(.*)$/);
    if(h){ closeList(); const lv=h[1].length; html+='<h'+lv+'>'+inline(h[2])+'</h'+lv+'>'; i++; continue; }
    let bq=line.match(/^>\s?(.*)$/);
    if(bq){ closeList(); html+='<blockquote>'+inline(bq[1])+'</blockquote>'; i++; continue; }
    if(/^(-{3,}|\*{3,}|_{3,})\s*$/.test(line)){ closeList(); html+='<hr>'; i++; continue; }
    let ul=line.match(/^[-*+]\s+(.*)$/);
    if(ul){ if(!inList||listType!=='ul'){ closeList(); html+='<ul>'; inList=true; listType='ul'; }
      html+='<li>'+inline(ul[1])+'</li>'; i++; continue; }
    let ol=line.match(/^\d+[.)]\s+(.*)$/);
    if(ol){ if(!inList||listType!=='ol'){ closeList(); html+='<ol>'; inList=true; listType='ol'; }
      html+='<li>'+inline(ol[1])+'</li>'; i++; continue; }
    if(/^\s*$/.test(line)){ closeList(); i++; continue; }
    closeList();
    let para=line; i++;
    while(i<lines.length && !/^\s*$/.test(lines[i]) && !special.test(lines[i])){ para+='\n'+lines[i]; i++; }
    html+='<p>'+inline(para).replace(/\n/g,'<br>')+'</p>';
  }
  closeList();
  return html;
}
// Render markdown but NEVER throw into a caller that must still run cleanup
// (e.g. finishRun must reach setBusy(false)). Falls back to escaped plain text.
function safeMarkdown(src){
  try{ return renderMarkdown(src); }
  catch(e){ return '<p>'+esc(src||'')+'</p>'; }
}

// ----------------------------------------------------------------- transcript
let busy=false;
let currentConv=null;                 // id of the open thread (null = blank chat)
function firstTurn(){ const e=byId('empty'); if(e) e.remove(); }
function clearToEmpty(){ byId('col').innerHTML=EMPTY_HTML; }

// Render a saved thread's turns (user bubbles + assistant answers).
function renderTranscript(turns){
  const col=byId('col'); col.innerHTML='';
  if(!turns || !turns.length){ col.innerHTML=EMPTY_HTML; return; }
  turns.forEach(function(t){
    if(t.role==='user'){
      const u=el('div','turn user');
      if(t.attachments && t.attachments.length) u.appendChild(attRow(t.attachments));
      if(t.text || !(t.attachments && t.attachments.length)) u.appendChild(el('div','bubble',t.text||''));
      col.appendChild(u);
    } else {
      const a=el('div','turn asst'); const ans=el('div','answer');
      ans.innerHTML=safeMarkdown(t.text||''); a.appendChild(ans); col.appendChild(a);
    }
  });
  scrollBottom();
}

function send(){
  if(busy || switching || !ready()) return;
  const ta=byId('ta'); const text=ta.value.trim();
  if(pending.some(function(a){ return a.status==='reading'; })){ setStatus('Still reading the attachments…'); return; }
  const atts=pending.filter(function(a){ return a.status==='ready'; });
  if(!text && !atts.length) return;
  firstTurn();
  const runId='r'+Date.now();
  const col=byId('col');

  // user bubble (right), with what's attached above it
  const u=el('div','turn user');
  if(atts.length) u.appendChild(attRow(atts));
  if(text) u.appendChild(el('div','bubble',text));
  col.appendChild(u);

  // assistant container (left): live logs + working line + answer slot
  const a=el('div','turn asst'); a.id=runId;
  const logs=el('div','logs'); logs.id=runId+'-logs';
  const work=el('div','working'); work.id=runId+'-work';
  work.innerHTML='<span class="spin"></span>Working…';
  const ans=el('div','answer'); ans.id=runId+'-ans';
  a.appendChild(logs); a.appendChild(work); a.appendChild(ans);
  col.appendChild(a);

  sentText[runId]={text:text, atts:atts};   // Stop puts it back in the box (finishRun)
  const kept=pending; pending=[]; renderTray();
  ta.value=''; autoGrow(ta); setBusy(true); scrollBottom();
  prepared=false;   // re-check residency next time (the server may unload idle models)
  const payload=atts.map(function(a){ return {name:a.name, size:a.size, kind:a.kind, data:a.data, thumb:a.thumb||''}; });
  window.pywebview.api.send_message(text, runId, payload).then(function(r){
    if(r && r.busy){
      // Lost a race with an in-flight model switch or another run. Roll the
      // optimistic UI back so we don't leave an orphaned spinning bubble and a
      // permanently disabled composer.
      const a=byId(runId); if(a) a.remove();
      if(u && u.parentNode) u.remove();
      ta.value=text; autoGrow(ta); pending=kept; renderTray();
      setBusy(false);
      setStatus('busy — another task is running; try again in a moment');
    } else if(r && r.ok===false){
      const a=byId(runId); if(a) a.remove();
      if(u && u.parentNode) u.remove();
      ta.value=text; autoGrow(ta); pending=kept; renderTray();
      setBusy(false);
    }
  });
}

// Called FROM Python (agent thread) for every StepLog.
function appendLog(runId, kind, text){
  const logs=byId(runId+'-logs'); if(!logs) return;
  if(kind==='thinking'){
    // Collapsible dim monospace 'thinking' block, collapsed by default.
    const d=el('details','chip think');
    const s=el('summary');
    s.innerHTML='<span class="tag">thinking</span><span class="car">›</span>';
    const pre=el('pre',null,text);
    d.appendChild(s); d.appendChild(pre); logs.appendChild(d);
  } else if(kind==='tool' || kind==='result'){
    const name=kind==='tool' ? (String(text).split('(')[0]||'tool') : 'result';
    const d=el('details','chip');
    const s=el('summary');
    s.innerHTML='<span class="tag">'+esc(kind)+'</span><span>'+esc(name)+'</span><span class="car">›</span>';
    const pre=el('pre',null,text);
    d.appendChild(s); d.appendChild(pre); logs.appendChild(d);
  } else if(kind==='gate'){
    logs.appendChild(el('div','l-gate',text));
  } else if(kind==='brain'){
    logs.appendChild(el('div','l-brain',text));
  } else if(text!=='DONE'){ // system (the end-of-run DONE marker is noise)
    logs.appendChild(el('div','l-system',text));
  }
  scrollBottom();
}

// Called FROM Python (agent thread) when a sensitive call needs approval.
function showApproval(runId, cid, prompt){
  const logs=byId(runId+'-logs'); if(!logs) return;
  const card=el('div','approve'); card.id=cid;
  const h=el('div','h','Approval required');
  const p=el('div','p',prompt);
  const btns=el('div','btns');
  const yes=el('button','yes','Approve');
  const no=el('button','no','Deny');
  const verdict=el('div','verdict');
  yes.onclick=function(){ resolve(cid,true,verdict); };
  no.onclick=function(){ resolve(cid,false,verdict); };
  btns.appendChild(yes); btns.appendChild(no);
  card.appendChild(h); card.appendChild(p); card.appendChild(btns); card.appendChild(verdict);
  logs.appendChild(card); scrollBottom();
}
function resolve(cid, ok, verdict){
  const card=byId(cid); if(card){ card.classList.add('done');
    verdict.textContent = ok ? '✓ Approved' : '✕ Denied'; }
  if(ready()) window.pywebview.api.resolve_confirm(cid, ok);
}

// Called FROM Python when a run finishes: render the markdown answer.
// status==='stopped' marks a run cancelled via the Stop button. streamed===true
// means the final answer already streamed in live, so it isn't drawn twice.
function finishRun(runId, answer, status, streamed){
  const work=byId(runId+'-work'); if(work) work.remove();
  const ans=byId(runId+'-ans');
  if(ans){
    // safeMarkdown never throws, so setBusy(false) below is always reached even
    // if the answer contains something the tiny renderer chokes on.
    if(status==='stopped'){
      const extra = (answer && answer!=='[stopped]' && !streamed) ? safeMarkdown(answer) : '';
      ans.innerHTML = '<div class="stopped">■ stopped</div>' + extra;
    } else if(!streamed){
      ans.innerHTML = answer ? safeMarkdown(answer)
                             : '<p class="l-system">(no answer)</p>';
    }
  }
  // A stream whose end marker never arrived (error path) still drains + settles.
  const st=live[runId]; if(st && !st.ended){ st.ended=true; closeThinking(st); kick(st); }
  if(byId('status').textContent==='stopping…') setStatus('');
  setBusy(false);
  if(nearBottom()) scrollBottom();
  const ta=byId('ta');
  // Like Gemini: a stopped message goes back in the box, ready to edit and resend
  // (only into an empty box, so nothing typed since is ever overwritten).
  const sent=sentText[runId]; delete sentText[runId];
  if(ta && status==='stopped' && sent && !ta.value.trim() && !pending.length){
    ta.value=sent.text; autoGrow(ta);
    ta.setSelectionRange(sent.text.length, sent.text.length);
    pending=sent.atts.slice(); renderTray();
  }
  if(ta) ta.focus();
}
const sentText={};   // runId -> {text, atts}: the message that run was sent with

// ------------------------------------------------- live streaming + fade-in
// Python pushes batched tokens (streamDelta) and an end marker per model turn
// (streamEnd). Text is revealed by a rAF loop that drains the backlog smoothly
// (bursts from the bridge come out as a steady flow), re-rendered as markdown
// at most every ~33ms, and every newly revealed run of characters is wrapped in
// a span that fades in. Re-rendering rebuilds the spans, so each one gets a
// NEGATIVE animation-delay equal to its age: the fade resumes where it was
// instead of restarting, which keeps the gradient continuous.
const FADE_MS=650;
const reduceMotion=window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
const live={};   // runId -> state of the model turn currently streaming
function nearBottom(){ const s=byId('scroll'); return s.scrollHeight-s.scrollTop-s.clientHeight<140; }
function hideWorking(runId){ const w=byId(runId+'-work'); if(w) w.style.display='none'; }
function showWorking(runId){ const w=byId(runId+'-work'); if(w) w.style.display=''; }
function liveState(runId){
  let st=live[runId];
  if(st && !st.ended) return st;
  const logs=byId(runId+'-logs'); if(!logs) return null;
  st={runId:runId, logs:logs, box:null, think:null, thinkPre:null, thinkPrev:null,
      thinkStart:0, thinkDone:false, target:'', shown:0, rendered:-1, segs:[],
      lastLen:0, raf:0, lastTick:0, lastRender:0, ended:false, settled:false};
  live[runId]=st; return st;
}
function lastLine(t){ const s=t.replace(/\s+/g,' ').trim(); return s.length>90 ? '…'+s.slice(-90) : s; }
function streamDelta(runId, kind, text){
  const st=liveState(runId); if(!st) return;
  const near=nearBottom();
  if(kind==='think'){
    if(!st.think){
      const d=el('details','chip think live');
      const sm=el('summary');
      sm.innerHTML='<span class="tag">Thinking</span><span class="tprev"></span><span class="car">›</span>';
      const pre=el('pre'); pre.appendChild(document.createTextNode(''));
      d.appendChild(sm); d.appendChild(pre);
      st.logs.appendChild(d);
      st.think=d; st.thinkPre=pre; st.thinkPrev=sm.querySelector('.tprev');
      st.thinkStart=Date.now(); hideWorking(runId);
    }
    st.thinkPre.firstChild.appendData(text);
    st.thinkPrev.textContent=lastLine(st.thinkPre.firstChild.data.slice(-400));
    if(st.think.open) st.thinkPre.scrollTop=st.thinkPre.scrollHeight;
  } else {
    if(!st.box){
      closeThinking(st);
      st.box=el('div','answer live'); st.logs.appendChild(st.box); hideWorking(runId);
    }
    st.target+=text; kick(st);
  }
  if(near) scrollBottom();
}
function closeThinking(st){
  if(!st.think || st.thinkDone) return;
  st.thinkDone=true; st.think.classList.remove('live');
  const secs=Math.max(1, Math.round((Date.now()-st.thinkStart)/1000));
  st.think.querySelector('.tag').textContent='Thought for '+secs+'s';
  st.thinkPrev.textContent='';
}
function streamEnd(runId){
  const st=live[runId]; if(!st || st.ended) return;
  st.ended=true; closeThinking(st);
  if(st.box) kick(st);
  showWorking(runId);   // tools may run next; finishRun removes the spinner
}
function kick(st){ if(!st.raf) st.raf=requestAnimationFrame(function(now){ tick(st, now); }); }
function tick(st, now){
  st.raf=0;
  const dt=st.lastTick ? Math.min(100, now-st.lastTick) : 16; st.lastTick=now;
  const backlog=st.target.length-st.shown;
  if(backlog>0){
    const horizon=st.ended ? 90 : 180;   // ms to drain what's queued
    st.shown=Math.min(st.target.length, st.shown+Math.max(1, Math.ceil(backlog*dt/horizon)));
  }
  if(st.shown!==st.rendered && (now-st.lastRender>=33 || st.shown===st.target.length)) renderLive(st, now);
  const fading=st.segs.length && (now-st.segs[st.segs.length-1].t)<FADE_MS;
  if(st.shown<st.target.length || st.shown!==st.rendered || fading) kick(st);
  else if(st.ended) settle(st);
}
function renderLive(st, now){
  const near=nearBottom();
  st.rendered=st.shown; st.lastRender=now;
  st.box.innerHTML=safeMarkdown(st.target.slice(0, st.shown));
  const len=st.box.textContent.length;
  if(len>st.lastLen) st.segs.push({at:st.lastLen, t:now});
  else if(len<st.lastLen) st.segs=st.segs.filter(function(g){ return g.at<len; });
  st.lastLen=len;
  while(st.segs.length && now-st.segs[0].t>=FADE_MS) st.segs.shift();
  if(st.segs.length && !reduceMotion) applyFade(st.box, st.segs, now);
  if(near) scrollBottom();
}
// Wrap every character range younger than FADE_MS in a .fd span, resuming its
// animation at the right point via a negative delay.
function applyFade(box, segs, now){
  const first=segs[0].at;
  const w=document.createTreeWalker(box, NodeFilter.SHOW_TEXT);
  const nodes=[]; let n; while((n=w.nextNode())) nodes.push(n);
  let off=0;
  nodes.forEach(function(node){
    const txt=node.nodeValue, start=off, end=off+txt.length; off=end;
    if(end<=first || !txt.length) return;
    const frag=document.createDocumentFragment();
    let pos=start;
    if(pos<first){ frag.appendChild(document.createTextNode(txt.slice(0, first-start))); pos=first; }
    for(let i=0;i<segs.length && pos<end;i++){
      const sEnd=(i+1<segs.length) ? segs[i+1].at : Infinity;
      const a=Math.max(pos, segs[i].at), b=Math.min(end, sEnd);
      if(b<=a) continue;
      const sp=document.createElement('span'); sp.className='fd';
      sp.style.animationDelay=Math.round(segs[i].t-now)+'ms';
      sp.textContent=txt.slice(a-start, b-start);
      frag.appendChild(sp); pos=b;
    }
    node.parentNode.replaceChild(frag, node);
  });
}
// Once fully revealed and faded, swap in clean markdown (no spans).
function settle(st){
  if(st.settled || !st.box) return;
  st.settled=true;
  st.box.innerHTML=safeMarkdown(st.target);
  st.box.classList.remove('live');
}

// ------------------------------------------------------------------ composer
function setBusy(v){
  busy=v;
  byId('ta').disabled=v;
  byId('send').disabled=v;
  byId('pickBtn').disabled=v;
  byId('attachBtn').disabled=v;
  byId('mode').disabled=v;
  byId('newchat').disabled=v;
  byId('hostBtn').disabled=v;
  byId('sidebar').classList.toggle('busy', v);
  byId('stop').classList.toggle('show', v);
  byId('send').style.display = v ? 'none' : '';
  if(v){ closeMenu(); closeHostMenu(); }
}
// Stop: signal the engine cancel Event AND deny any pending approval.
function stopRun(){
  if(!ready()) return;
  setStatus('stopping…');
  window.pywebview.api.cancel_run();
}
function autoGrow(ta){ ta.style.height='auto';
  ta.style.height=Math.min(ta.scrollHeight,220)+'px'; }
byId('ta').addEventListener('input', function(){
  autoGrow(this);
  maybePrepare();
});
byId('ta').addEventListener('keydown', function(e){
  if(e.key==='Enter' && !e.shiftKey){ e.preventDefault(); send(); } });

// ------------------------------------------- attachments (drop, paste, paperclip)
// Files and pictures for the next message. Pictures are shrunk here (longest side
// 1568 px) and sent as PNG (screenshots stay sharp) or JPEG (photos); other files go
// as they are and attachments.py turns them into text. Pictures reach vision models
// only: if the selected model can't see, the app moves to one that can on send.
const ATT_MAX=10, ATT_FILE_MAX=40*1024*1024, ATT_PIC_MAX=80*1024*1024, IMG_SIDE=1568;
var pending=[];          // [{name,size,kind,data,thumb,status:'reading'|'ready'|'error',err}]
var dragDepth=0;
function fmtSize(n){ n=n||0; return n<1024 ? n+' bytes' : n<1048576 ? Math.round(n/1024)+' KB' : (n/1048576).toFixed(1)+' MB'; }
function extLabel(n){ const m=/\.([a-z0-9]{1,5})$/i.exec(n||''); return m ? m[1].toUpperCase() : 'FILE'; }
function isPic(f){ return /^image\/(png|jpe?g|gif|webp|bmp|avif|x-icon|vnd\.microsoft\.icon)$/i.test(f.type||'')
  || /\.(png|jpe?g|gif|webp|bmp|avif|ico)$/i.test(f.name||''); }
function readURL(f){ return new Promise(function(res,rej){ const r=new FileReader();
  r.onload=function(){ res(String(r.result)); }; r.onerror=function(){ rej(r.error); }; r.readAsDataURL(f); }); }
function loadImg(url){ return new Promise(function(res,rej){ const i=new Image();
  i.onload=function(){ res(i); }; i.onerror=rej; i.src=url; }); }
function drawTo(img, side, type, q){
  const w0=img.naturalWidth||img.width, h0=img.naturalHeight||img.height;
  const k=Math.min(1, side/Math.max(w0,h0,1));
  const w=Math.max(1,Math.round(w0*k)), h=Math.max(1,Math.round(h0*k));
  const c=document.createElement('canvas'); c.width=w; c.height=h;
  const g=c.getContext('2d');
  if(type==='image/jpeg'){ g.fillStyle='#fff'; g.fillRect(0,0,w,h); }
  g.drawImage(img,0,0,w,h);
  return c.toDataURL(type,q);
}
function prepPic(f){
  return readURL(f).then(loadImg).then(function(img){
    if(!(img.naturalWidth>0)) throw new Error('empty picture');
    let out = /jpe?g/i.test((f.type||'')+(f.name||'')) ? '' : drawTo(img, IMG_SIDE, 'image/png');
    if(!out || out.length>2800000) out=drawTo(img, IMG_SIDE, 'image/jpeg', 0.9);
    return {data: out.split(',')[1], thumb: drawTo(img, 220, 'image/jpeg', 0.82)};
  });
}
function addFiles(list){
  const files=Array.prototype.slice.call(list||[]);
  if(!files.length) return;
  if(busy){ setStatus('Wait for this answer to finish, then add it again'); return; }
  files.forEach(function(f){
    if(pending.length>=ATT_MAX){ setStatus('Up to '+ATT_MAX+' files per message'); return; }
    const a={name:f.name||'Pasted picture.png', size:f.size||0, kind:isPic(f)?'image':'file', status:'reading'};
    if(f.size > (a.kind==='image' ? ATT_PIC_MAX : ATT_FILE_MAX)){ a.status='error'; a.err='Too big ('+fmtSize(f.size)+')'; }
    pending.push(a);
    if(a.status!=='reading') return;
    const job = a.kind==='image'
      ? prepPic(f).then(function(r){ a.data=r.data; a.thumb=r.thumb; })
          // a picture this window can't open (HEIC, TIFF...): send the file, Python tries Pillow
          .catch(function(){ a.kind='file'; return readURL(f).then(function(u){ a.data=u.split(',')[1]; }); })
      : readURL(f).then(function(u){ a.data=u.split(',')[1]; });
    job.then(function(){ a.status='ready'; },
             function(){ a.status='error'; a.err='Couldn\'t read this file'; })
       .then(function(){ renderTray(); maybePrepare(); });
  });
  renderTray();
  const ta=byId('ta'); if(ta && !ta.disabled) ta.focus();
}
function needsVisionSwitch(){
  const r=rowsByTag[currentModel];
  return pending.some(function(a){ return a.kind==='image'; }) && !!r && !r.vision;
}
// Start loading the model as soon as there's something to send, but not one that
// can't see while pictures are waiting (the app moves to a vision model on send).
function maybePrepare(){
  const ta=byId('ta');
  if(busy || switching || !ready() || !ta) return;
  if((ta.value.trim() || pending.length) && !needsVisionSwitch()) prepareModel();
}
function attChip(a, sent){
  const c=el('div','att');
  if(a.thumb){ c.classList.add('pic'); const im=el('img'); im.src=a.thumb; im.alt=''; c.appendChild(im); }
  else {
    c.appendChild(el('span','att-ic', a.kind==='pdf-scan' ? 'PDF' : extLabel(a.name)));
    const tx=el('div','att-tx');
    tx.appendChild(el('div','att-nm', a.name||'file'));
    const sub = a.err || a.note || a.info || (a.status==='reading' ? 'Reading…'
      : ((a.pages ? a.pages+(a.pages===1?' page · ':' pages · ') : '')+fmtSize(a.size)));
    tx.appendChild(el('div','att-sz', sub));
    c.appendChild(tx);
  }
  if(a.status==='reading') c.classList.add('reading');
  if(a.err) c.classList.add('err');
  if(sent && a.note) c.classList.add('warn');
  c.title=(a.name||'file')+(a.size ? ' · '+fmtSize(a.size) : '')+((a.err||a.note) ? ' — '+(a.err||a.note) : '');
  return c;
}
function renderTray(){
  const t=byId('atray'); if(!t) return;
  t.innerHTML='';
  t.classList.toggle('show', pending.length>0);
  pending.forEach(function(a){
    const c=attChip(a,false);
    const x=el('button','att-x','×'); x.type='button'; x.title='Remove'; x.setAttribute('aria-label','Remove '+(a.name||'file'));
    x.onclick=function(){ pending=pending.filter(function(p){ return p!==a; }); renderTray(); };
    c.appendChild(x); t.appendChild(c);
  });
  if(needsVisionSwitch()){
    const r=rowsByTag[currentModel];
    t.appendChild(el('div','anote', (r.name||r.tag)+' can\'t see pictures, so a model that can will read this message.'));
  }
}
function attRow(list){
  const r=el('div','uatt');
  list.forEach(function(a){
    if(a.thumb){ const im=el('img'); im.src=a.thumb; im.alt=a.name||''; im.title=a.name||''; r.appendChild(im); }
    else r.appendChild(attChip(a,true));
  });
  return r;
}
function pickFiles(){ if(!busy) byId('fileIn').click(); }
byId('fileIn').addEventListener('change', function(){ addFiles(this.files); this.value=''; });
// Paste: a copied picture or file is attached. Copied text stays text: Office copies
// also carry a picture of the selection, and that must not win over the words.
byId('ta').addEventListener('paste', function(e){
  const cd=e.clipboardData;
  if(!cd || !cd.files || !cd.files.length) return;
  if((cd.getData('text/plain')||'').trim()) return;
  e.preventDefault();
  addFiles(Array.prototype.map.call(cd.files, function(f){
    if(f.name && !/^image\.\w+$/i.test(f.name)) return f;
    const ext=((f.type||'image/png').split('/')[1]||'png').replace('jpeg','jpg');
    return new File([f], 'Pasted picture.'+ext, {type:f.type||'image/png'});
  }));
});
// Drag and drop anywhere in the window (and never let the window open the file itself).
function dragHasFiles(e){ const t=e.dataTransfer && e.dataTransfer.types;
  return !!t && Array.prototype.indexOf.call(t,'Files')>=0; }
window.addEventListener('dragenter', function(e){
  if(!dragHasFiles(e)) return; e.preventDefault(); dragDepth++;
  if(!busy) byId('dropzone').classList.add('show'); });
window.addEventListener('dragover', function(e){
  if(!dragHasFiles(e)) return; e.preventDefault();
  e.dataTransfer.dropEffect = busy ? 'none' : 'copy'; });
window.addEventListener('dragleave', function(e){
  if(!dragHasFiles(e)) return; dragDepth=Math.max(0,dragDepth-1);
  if(!dragDepth) byId('dropzone').classList.remove('show'); });
window.addEventListener('drop', function(e){
  if(!dragHasFiles(e)) return; e.preventDefault(); dragDepth=0;
  byId('dropzone').classList.remove('show');
  addFiles(e.dataTransfer.files); });
// Called from Python when a message's pictures moved the chat to a model that can see.
function modelChanged(tag){ if(!tag) return; currentModel=tag; updatePickBtn(); renderMenu(); renderEffort(); }

// -------------------------------------------------------------- model picker
// Gemini-style menu: one row per model with a one-line blurb, sorted by
// expected speed (measured tok/s once a model has been used, else a prior).
let currentModel='';   // last-confirmed active model
let rowsByTag={};      // tag -> registry row
let allRows=[];
const SPEED_WORD=['','Slow','Steady','Fast','Fastest'];
function speedTier(t){ return !t ? 0 : t>=80 ? 4 : t>=50 ? 3 : t>=25 ? 2 : 1; }
function barsEl(tier, cls){
  const b=el('span','bars'+(cls?' '+cls:''));
  for(let i=1;i<=4;i++) b.appendChild(el('i', i<=tier ? 'on' : ''));
  return b;
}
function bySpeed(list){ return list.slice().sort(function(a,b){
  return (b.tok_s||0)-(a.tok_s||0) || (a.ram_gb||0)-(b.ram_gb||0); }); }
function menuRow(r, enabled){
  const row=el('div','mrow'+(r.tag===currentModel?' active':'')+(enabled?'':' disabled'));
  row.setAttribute('role','option'); row.tabIndex=enabled ? 0 : -1;
  const main=el('div','m-main');
  const nm=el('div','m-name', r.name||r.tag);
  if(r.uncensored) nm.insertBefore(skull(), nm.firstChild);
  if(r.heavy) nm.appendChild(el('span','m-badge heavy','Heavy'));
  if(r.vision) nm.appendChild(el('span','m-badge','Vision'));
  main.appendChild(nm);
  const bl=el('div','m-blurb');
  if(enabled) bl.textContent=r.blurb || r.tag;
  else { bl.appendChild(document.createTextNode('pull to use: ')); bl.appendChild(el('code',null,'ollama pull '+r.tag)); }
  main.appendChild(bl);
  const side=el('div','m-side');
  const tier=speedTier(r.tok_s);
  const sp=el('div','m-speed t'+tier);
  sp.appendChild(barsEl(tier)); sp.appendChild(el('span',null,SPEED_WORD[tier]||''));
  side.appendChild(sp);
  side.appendChild(el('div','m-rate', r.tok_s ? '~'+Math.round(r.tok_s)+' tok/s'+(r.tok_s_measured?'':' est') : ''));
  row.appendChild(main); row.appendChild(side);
  row.appendChild(el('div','m-check', r.tag===currentModel ? '✓' : ''));
  row.title=(r.name||r.tag)+' ('+r.tag+')'+(r.ram_gb?' · ~'+Math.round(r.ram_gb)+' GB':'')+(r.note?'\n'+r.note:'');
  if(enabled){
    row.onclick=function(){ pickModel(r); };
    row.onkeydown=function(e){ if(e.key==='Enter'||e.key===' '){ e.preventDefault(); pickModel(r); } };
  }
  return row;
}
function renderMenu(){
  const box=byId('menuList'); box.innerHTML='';
  const local=[], cloud=[], missing=[];
  allRows.forEach(function(r){
    if(r.available!=='installed') missing.push(r);
    else if(r.provider==='ollama') local.push(r);
    else cloud.push(r);
  });
  function section(title, list, enabled){
    if(!list.length) return;
    box.appendChild(el('div','m-sec',title));
    bySpeed(list).forEach(function(r){ box.appendChild(menuRow(r, enabled)); });
  }
  section(HOST.where==='the Mac' ? 'On your Mac' : 'On '+hostWhere(), local, true);
  section('Cloud', cloud, true);
  section('Not installed', missing, false);
}
// Called FROM Python after each run with fresh rows (learned speeds).
function rowsUpdated(rows){
  allRows=rows||[]; rowsByTag={};
  allRows.forEach(function(r){ rowsByTag[r.tag]=r; });
  updatePickBtn();
  if(byId('menu').classList.contains('show')) renderMenu();
}
// 💀 marks unfiltered (abliterated / uncensored) models wherever they're named.
function skull(){ const s=el('span','skull','💀'); s.title='Unfiltered — no refusal filter'; return s; }
function updatePickBtn(){
  const r=rowsByTag[currentModel];
  byId('pickName').textContent = (r && r.uncensored ? '💀 ' : '')+(r ? (r.name||r.tag) : (currentModel||'—'));
  const holder=byId('pickBars'); holder.innerHTML='';
  const tier=speedTier(r && r.tok_s);
  for(let i=1;i<=4;i++) holder.appendChild(el('i', i<=tier ? 'on' : ''));
  holder.className='bars t'+tier;
  byId('pickBtn').title = r ? (r.name+' — '+(SPEED_WORD[tier]||'')+(r.tok_s?' (~'+Math.round(r.tok_s)+' tok/s)':'')) : 'Choose a model';
  renderTray();   // its "can't see pictures" line follows the selected model
}
function openMenu(){ if(busy || switching) return; closeHostMenu(); renderMenu(); byId('menu').classList.add('show');
  const a=byId('menuList').querySelector('.mrow.active')||byId('menuList').querySelector('.mrow'); if(a) a.focus(); }
function closeMenu(){ byId('menu').classList.remove('show'); }
byId('pickBtn').addEventListener('click', function(e){
  e.stopPropagation();
  if(byId('menu').classList.contains('show')) closeMenu(); else openMenu();
});
byId('menu').addEventListener('click', function(e){ e.stopPropagation(); });
byId('menuRefresh').addEventListener('click', function(){
  if(!ready()) return;
  const b=this; b.textContent='checking…';
  window.pywebview.api.refresh_status().then(function(st){
    b.textContent='↻ refresh';
    if(st && st.busy){ setStatus('busy — refresh after the run'); return; }
    applyState(st); openMenu();
  });
});
function pickModel(r){
  closeMenu();
  if(r.tag===currentModel) return;
  if(r.heavy) confirmHeavy(r, function(){ doSwitch(r.tag); });
  else doSwitch(r.tag);
}
function doSwitch(tag){
  if(!ready()) return;
  // Picking only selects the model (instant). It loads when you start typing or
  // send — and only if it isn't loaded already.
  window.pywebview.api.set_model(tag).then(function(r){
    if(!r) return;
    if(r.busy){ setStatus('busy — another task is running; try again in a moment'); return; }
    if(r.active){ currentModel=r.active; updatePickBtn(); renderMenu(); renderEffort(); }
    prepared=false;
    if(r.ok===false){ setStatus(r.message||'could not select that model'); return; }
    setStatus('');
    // Already typing? Start loading right away.
    if(byId('ta').value.trim()) prepareModel();
  });
}
// Lazy loading: the first keystroke after a model/thread change asks Python to
// load the selected model in the background if it isn't in memory yet.
let prepared=false;
function prepareModel(){
  if(prepared || !ready()) return;
  prepared=true;
  // busy: a host switch (or a run) was under way — ask again on the next keystroke.
  window.pywebview.api.prepare_model().then(function(r){ if(r && r.status==='busy') prepared=false; });
}
function modelReady(){ updatePickBtn(); renderMenu(); }
// --------------------------------------------------- model-switch loading card
// Ollama gives no load progress, so the bar runs on the model's EXPECTED load
// time (learned from past switches): it eases toward 95% (about 87% at the
// expected time) and only reaches 100% when Python reports the switch done.
let lc={raf:0, hide:0, done:true};
function setLoadPct(p){
  byId('lcFill').style.width=(p*100).toFixed(1)+'%';
  byId('lcPct').textContent=Math.round(p*100)+'%';
}
function switchStart(info){
  const c=byId('loadcard');
  clearTimeout(lc.hide); cancelAnimationFrame(lc.raf);
  lc={t0:performance.now(), exp:Math.max(0.4, info.expected_s||0.6), done:false, info:info,
      raf:0, hide:0, p:0};
  c.className='loadcard show';
  byId('lcTitle').textContent=info.title || ((info.resident||!info.gb ? 'Switching to ' : 'Loading ')+info.name);
  setLoadPct(0);
  byId('pickBtn').classList.add('loading');
  // A switch can't be cancelled, so show the (disabled) send arrow, not Stop.
  byId('stop').classList.remove('show'); byId('send').style.display='';
  tickLoad();
}
function tickLoad(){
  if(lc.done) return;
  const t=(performance.now()-lc.t0)/1000;
  lc.p=Math.max(lc.p, 0.95*(1-Math.exp(-2*t/lc.exp)));
  setLoadPct(lc.p);
  const i=lc.info, left=lc.exp-t;
  let sub = i.sub ? i.sub : i.gb ? (i.resident ? 'Already in memory' : '~'+Math.round(i.gb)+' GB into '+hostPoss()+' memory') : 'Cloud model';
  if(!i.resident && (i.gb || i.sub)) sub += left>1.5 ? ' · ~'+Math.ceil(left)+'s left' : ' · almost there…';
  byId('lcSub').textContent=sub;
  lc.raf=requestAnimationFrame(tickLoad);
}
function switchDone(res){
  const c=byId('loadcard');
  if(lc.done && !c.classList.contains('show')) return;
  lc.done=true; cancelAnimationFrame(lc.raf);
  byId('pickBtn').classList.remove('loading');
  const ok=!!(res && res.ok);
  c.classList.add(ok ? 'ok' : 'err');
  byId('lcCheck').textContent = ok ? '✓' : '!';
  if(ok){
    setLoadPct(1);
    byId('lcTitle').textContent=(lc.info ? lc.info.name : 'Model')+' is ready';
    byId('lcSub').textContent=res.elapsed_s>=1 ? 'Loaded in '+res.elapsed_s+'s' : 'Ready';
  } else {
    byId('lcTitle').textContent=(res && res.title) || 'Couldn\'t switch models';
    byId('lcSub').textContent=(res && res.message) || 'unknown error';
    byId('lcSub').title=(res && res.message) || '';
  }
  lc.hide=setTimeout(function(){ c.classList.remove('show'); }, ok ? 1500 : 5000);
  // A load that happened at the start of a run: give the Stop button back.
  if(busy){ byId('stop').classList.add('show'); byId('send').style.display='none'; }
  modelReady();
}

// ------------------------------------------------------ heavy-model confirm
function confirmHeavy(r, onOk){
  byId('hvTitle').textContent='Load '+(r.name||r.tag)+'?';
  byId('hvDetail').textContent='~'+Math.round(r.ram_gb||0)+' GB'
    +(r.tok_s ? ' · ~'+Math.round(r.tok_s)+' tok/s' : '')
    +' · loads in ~'+Math.max(1, Math.round(r.load_s||0))+'s and pushes other models out of '+hostPoss()+' memory.';
  byId('heavyModal').style.display='flex';
  byId('hvOk').onclick=function(){ closeHeavy(); onOk(); };
  byId('hvOk').focus();
}
function closeHeavy(){ byId('heavyModal').style.display='none'; }

byId('mode').addEventListener('change', function(){
  if(ready()) window.pywebview.api.set_mode(this.value); });

function setStatus(t){ byId('status').textContent=t||''; }
function modelStatus(t){ setStatus(t); }      // pushed from Python during warm
function setActiveModel(tag){                  // "switch done" signal from Python
  if(tag) currentModel=tag;
  updatePickBtn(); renderMenu(); renderEffort();
  setBusy(false);
}

// ------------------------------------------------- effort ("smartness") scale
// Five stops like Claude's effort levels. What each does depends on the model:
// the backend maps it onto the model's own thinking levels (shown in the tip),
// plus the step budget and an effort note in the system prompt.
const EFFORTS=['low','medium','high','xhigh','max'];
const EFFORT_NAME={low:'Low',medium:'Medium',high:'High',xhigh:'Extra high',max:'Max'};
const EFFORT_STEPS={low:10,medium:20,high:30,xhigh:40,max:60};
let currentEffort='medium';
function effortInfo(e){
  const row=rowsByTag[currentModel];
  const m=row && row.effort_map ? row.effort_map[e] : '';
  return EFFORT_NAME[e]+(m ? ' · '+m : '')+' · up to '+EFFORT_STEPS[e]+' steps';
}
function renderEffort(){
  const i=Math.max(0, EFFORTS.indexOf(currentEffort));
  byId('efill').style.width=(i*25)+'%';
  byId('etrack').querySelectorAll('.e-stop').forEach(function(b, j){
    b.classList.toggle('on', j<=i); b.classList.toggle('cur', j===i);
  });
  byId('eval').textContent=EFFORT_NAME[currentEffort];
  byId('effort').setAttribute('data-level', currentEffort);
}
function setEffort(e, push){
  if(EFFORTS.indexOf(e)<0) return;
  const changed=e!==currentEffort;
  currentEffort=e; renderEffort();
  if(push!==false && changed && ready()) window.pywebview.api.set_effort(e);
}
function showTip(e){ const t=byId('etip'); t.textContent=effortInfo(e); t.classList.add('show'); }
function hideTip(){ byId('etip').classList.remove('show'); }
function effortAt(x){
  const r=byId('etrack').getBoundingClientRect();
  const f=Math.min(1, Math.max(0, (x-r.left)/r.width));
  return EFFORTS[Math.round(f*4)];
}
(function(){
  const tr=byId('etrack'); let dragging=false;
  tr.addEventListener('pointerdown', function(e){ dragging=true; tr.setPointerCapture(e.pointerId);
    const v=effortAt(e.clientX); setEffort(v); showTip(v); });
  tr.addEventListener('pointermove', function(e){
    const v=effortAt(e.clientX);
    if(dragging && v!==currentEffort) setEffort(v);
    showTip(dragging ? currentEffort : v);
  });
  tr.addEventListener('pointerup', function(){ dragging=false; });
  tr.addEventListener('pointerleave', function(){ if(!dragging) hideTip(); });
  byId('effort').addEventListener('keydown', function(e){
    const i=EFFORTS.indexOf(currentEffort);
    if(e.key==='ArrowRight' && i<4){ e.preventDefault(); setEffort(EFFORTS[i+1]); showTip(currentEffort); }
    else if(e.key==='ArrowLeft' && i>0){ e.preventDefault(); setEffort(EFFORTS[i-1]); showTip(currentEffort); }
  });
  byId('effort').addEventListener('blur', hideTip);
})();

// ------------------------------------------------------------ token meter
let usage=null;
function fmtK(n){ n=n||0;
  if(n>=1024 && n%1024===0) return (n/1024>=1024 ? (n/1048576)+'M' : (n/1024)+'K');
  if(n>=1e6) return (n/1e6).toFixed(n>=1e7?0:1).replace(/\.0$/,'')+'M';
  if(n>=1000) return (n/1000).toFixed(n>=1e5?0:1).replace(/\.0$/,'')+'K';
  return String(n); }
function usageUpdate(u){ if(u) usage=u; renderTok(); }
function renderTok(){
  const u=usage||{}; const cap=u.num_ctx||0, used=u.used||0;
  const pct=cap ? Math.min(1, used/cap) : 0;
  const C=2*Math.PI*8, fg=byId('ringFg');
  fg.style.strokeDasharray=C; fg.style.strokeDashoffset=C*(1-pct);
  fg.style.stroke = pct>=.9 ? 'var(--bad)' : pct>=.7 ? 'var(--gate-line)' : 'var(--accent)';
  byId('tokTxt').textContent=(u.estimated && used ? '~' : '')+fmtK(used)+' / '+(cap ? fmtK(cap) : '—');
  const l=u.last;
  byId('tokRate').textContent=(l && l.tok_per_s && (l.output_tokens||0)>=8) ? l.tok_per_s+' tok/s' : '';
  if(byId('tokpop').classList.contains('show')) renderTokPop();
}
function tpRow(box, k, v){ const r=el('div','tp-r'); r.appendChild(el('span','k',k)); r.appendChild(el('span','v',v)); box.appendChild(r); }
function renderTokPop(){
  const u=usage||{}; const box=byId('tokpop'); box.innerHTML='';
  const cap=u.num_ctx||0, used=u.used||0, pct=cap ? Math.round(used/cap*100) : 0;
  box.appendChild(el('div','tp-h','Context window'));
  tpRow(box, u.estimated ? 'In use (estimate)' : 'In use', fmtN(used)+' / '+(cap?fmtN(cap):'—')+'  ('+pct+'%)');
  const bar=el('div','tp-bar'); const f=el('div'); f.style.width=Math.min(100,pct)+'%';
  if(pct>=90) f.style.background='var(--bad)'; else if(pct>=70) f.style.background='var(--gate-line)';
  bar.appendChild(f); box.appendChild(bar);
  if(u.budget) tpRow(box, 'History kept up to', fmtN(u.budget)+' tokens');
  if(u.model_ctx) tpRow(box, 'Model maximum', fmtN(u.model_ctx)+' tokens');
  const l=u.last;
  box.appendChild(el('div','tp-h','Last response'+(l && l.model ? ' · '+l.model : '')));
  if(l){
    tpRow(box, 'Input', fmtN(l.prompt_tokens)+(l.cached_tokens ? '  ('+fmtN(l.cached_tokens)+' cached)' : ''));
    tpRow(box, 'Output', fmtN(l.output_tokens)+' tokens');
    if(l.tok_per_s) tpRow(box, 'Speed', l.tok_per_s+' tok/s');
    if(l.ttft_s!=null) tpRow(box, 'First token', l.ttft_s+' s');
    if(l.load_s) tpRow(box, 'Model load', l.load_s+' s');
    tpRow(box, 'Total', (l.total_s||0)+' s');
  } else box.appendChild(el('div','tp-note','No model call yet in this chat.'));
  const c=u.chat||{}, s=u.session||{};
  box.appendChild(el('div','tp-h','This chat'));
  tpRow(box, 'Input / output', fmtN(c.input_tokens)+' / '+fmtN(c.output_tokens));
  tpRow(box, 'Model calls', fmtN(c.calls));
  box.appendChild(el('div','tp-h','Since launch'));
  tpRow(box, 'Input / output', fmtN(s.input_tokens)+' / '+fmtN(s.output_tokens));
  tpRow(box, 'Model calls', fmtN(s.calls));
  box.appendChild(el('div','tp-note','Counts come straight from Ollama. Input is re-sent every call (agent steps re-read the whole chat); cached tokens skip re-processing.'));
}
byId('tok').addEventListener('click', function(e){
  e.stopPropagation();
  const p=byId('tokpop');
  if(p.classList.contains('show')){ p.classList.remove('show'); return; }
  renderTokPop(); p.classList.add('show');
  if(ready()) window.pywebview.api.usage_info().then(function(u){ usageUpdate(u); });
});
byId('tokpop').addEventListener('click', function(e){ e.stopPropagation(); });
document.addEventListener('click', function(){ closeMenu(); closeHostMenu(); byId('tokpop').classList.remove('show'); });
document.addEventListener('keydown', function(e){
  if(e.key==='Escape'){ closeMenu(); closeHostMenu(); closeHeavy(); closeDiag(); byId('tokpop').classList.remove('show'); }
});

// ------------------------------------------------------- code mode: project
function setProject(path){
  const name = path ? String(path).split(/[\\/]/).filter(Boolean).pop() : 'workspace';
  const nm=byId('projectName'); if(nm) nm.textContent = name || 'workspace';
  const b=byId('projectBtn'); if(b) b.title='Project folder: '+path+'  (file tools operate here)';
}
byId('projectBtn').addEventListener('click', function(){
  if(!ready() || busy) return;
  const b=this; b.disabled=true;
  window.pywebview.api.open_project_folder().then(function(r){
    b.disabled=false;
    if(!r) return;
    if(r.busy){ setStatus('busy — open a folder after the run finishes'); return; }
    if(r.ok && r.workspace){ setProject(r.workspace); setStatus('project: '+r.workspace); }
    else if(r.error){ setStatus('folder error: '+r.error); }
  });
});

function applyState(st){
  if(!st) return;
  if(st.target) setHost(st.target);
  allRows=st.rows||[]; rowsByTag={};
  allRows.forEach(function(r){ rowsByTag[r.tag]=r; });
  if(st.active) currentModel=st.active;
  updatePickBtn(); renderMenu();
  if(st.mode) byId('mode').value=st.mode;
  if(st.effort){ currentEffort=st.effort; }
  renderEffort();
  // status dot + banner
  const dot=byId('dot'); const up = st.ollama_reachable===true;
  dot.classList.toggle('ok',up);
  let tip;
  if(!up) tip='Can\'t reach the models on '+hostName2();
  else if(HOST.kind==='local' && HOST.lazy) tip='This computer — chat starts when a model loads';
  else if(HOST.where==='the Mac') tip='Connected to the Mac ('+(st.native_url||'')+')';
  else tip='Connected to '+HOST.label+(st.native_url ? ' ('+st.native_url+')' : '');
  dot.title = tip+' — click to troubleshoot';
  byId('banner').classList.toggle('show', !up);
  if(st.workspace) setProject(st.workspace);
  if(st.usage) usageUpdate(st.usage);
}

// ------------------------------------------------- "Running on": the host
// The computer whose AI models chat uses: This computer (its own graphics card),
// the Mac over SSH, or a host on the network. The AI Suite hub shares the choice.
let HOST={id:'', label:'Mac Studio', kind:'ssh', where:'the Mac', can_download:true, lazy:false,
          card:'', card_text:'', store:{}};
let hostTargets=[], switching=false, hostAsked={};
function hostWhere(){ return HOST.where || 'the host'; }
function hostPoss(){ const w=hostWhere(); return /s$/.test(w) ? w+'\'' : w+'\'s'; }
function hostName2(){ return HOST.kind==='local' ? 'this computer' : (HOST.label||'the host'); }
// Whose memory Discover's "too big" mark is about: the chat card's (the Mac: its own).
function fitPoss(){
  const c=HOST.card||'';
  if(HOST.kind==='ssh' || !c || /^the /i.test(c)) return hostPoss()+' memory';
  return 'the '+c+'\'s memory';
}
function setHost(t){
  if(!t) return;
  HOST=Object.assign({}, HOST, t);
  byId('hostName').textContent=HOST.label||'—';
  byId('hostBtn').title='Chat runs on '+(HOST.label||'?')+(HOST.card_text ? ' · '+HOST.card_text : '')
    +' — click to change';
  hostTexts();
  if(byId('hostmenu').classList.contains('show')) renderHostMenu();
}
function hostTexts(){
  const mac=HOST.where==='the Mac';
  byId('bannerText').textContent='Can\'t reach the AI models on '+(mac ? 'the Mac Studio' : hostName2())+'.';
  byId('diagIntro').textContent = HOST.kind==='local'
    ? 'Checks that this computer can run the AI models itself: Ollama, the graphics card set up for chat, the chat engine and a test reply. Stops at the first thing that\'s broken.'
    : 'Checks everything between this PC and the AI models on '+(mac ? 'the Mac' : HOST.label)+', basic to advanced, and stops at the first thing that\'s broken.';
  byId('dscSum').textContent='Chat models in GGUF format — the kind '+hostPoss()+' Ollama can run. 💀 = unfiltered.';
  byId('dscNote').textContent='Downloads go to '+hostWhere()+' and appear in the model picker when they finish (they also show under Updates while downloading). Only public, ungated repos are listed. Sizes marked ⚠ are too big for '+fitPoss()+'; split files aren\'t supported by Ollama.';
  byId('updNote').textContent='The check asks '+hostPoss()+' Ollama directly, so it compares against the exact build '+hostWhere()+' uses'+(mac ? ' (Apple MLX builds included)' : '')+'. Updates only download what changed and apply the next time the model loads. Keep Bootleg Claude open while one downloads.';
  byId('menuRefresh').title='Re-check what\'s installed on '+hostWhere();
}
function closeHostMenu(){ byId('hostmenu').classList.remove('show'); }
function openHostMenu(){
  if(busy || switching || !ready()) return;
  closeMenu();
  byId('hostmenu').classList.add('show'); renderHostMenu();
  window.pywebview.api.list_targets().then(function(r){
    if(!r) return;
    hostTargets=r.targets||[]; setHost(r.target); renderHostMenu();
    if(!HOST.card_text && !hostAsked[HOST.id]){
      const id=HOST.id;
      window.pywebview.api.target_info(false).then(function(t){ hostAsked[id]=true; setHost(t); renderHostMenu(); });
    }
  });
}
function renderHostMenu(){
  const m=byId('hostmenu'); m.innerHTML='';
  m.appendChild(el('div','m-sec','Run chat on'));
  const list=hostTargets.length ? hostTargets : [{id:HOST.id, label:HOST.label, kind:HOST.kind, role:HOST.role}];
  list.forEach(function(t){
    const sel=t.id===HOST.id;
    const row=el('div','h-row'+(sel?' active':'')); row.tabIndex=0; row.setAttribute('role','option');
    const main=el('div','h-main'); main.appendChild(el('div','h-name',t.label));
    let sub = t.kind==='local' ? 'This computer\'s own graphics card' : t.kind==='ssh' ? 'Over SSH'
            : 'On your network'+(t.role==='user' ? ' · chat only' : '');
    if(sel){
      if(HOST.card_text) sub=HOST.card_text+' · '+sub;
      else if(!hostAsked[HOST.id]) sub='checking which card does chat…';
    }
    main.appendChild(el('div','h-sub',sub));
    row.appendChild(main); row.appendChild(el('div','h-check', sel ? '✓' : ''));
    row.onclick=function(e){ e.stopPropagation(); pickTarget(t.id); };
    row.onkeydown=function(e){ if(e.key==='Enter'||e.key===' '){ e.preventDefault(); pickTarget(t.id); } };
    m.appendChild(row);
  });
  m.appendChild(el('div','h-foot','The open chat stays when you switch. Add or remove hosts in the AI Suite — it uses the same choice.'));
}
function pickTarget(id){
  closeHostMenu();
  if(id===HOST.id || busy || switching || !ready()) return;
  // Lock the composer now, not when Python's targetSwitching arrives: a keystroke in
  // between would start loading a model on the host being left.
  setSwitching(true);
  window.pywebview.api.switch_target(id).then(function(r){
    if(r && r.started) return;                    // targetDone unlocks it
    setSwitching(false);
    if(!r) return;
    if(r.busy){ setStatus(r.message||'busy — switch when the current task finishes'); return; }
    if(r.ok===false){ setStatus(r.message||'couldn\'t switch hosts'); return; }
    if(r.state) applyState(r.state);
  }, function(){ setSwitching(false); });
}
function setSwitching(v){
  switching=v;
  ['ta','send','pickBtn','newchat','hostBtn','mode'].forEach(function(id){ const e=byId(id); if(e) e.disabled=v; });
  byId('sidebar').classList.toggle('busy', v);
  byId('hostBtn').classList.toggle('loading', v);
  if(v){ closeMenu(); closeHostMenu(); }
}
// Pushed FROM Python while a switch runs, and when it's done.
function targetSwitching(info){
  setSwitching(true);
  byId('hostName').textContent=(info && info.label) || '…';
  setStatus('Switching to '+((info && info.label) || 'another host')+'…');
}
function targetDone(res){
  setSwitching(false);
  if(res && res.state) applyState(res.state);
  setStatus((res && res.message) || '');
  prepared=false;                       // the new host's model loads when you start typing
  dsc.loaded=false;                     // Discover's "installed" marks belong to the old host
  loadDogmas(); loadAxioms();
  const tab=document.querySelector('.tab.active');
  if(byId('settingsModal').style.display!=='none' && tab) showTab(tab.getAttribute('data-tab'));
  const ta=byId('ta'); if(ta) ta.focus();
}
function targetInfo(t){ if(t && t.id) hostAsked[t.id]=true; setHost(t); }
byId('hostBtn').addEventListener('click', function(e){
  e.stopPropagation();
  if(byId('hostmenu').classList.contains('show')) closeHostMenu(); else openHostMenu();
});
byId('hostmenu').addEventListener('click', function(e){ e.stopPropagation(); });
// The AI Suite hub may have picked another host while this window was in the background.
window.addEventListener('focus', function(){
  if(!busy && !switching && ready()) window.pywebview.api.sync_target();
});

// ------------------------------------------------------------ troubleshooter
const DIAG_ICON={running:'', ok:'✓', warn:'!', fail:'✕', skip:'–'};
function openDiag(run){ byId('diagModal').style.display='flex'; if(run) runDiag(); }
function closeDiag(){ byId('diagModal').style.display='none'; }
function runDiag(){
  if(!ready()) return;
  byId('diagSteps').innerHTML=''; byId('diagVerdict').innerHTML='';
  byId('diagRun').disabled=true;
  window.pywebview.api.run_diagnostics().then(function(r){
    if(r && r.busy){
      byId('diagRun').disabled=false;
      byId('diagVerdict').appendChild(el('div','diag-detail','Busy just now (a check, a fix or a host switch is still finishing) — try again in a moment.'));
    }
  });
}
// Pushed FROM Python as each step starts ('running') and finishes.
function diagStep(st){
  let row=byId('diag-'+st.id);
  if(!row){ row=el('div','diag-step'); row.id='diag-'+st.id; byId('diagSteps').appendChild(row); }
  row.className='diag-step '+st.state; row.innerHTML='';
  const ic=el('div','diag-ic '+st.state);
  if(st.state==='running') ic.innerHTML='<span class="spin" style="margin:0"></span>'; else ic.textContent=DIAG_ICON[st.state]||'';
  const main=el('div','diag-main'); main.appendChild(el('div','diag-title',st.title));
  if(st.detail) main.appendChild(el('div','diag-detail',st.detail));
  row.appendChild(ic); row.appendChild(main);
  if(st.state!=='running' && st.state!=='skip') row.appendChild(el('div','diag-ms', st.ms>=1000 ? (st.ms/1000).toFixed(1)+'s' : st.ms+'ms'));
}
function diagDone(failed){
  byId('diagRun').disabled=false;
  const v=byId('diagVerdict'); v.innerHTML='';
  const box=el('div','diag-verdict '+(failed?'fail':'ok'));
  if(!failed){ box.textContent = HOST.kind==='local'
      ? 'Everything checks out — this computer runs its models and they answer.'
      : 'Everything checks out — '+(HOST.where==='the Mac' ? 'the Mac' : HOST.label)+' and its models are reachable and answering.';
    v.appendChild(box); return; }
  box.appendChild(el('div',null,'Stopped at “'+failed.title+'” — the steps after it can\'t run until this is fixed.'));
  if(failed.fix){
    const b=el('button','ubtn primary',failed.fix.label);
    b.onclick=function(){
      b.disabled=true; b.textContent='Working…';
      window.pywebview.api.diag_fix(failed.fix.action).then(function(r){
        if(r && r.ok){ runDiag(); }
        else { b.disabled=false; b.textContent=failed.fix.label;
               box.appendChild(el('div','diag-detail','Fix didn\'t work: '+((r && r.message)||'unknown error'))); }
      });
    };
    box.appendChild(b);
  }
  v.appendChild(box);
}
byId('dot').addEventListener('click', function(){ openDiag(true); });

function doRetry(btn){
  if(!ready()) return;
  btn.disabled=true; btn.textContent='Checking…';
  window.pywebview.api.refresh_status().then(function(st){
    btn.disabled=false; btn.textContent='Retry';
    if(st && st.busy){ setStatus('busy — retry shortly'); return; }
    applyState(st);
  });
}

// ------------------------------------------------------------- conversations
function loadConversations(){
  if(!ready()) return;
  window.pywebview.api.list_conversations().then(function(r){
    if(r) renderThreads(r.conversations, r.current);
  });
}
// Called FROM Python after a run to refresh the sidebar.
function conversationsUpdated(list, current){ renderThreads(list, current); }

function renderThreads(list, current){
  if(current!==undefined) currentConv=current;
  const box=byId('threads'); box.innerHTML='';
  (list||[]).forEach(function(c){
    const row=el('div','thread'+(c.id===currentConv?' active':''));
    row.setAttribute('data-id', c.id);
    const t=el('div','t-title', c.title||'Untitled');
    t.title='Double-click to rename';
    t.ondblclick=function(ev){ ev.stopPropagation(); startRename(t, c.id); };
    const del=el('button','t-del','×'); del.title='Delete';
    del.onclick=function(ev){
      ev.stopPropagation();
      if(del.getAttribute('data-armed')==='1'){ doDelete(c.id); }
      else { del.setAttribute('data-armed','1'); del.textContent='×?';
        setTimeout(function(){ del.setAttribute('data-armed','0');
          del.textContent='×'; }, 1600); }
    };
    row.appendChild(t); row.appendChild(del);
    row.onclick=function(){ openThread(c.id); };
    box.appendChild(row);
  });
}

// Inline rename (WebView2 disables window.prompt, so edit in place).
function startRename(t, id){
  if(busy) return;
  t.setAttribute('data-orig', t.textContent);
  t.contentEditable='true'; t.classList.add('editing');
  const rng=document.createRange(); rng.selectNodeContents(t);
  const sel=window.getSelection(); sel.removeAllRanges(); sel.addRange(rng);
  t.focus();
  function commit(){
    t.contentEditable='false'; t.classList.remove('editing');
    t.removeEventListener('blur', commit); t.removeEventListener('keydown', key);
    const nn=(t.textContent||'').trim()||'Untitled';
    t.textContent=nn;
    if(ready()) window.pywebview.api.rename_conversation(id, nn).then(function(r){
      if(r && r.busy){ setStatus('busy — finish the current run first'); return; }
      if(r && r.conversations) renderThreads(r.conversations);
    });
  }
  function key(e){
    if(e.key==='Enter'){ e.preventDefault(); t.blur(); }
    else if(e.key==='Escape'){ t.textContent=t.getAttribute('data-orig')||''; t.blur(); }
  }
  t.addEventListener('blur', commit);
  t.addEventListener('keydown', key);
}

function newChat(){
  if(busy || !ready()) return;
  window.pywebview.api.new_chat().then(function(r){
    if(r && r.busy){ setStatus('busy — finish the current run first'); return; }
    currentConv=null; clearToEmpty(); loadConversations();
    if(r && r.usage) usageUpdate(r.usage);
    setStatus(''); byId('ta').focus();
  });
}

function openThread(id){
  if(busy || !ready()) return;
  if(id===currentConv) return;
  window.pywebview.api.load_conversation(id).then(function(r){
    if(!r || r.busy){ setStatus('busy — finish the current run first'); return; }
    if(r.ok===false){ setStatus('could not open that chat'); return; }
    currentConv=r.id;
    renderTranscript(r.turns);
    if(r.mode) byId('mode').value=r.mode;
    if(r.active){ currentModel=r.active; updatePickBtn(); renderMenu(); renderEffort(); }
    prepared=false;   // the thread's model loads when you start typing, not on open
    // The backend already applied this thread's effort; just mirror it.
    if(r.effort) setEffort(r.effort, false);
    if(r.usage) usageUpdate(r.usage);
    loadConversations();
    setStatus(r.model_note||'');
  });
}

function doDelete(id){
  if(!ready()) return;
  window.pywebview.api.delete_conversation(id).then(function(r){
    if(!r) return;
    if(r.busy){ setStatus('busy — finish the current run first'); return; }
    if(r.cleared){ currentConv=null; clearToEmpty();
      window.pywebview.api.usage_info().then(usageUpdate); }
    renderThreads(r.conversations, r.current);
  });
}

// ------------------------------------------------------------------- startup
// ------------------------------------------------------- agent dogmas
// Where the axioms / dogmas are kept: on the host chat runs on.
function showWhere(id, r){
  const e=byId(id); if(!e || !r || !r.where) return;
  e.textContent = r.online===false
    ? 'Can\'t reach '+r.where+' — showing '+(r.source==='cache' ? 'the copy read from it earlier' : 'this computer\'s copy')
    : 'Saved on '+r.where;
}
function saveResult(stateId, whereId, r){
  const e=byId(stateId); if(!e) return;
  if(r && r.ok===false){
    e.textContent='not saved — '+(r.error||'the host didn\'t answer');
    // A refused save brings the host's own text: the box now shows that, not this computer's copy.
    if(r.conflict) showWhere(whereId, r);
    return;
  }
  e.textContent='saved ✓'; showWhere(whereId, r);
  setTimeout(function(){ if(e.textContent==='saved ✓') e.textContent=''; }, 1500);
}
// One auto-saving text box kept on the host (dogmas, axioms). It reads fresh each time its
// tab opens, saves one change at a time, and every save names the version it edits: when
// another computer changed the text meanwhile, the host refuses and the newer text is shown
// instead of being overwritten.
function hostText(area, stateId, whereId, field, getFn, setFn){
  const s={ver:null, timer:null, saving:false, again:false, edits:0};
  s.load=function(){
    if(!ready()) return;
    const seen=s.edits;
    window.pywebview.api[getFn]().then(function(r){
      if(!r) return;
      // Never replace text the user is typing or saving.
      if(typeof r[field]==='string' && seen===s.edits && !s.saving && !s.timer){
        byId(area).value=r[field]; s.ver=(r.version===undefined ? null : r.version);
      }
      showWhere(whereId, r);
    });
  };
  s.took=function(r){            // a save or revert came back
    if(r && r.conflict){
      clearTimeout(s.timer); s.timer=null; s.again=false; s.edits++;
      if(typeof r[field]==='string') byId(area).value=r[field];
      s.ver=(r.version===undefined ? null : r.version);
    } else if(r && r.ok!==false && r.version!==undefined){
      s.ver=r.version;
    }
  };
  s.save=function(){
    if(!ready()) return;
    if(s.saving){ s.again=true; return; }
    s.saving=true; s.again=false;
    window.pywebview.api[setFn](byId(area).value, s.ver).then(function(r){
      s.saving=false; s.took(r);
      saveResult(stateId, whereId, r);
      if(s.again){ s.again=false; s.save(); }
    }, function(){ s.saving=false; });
  };
  byId(area).addEventListener('input', function(){
    s.edits++;
    const st=byId(stateId); if(st) st.textContent='saving…';
    clearTimeout(s.timer);
    s.timer=setTimeout(function(){ s.timer=null; s.save(); }, 600);
  });
  return s;
}
const dogmaBox=hostText('dogmas', 'dogmaState', 'dogmaWhere', 'dogmas', 'get_dogmas', 'set_dogmas');
function loadDogmas(){ dogmaBox.load(); }

// ------------------------------------------------------------ themes
const THEME_VARS=['bg','panel','panel2','line','ink','muted','faint','accent','accent-ink','user','chip','gate','gate-line','ok','bad'];
const THEMES={
  claude:{name:'Claude',bg:'#1f1e1d',panel:'#262523',panel2:'#2f2e2b',line:'#3a3835',ink:'#ecece9',muted:'#a6a29b',faint:'#7c7871',accent:'#d97757','accent-ink':'#ffffff',user:'#34322f',chip:'#232221',gate:'#3a2f22','gate-line':'#c9924e',ok:'#5fb87a',bad:'#e0665f'},
  midnight:{name:'Midnight',bg:'#0f1420',panel:'#151b2b',panel2:'#1d2436',line:'#2a3348',ink:'#e6ecf7',muted:'#94a3c0',faint:'#5f6d8a',accent:'#4c8dff','accent-ink':'#ffffff',user:'#1e2740',chip:'#141a28',gate:'#1f2a44','gate-line':'#5a86d6',ok:'#5fd1a0',bad:'#ff6b7a'},
  dracula:{name:'Dracula',bg:'#282a36',panel:'#21222c',panel2:'#343746',line:'#44475a',ink:'#f8f8f2',muted:'#a9adc4',faint:'#6272a4',accent:'#bd93f9','accent-ink':'#282a36',user:'#3a3d4d',chip:'#232530',gate:'#3d3552','gate-line':'#bd93f9',ok:'#50fa7b',bad:'#ff5555'},
  nord:{name:'Nord',bg:'#2e3440',panel:'#2b303b',panel2:'#3b4252',line:'#434c5e',ink:'#eceff4',muted:'#abb2c0',faint:'#7a869c',accent:'#88c0d0','accent-ink':'#2e3440',user:'#3b4252',chip:'#292e38',gate:'#3b4252','gate-line':'#ebcb8b',ok:'#a3be8c',bad:'#bf616a'},
  solarized:{name:'Solarized',bg:'#002b36',panel:'#073642',panel2:'#0a4250',line:'#134e5a',ink:'#eee8d5',muted:'#93a1a1',faint:'#657b83',accent:'#268bd2','accent-ink':'#ffffff',user:'#073642',chip:'#00252e',gate:'#1a3d3a','gate-line':'#b58900',ok:'#859900',bad:'#dc322f'},
  matrix:{name:'Matrix',bg:'#0b0f0b',panel:'#0f150f',panel2:'#141b14',line:'#1f2b1f',ink:'#c8f7c8',muted:'#5fae5f',faint:'#3a6b3a',accent:'#39ff14','accent-ink':'#0b0f0b',user:'#12190f',chip:'#0a0f0a',gate:'#132313','gate-line':'#39ff14',ok:'#39ff14',bad:'#ff5f56'},
  rosepine:{name:'Rosé Pine',bg:'#191724',panel:'#1f1d2e',panel2:'#26233a',line:'#312f44',ink:'#e0def4',muted:'#908caa',faint:'#6e6a86',accent:'#c4a7e7','accent-ink':'#191724',user:'#26233a',chip:'#1b1a2b',gate:'#2a2438','gate-line':'#ebbcba',ok:'#9ccfd8',bad:'#eb6f92'},
  synthwave:{name:'Synthwave',bg:'#1a1030',panel:'#221540',panel2:'#2c1c52',line:'#3d2870',ink:'#f5e6ff',muted:'#c19ee0',faint:'#8560b0',accent:'#ff2fd0','accent-ink':'#ffffff',user:'#2a1a4d',chip:'#180f2a',gate:'#33184a','gate-line':'#00e5ff',ok:'#0affc0',bad:'#ff3860'},
  gruvbox:{name:'Gruvbox',bg:'#282828',panel:'#32302f',panel2:'#3c3836',line:'#504945',ink:'#ebdbb2',muted:'#bdae93',faint:'#928374',accent:'#fe8019','accent-ink':'#282828',user:'#3c3836',chip:'#242020',gate:'#3c3226','gate-line':'#d79921',ok:'#b8bb26',bad:'#fb4934'},
  hellokitty:{name:'Hello Kitty',icon:'🎀',group:'Sanrio world · light',bg:'#fffafb',panel:'#fff0f3',panel2:'#ffe4ea',line:'#f5c8d2',ink:'#3a2328',muted:'#8a5d66',faint:'#b38c94',accent:'#e4002b','accent-ink':'#ffffff',user:'#ffe0e7',chip:'#fff4f6',gate:'#fff1d6','gate-line':'#e8a33d',ok:'#3f9d5f',bad:'#d6283b'},
  mymelody:{name:'My Melody',icon:'🐰',group:'Sanrio world · light',bg:'#fff7fa',panel:'#ffeef4',panel2:'#fde2ec',line:'#f3c2d5',ink:'#3d2a33',muted:'#8c6474',faint:'#b893a3',accent:'#e8609e','accent-ink':'#ffffff',user:'#fbdbe8',chip:'#fff3f8',gate:'#fff0dc','gate-line':'#e9a24a',ok:'#4aa36a',bad:'#d9475e'},
  kuromi:{name:'Kuromi',icon:'💀',group:'Sanrio world · light',bg:'#faf7fd',panel:'#f2ecfa',panel2:'#e8def6',line:'#d5c5ee',ink:'#231a2e',muted:'#6a5a80',faint:'#998ab0',accent:'#6b3fa0','accent-ink':'#ffffff',user:'#ece2f8',chip:'#f6f1fc',gate:'#fde8f1','gate-line':'#e05a9a',ok:'#4a9a6b',bad:'#c93b6a'},
  cinnamoroll:{name:'Cinnamoroll',icon:'☁️',group:'Sanrio world · light',bg:'#f7fbff',panel:'#edf6fe',panel2:'#e0eefb',line:'#c5ddf4',ink:'#1f3447',muted:'#5c7a94',faint:'#8ea9c1',accent:'#3d98d8','accent-ink':'#ffffff',user:'#dcedfb',chip:'#f2f8ff',gate:'#fff6e0','gate-line':'#e6b04a',ok:'#3f9d7a',bad:'#d9535f'},
  pompompurin:{name:'Pompompurin',icon:'🍮',group:'Sanrio world · light',bg:'#fffcf2',panel:'#fff5dc',panel2:'#ffecc4',line:'#efd59a',ink:'#3b2a17',muted:'#7d6243',faint:'#a99272',accent:'#8b5a2b','accent-ink':'#ffffff',user:'#ffeec7',chip:'#fff9e8',gate:'#fff0d0','gate-line':'#d99a2b',ok:'#5f9a3f',bad:'#c9503a'},
  keroppi:{name:'Keroppi',icon:'🐸',group:'Sanrio world · light',bg:'#f6fdf4',panel:'#eaf8e6',panel2:'#dcf2d6',line:'#bde2b4',ink:'#1e3320',muted:'#557458',faint:'#86a288',accent:'#2f9e44','accent-ink':'#ffffff',user:'#d8f0d2',chip:'#f1faef',gate:'#fff4dc','gate-line':'#e0a03c',ok:'#2a8f6e',bad:'#d6455a'},
  pochacco:{name:'Pochacco',icon:'🐶',group:'Sanrio world · light',bg:'#fbfcfd',panel:'#f1f4f7',panel2:'#e6ebf0',line:'#d2dae2',ink:'#1f2328',muted:'#5f6b77',faint:'#929fac',accent:'#1f8fd6','accent-ink':'#ffffff',user:'#e3eef8',chip:'#f5f8fa',gate:'#fff6d6','gate-line':'#e8b820',ok:'#3a9e5c',bad:'#d64545'},
  twinstars:{name:'Little Twin Stars',icon:'⭐',group:'Sanrio world · light',bg:'#fbf8ff',panel:'#f3eefe',panel2:'#e9e1fb',line:'#d7cbf2',ink:'#2b2540',muted:'#6d6489',faint:'#9c94b5',accent:'#8172dc','accent-ink':'#ffffff',user:'#fde6f1',chip:'#f7f3fe',gate:'#e5f2ff','gate-line':'#5fa8e8',ok:'#4aa38a',bad:'#d9577a'},
  gudetama:{name:'Gudetama',icon:'🍳',group:'Sanrio world · light',bg:'#fffdf6',panel:'#fff7e0',panel2:'#fff0c4',line:'#f1db92',ink:'#3a2c12',muted:'#7b6a45',faint:'#a99973',accent:'#e08e0b','accent-ink':'#ffffff',user:'#fff1bf',chip:'#fffbec',gate:'#ffe9d9','gate-line':'#d9702c',ok:'#5c9a3a',bad:'#cc4a3a'},
  badtzmaru:{name:'Badtz-Maru',icon:'🐧',group:'Sanrio world · light',bg:'#fafafa',panel:'#f0f0f0',panel2:'#e6e6e6',line:'#d2d2d2',ink:'#141414',muted:'#555555',faint:'#8a8a8a',accent:'#1b1b1b','accent-ink':'#ffffff',user:'#ececec',chip:'#f6f6f6',gate:'#fff4d6','gate-line':'#f0a500',ok:'#3a9e5c',bad:'#d9342b'},
  paper:{name:'Paper (light)',bg:'#faf9f6',panel:'#f1efe9',panel2:'#e9e6df',line:'#dcd8cf',ink:'#2b2926',muted:'#6b6660',faint:'#94908a',accent:'#c25b3a','accent-ink':'#ffffff',user:'#eae7df',chip:'#eeece6',gate:'#f4e9d8','gate-line':'#c9924e',ok:'#3f9d5f',bad:'#cc4b45'}
};
let currentTheme='claude', customVars={};
function applyVars(o){ THEME_VARS.forEach(function(k){ if(o[k]) document.documentElement.style.setProperty('--'+k,o[k]); }); }
function applyTheme(name,custom){ const t=THEMES[name]||THEMES.claude; applyVars(t); if(custom) applyVars(custom); currentTheme=(THEMES[name]?name:'claude'); customVars=custom||{}; }
function persistTheme(){ if(ready()) window.pywebview.api.set_theme({name:currentTheme,custom:customVars}); }
function renderThemeGrid(){ const g=byId('themegrid'); g.innerHTML=''; let lastGroup='';
  Object.keys(THEMES).filter(function(id){ return !THEMES[id].group; })
    .concat(Object.keys(THEMES).filter(function(id){ return THEMES[id].group; }))
    .forEach(function(id){ const t=THEMES[id];
    if(t.group && t.group!==lastGroup){ g.appendChild(el('div','themegroup',t.group)); lastGroup=t.group; }
    const c=el('div','themecard'+(id===currentTheme?' active':''));
    // Each card previews its own theme.
    c.style.background=t.panel; c.style.borderColor=t.line;
    c.onclick=function(){ customVars={}; applyTheme(id,{}); persistTheme(); renderThemeGrid(); renderCustom(); };
    const sw=el('div','sw'); ['bg','panel2','accent','ink','gate-line'].forEach(function(k){ const d=el('span','dot2'); d.style.background=t[k]; sw.appendChild(d); });
    c.appendChild(sw); const nm=el('div','tn',(t.icon ? t.icon+'  ' : '')+t.name); nm.style.color=t.ink; c.appendChild(nm); g.appendChild(c); }); }
const CUSTOM_KEYS=[['bg','Background'],['accent','Accent'],['user','Your bubble'],['ink','Text']];
function renderCustom(){ const r=byId('customrow'); r.innerHTML=''; const base=THEMES[currentTheme]||THEMES.claude; CUSTOM_KEYS.forEach(function(p){ const k=p[0]; const w=el('label','cust'); const inp=document.createElement('input'); inp.type='color'; inp.value=customVars[k]||base[k]||'#000000'; inp.oninput=function(){ customVars[k]=inp.value; document.documentElement.style.setProperty('--'+k,inp.value); }; inp.onchange=persistTheme; w.appendChild(inp); w.appendChild(el('span','cl',p[1])); r.appendChild(w); }); }
function showTab(name){ ['dogmas','axioms','themes','system','updates','discover'].forEach(function(t){ const p=byId('tab-'+t); if(p) p.style.display=(t===name?'block':'none'); }); document.querySelectorAll('.tab').forEach(function(b){ b.classList.toggle('active', b.getAttribute('data-tab')===name); }); if(name==='dogmas') loadDogmas(); if(name==='axioms') loadAxioms(); if(name==='system') loadSystem(); if(name==='updates') loadUpdates(); if(name==='discover' && !dsc.loaded) searchHF(); }
function openSettings(tab){ renderThemeGrid(); renderCustom(); showTab(tab||'dogmas'); byId('settingsModal').style.display='flex'; }
function closeSettings(){ byId('settingsModal').style.display='none'; }
function resetCustom(){ customVars={}; applyTheme(currentTheme,{}); persistTheme(); renderCustom(); }
function loadTheme(){ if(!ready()) return; window.pywebview.api.get_theme().then(function(t){ if(t) applyTheme(t.name||'claude',t.custom||{}); }); }
byId('settingsBtn').addEventListener('click', function(){ openSettings('dogmas'); });

// ------------------------------------------------------------ model updates
let upd=null;
function fmtBytes(n){ n=n||0;
  if(n>=1e9) return (n/1e9).toFixed(n>=1e11?0:1)+' GB';
  if(n>=1e6) return Math.round(n/1e6)+' MB';
  return Math.max(1, Math.round(n/1e3))+' KB'; }
function ago(ts){ if(!ts) return ''; const s=Math.max(0, Date.now()/1000-ts);
  if(s<60) return 'just now'; if(s<3600) return Math.round(s/60)+' min ago';
  if(s<86400) return Math.round(s/3600)+' h ago'; return Math.round(s/86400)+' d ago'; }
// Pushed FROM Python whenever the update state changes (and after launch checks).
function updatesState(p){
  if(!p || p.busy) return;
  upd=p;
  syncDiscover();
  byId('settingsBtn').classList.toggle('badge', (p.available||0)>0);
  byId('settingsBtn').title=(p.available ? p.available+' model update'+(p.available>1?'s':'')+' available — ' : '')+'Settings';
  if(byId('tab-updates').style.display!=='none') renderUpdates();
}
function loadUpdates(){ if(ready()) window.pywebview.api.get_updates().then(updatesState); }
function checkUpdates(){
  if(!ready()) return;
  const b=byId('updCheck'); b.disabled=true; b.textContent='Checking…';
  window.pywebview.api.check_updates().then(function(p){
    b.disabled=false; b.textContent='Check for updates'; updatesState(p);
  });
}
function updateModels(names){ if(ready() && names.length) window.pywebview.api.start_updates(names).then(updatesState); }
function cancelUpdates(){ if(ready()) window.pywebview.api.cancel_updates().then(updatesState); }
function progText(pr){
  if(!pr || !pr.total) return [(pr && pr.status) || 'starting…', ''];
  const pct=Math.min(100, Math.floor(pr.completed/pr.total*100));
  const left=pr.rate>0 ? Math.ceil((pr.total-pr.completed)/pr.rate) : 0;
  const eta=left ? (left>90 ? Math.round(left/60)+' min left' : left+'s left') : '';
  return [pct+'% · '+fmtBytes(pr.completed)+' of '+fmtBytes(pr.total),
          (pr.rate>0 ? fmtBytes(pr.rate)+'/s' : '')+(eta ? ' · '+eta : '')];
}
function renderUpdates(){
  const p=upd||{models:[]};
  const sum=byId('updSum');
  const owner=p.can_download!==false;
  sum.classList.toggle('err', !!p.error);
  if(!owner) sum.textContent='Only the owner of '+HOST.label+' can check for and download models there. You can still chat with the models it has.';
  else if(p.checking) sum.textContent='Checking each model with '+hostPoss()+' Ollama…';
  else if(p.error) sum.textContent=p.error;
  else if(!p.checked_at) sum.textContent='Not checked yet.';
  else sum.textContent=(p.available ? p.available+' update'+(p.available>1?'s':'')+' available' : 'Everything is up to date')+' · checked '+ago(p.checked_at);
  byId('updCheck').disabled=!!p.checking || !owner;
  if(p.settings){ byId('updOnLaunch').checked=!!p.settings.check_on_launch; byId('updAuto').checked=!!p.settings.auto_install; }
  const acts=byId('updActions'); acts.innerHTML='';
  const ready_=owner ? p.models.filter(function(m){ return m.status==='update'; }).map(function(m){ return m.name; }) : [];
  if(ready_.length>1){ const b=el('button','ubtn primary','Update all ('+ready_.length+')');
    b.onclick=function(){ updateModels(ready_); }; acts.appendChild(b); }
  if(p.running || (p.queue||[]).length){ const b=el('button','ubtn','Cancel updates');
    b.onclick=cancelUpdates; acts.appendChild(b); }
  const list=byId('updList'); list.innerHTML='';
  p.models.forEach(function(m){
    const row=el('div','upd-row'+(m.status==='update'||m.status==='updating' ? ' hot' : ''));
    row.setAttribute('data-name', m.name);
    const line=el('div','upd-line');
    const main=el('div','upd-main');
    main.appendChild(el('div','upd-name', (m.uncensored ? '💀 ' : '')+(m.title||m.name)));
    main.appendChild(el('div','upd-tag', m.name+(m.size ? ' · '+fmtBytes(m.size) : '')));
    const side=el('div','upd-side');
    if(m.status==='current') side.appendChild(el('span','pill ok','Up to date'));
    else if(m.status==='update'){
      side.appendChild(el('span',null, 'New build'+(m.download_bytes ? ' · '+fmtBytes(m.download_bytes) : '')));
      if(owner){ const b=el('button','ubtn primary small','Update'); b.onclick=function(){ updateModels([m.name]); };
        side.appendChild(b); }
    } else if(m.status==='queued') side.appendChild(el('span','pill','Queued'));
    else if(m.status==='updating') side.appendChild(el('span','pill new','Updating…'));
    else if(m.status==='updated') side.appendChild(el('span','pill ok','Updated ✓'));
    else if(m.status==='unavailable'){ const s=el('span','pill','Not on ollama.com'); s.title=m.error||''; side.appendChild(s); }
    else if(m.status==='error'){ const s=el('span','pill bad','Check failed'); s.title=m.error||''; side.appendChild(s); }
    line.appendChild(main); line.appendChild(side); row.appendChild(line);
    if(m.status==='updating'){
      const pr=el('div','upd-prog'); const bar=el('div','upd-bar'); const f=el('div'); bar.appendChild(f);
      const tx=el('div','upd-ptext'); tx.appendChild(el('span')); tx.appendChild(el('span'));
      pr.appendChild(bar); pr.appendChild(tx); row.appendChild(pr);
      paintProgress(row, m.progress);
    }
    list.appendChild(row);
  });
  const sv=p.server||{}, box=byId('updServer'); box.innerHTML='';
  if(sv.current){
    box.appendChild(document.createTextNode('Ollama on '+hostWhere()+': '));
    box.appendChild(el('b',null,sv.current));
    if(p.server_update){ box.appendChild(document.createTextNode(' · newer release available: '));
      box.appendChild(el('b',null,sv.latest)); box.appendChild(document.createTextNode(' — update the Ollama app on '+hostWhere()+' to get it.')); }
    else if(sv.latest) box.appendChild(document.createTextNode(' (latest)'));
  }
}
function paintProgress(row, pr){
  const f=row.querySelector('.upd-bar div'); if(!f) return;
  const pct=pr && pr.total ? Math.min(100, pr.completed/pr.total*100) : 0;
  f.style.width=pct.toFixed(1)+'%';
  const t=progText(pr), spans=row.querySelectorAll('.upd-ptext span');
  spans[0].textContent=t[0]; spans[1].textContent=t[1];
}
// Pushed FROM Python ~4x/s while a model downloads.
function updateProgress(name, pr){
  if(upd) upd.models.forEach(function(m){ if(m.name===name) m.progress=pr; });
  const sel='[data-name="'+(window.CSS && CSS.escape ? CSS.escape(name) : name)+'"]';
  const row=document.querySelector('.upd-row'+sel); if(row) paintProgress(row, pr);
  const drow=document.querySelector('.dsc-row'+sel); if(drow) paintProgress(drow, pr);
}

// ------------------------------------------------------------ discover (HF)
let dsc={loaded:false, results:[], seq:0, timer:0};
function fmtCount(n){ n=n||0; if(n>=1e6) return (n/1e6).toFixed(1).replace(/\.0$/,'')+'M';
  if(n>=1e3) return (n/1e3).toFixed(1).replace(/\.0$/,'')+'K'; return String(n); }
function agoIso(iso){ return iso ? ago(Date.parse(iso)/1000) : ''; }
function searchHF(){
  if(!ready()) return;
  const seq=++dsc.seq, list=byId('dscList');
  list.innerHTML=''; list.appendChild(el('div','dsc-empty','Searching Hugging Face…'));
  window.pywebview.api.hf_search(byId('dscQ').value, byId('dscSort').value, byId('dscUnf').checked)
    .then(function(r){
      if(seq!==dsc.seq) return;          // a newer search started meanwhile
      dsc.loaded=true; dsc.results=(r && r.results)||[];
      renderDiscover(r && r.error);
    });
}
// Which pull (if any) of this repo is queued / downloading / done right now.
function pullFor(repo){
  const pre=('hf.co/'+repo+':').toLowerCase();
  return ((upd && upd.models)||[]).find(function(m){ return m.name.toLowerCase().indexOf(pre)===0
    && ['queued','updating','updated','error'].indexOf(m.status)>=0; });
}
function renderDiscover(err){
  const list=byId('dscList'); list.innerHTML='';
  if(err){ list.appendChild(el('div','dsc-empty',err)); return; }
  if(!dsc.results.length){ list.appendChild(el('div','dsc-empty','Nothing found. Try another search.')); return; }
  if(HOST.can_download===false) list.appendChild(el('div','dsc-empty','Only the owner of '+HOST.label+' can download models there. You can still browse.'));
  dsc.results.forEach(function(r){
    const row=el('div','upd-row dsc-row'); row.setAttribute('data-repo', r.id);
    const line=el('div','upd-line'), main=el('div','upd-main');
    main.appendChild(el('div','upd-name',(r.unfiltered?'💀 ':'')+r.name));
    const meta=[r.author, '♥ '+fmtCount(r.likes), '⬇ '+fmtCount(r.downloads)];
    if(r.created) meta.push(agoIso(r.created));
    if(r.vision) meta.push('reads images');
    if(r.base) meta.push('based on '+r.base);
    const md=el('div','dsc-meta',meta.join(' · ')); md.title=r.id; main.appendChild(md);
    const side=el('div','upd-side'); side.setAttribute('data-side','1');
    line.appendChild(main); line.appendChild(side); row.appendChild(line);
    list.appendChild(row);
    paintDiscoverRow(row, r);
  });
}
function paintDiscoverRow(row, r){
  const side=row.querySelector('[data-side]'); side.innerHTML='';
  const old=row.querySelector('.upd-prog'); if(old) old.remove();
  const p=pullFor(r.id);
  if(p && (p.status==='queued' || p.status==='updating')){
    row.setAttribute('data-name', p.name);
    side.appendChild(el('span','pill new', p.status==='queued' ? 'Queued' : 'Downloading…'));
    if(p.status==='updating'){
      const pr=el('div','upd-prog'); const bar=el('div','upd-bar'); bar.appendChild(el('div'));
      const tx=el('div','upd-ptext'); tx.appendChild(el('span')); tx.appendChild(el('span'));
      pr.appendChild(bar); pr.appendChild(tx); row.appendChild(pr); paintProgress(row, p.progress);
    }
    return;
  }
  if(p && p.status==='error'){ const s=el('span','pill bad','Failed'); s.title=p.error||''; side.appendChild(s); }
  if((p && p.status==='updated') || (r.installed && r.installed.length)){
    const on=hostWhere(); side.appendChild(el('span','pill ok','On '+on+(r.installed && r.installed.length ? ' ('+r.installed.join(', ')+')' : '')));
  }
  if(HOST.can_download===false) return;
  const b=el('button','ubtn small', (r.installed && r.installed.length) ? 'Another size' : 'Get');
  b.onclick=function(){ openQuants(row, r, b); };
  side.appendChild(b);
}
function openQuants(row, r, btn){
  const prev=row.querySelector('.dsc-get'); if(prev){ prev.remove(); return; }
  btn.disabled=true; btn.textContent='…';
  window.pywebview.api.hf_quants(r.id).then(function(q){
    btn.disabled=false; btn.textContent='Get';
    const box=el('div','dsc-get');
    if(!q || q.error || !q.quants.length){
      box.appendChild(el('span','note', (q && q.error) || 'No single-file GGUF sizes in this repo.'));
      row.appendChild(box); return;
    }
    const sel=document.createElement('select');
    q.quants.slice().reverse().forEach(function(x){
      const o=document.createElement('option'); o.value=x.pull;
      const bad=x.split ? ' — split files, not supported' : (!x.fits ? ' ⚠ too big for '+fitPoss() : '');
      o.textContent=x.quant+' · '+fmtBytes(x.size)+(x.quant===q.recommended ? '  (recommended)' : '')
        +(x.installed ? '  ✓ on '+hostWhere() : '')+bad;
      o.disabled=!!(x.split || !x.fits || x.installed);
      if(x.quant===q.recommended) o.selected=true;
      sel.appendChild(o);
    });
    const go=el('button','ubtn primary small','Download');
    go.onclick=function(){
      const pick=q.quants.find(function(x){ return x.pull===sel.value; });
      if(!pick || sel.selectedOptions[0].disabled) return;
      if(pick.size>40e9 && go.getAttribute('data-armed')!=='1'){
        go.setAttribute('data-armed','1'); go.textContent='Download '+fmtBytes(pick.size)+'?'; return; }
      go.disabled=true;
      window.pywebview.api.hf_download(pick.pull).then(function(p){ updatesState(p); box.remove(); });
    };
    box.appendChild(sel); box.appendChild(go); row.appendChild(box);
  });
}
// Keep Discover rows in step with the download queue.
function syncDiscover(){
  if(!dsc.loaded) return;
  document.querySelectorAll('.dsc-row').forEach(function(row){
    if(row.querySelector('.dsc-get')) return;      // don't wipe an open size picker
    const r=dsc.results.find(function(x){ return x.id===row.getAttribute('data-repo'); });
    if(r) paintDiscoverRow(row, r);
  });
}
byId('dscQ').addEventListener('input', function(){ clearTimeout(dsc.timer); dsc.timer=setTimeout(searchHF, 500); });
byId('dscQ').addEventListener('keydown', function(e){ if(e.key==='Enter'){ clearTimeout(dsc.timer); searchHF(); } });
byId('dscSort').addEventListener('change', searchHF);
byId('dscUnf').addEventListener('change', searchHF);
byId('updOnLaunch').addEventListener('change', function(){
  if(ready()) window.pywebview.api.set_update_settings({check_on_launch:this.checked}); });
byId('updAuto').addEventListener('change', function(){
  if(ready()) window.pywebview.api.set_update_settings({auto_install:this.checked}); });

// ------------------------------------------------------------ system info
function fmtN(n){ return (n||0).toLocaleString(); }
function srow(k,v){ const d=el('div','srow'); d.appendChild(el('span','sk',k)); d.appendChild(el('span','sv',v)); return d; }
function setResearchRadios(r){ if(!r) return;
  document.querySelectorAll('#researchOpts input[name=research]').forEach(function(i){ i.checked=(i.value===r.mode); }); }
document.querySelectorAll('#researchOpts input[name=research]').forEach(function(i){
  i.addEventListener('change', function(){ if(this.checked && ready()) window.pywebview.api.set_research(this.value).then(setResearchRadios); }); });
function loadSystem(){
  if(!ready()) return;
  window.pywebview.api.get_research().then(setResearchRadios);
  byId('ctxInfo').innerHTML=''; byId('memInfo').innerHTML='';
  byId('memInfo').appendChild(el('div','note','checking…'));
  window.pywebview.api.system_info().then(renderSystem);
}
function renderSystem(s){
  if(!s) return;
  const ctx=byId('ctxInfo'); ctx.innerHTML='';
  const used=s.used_tokens||0, budget=s.budget_tokens||0, max=s.context_length||0;
  const pct = budget? Math.min(100, Math.round(used/budget*100)) : 0;
  ctx.appendChild(srow('Active model', s.active||'—'));
  ctx.appendChild(srow('Model max context', max? fmtN(max)+' tokens' : '—'));
  ctx.appendChild(srow('Runtime window', s.num_ctx? fmtN(s.num_ctx)+' tokens'+(s.ctx_why ? ' · '+s.ctx_why : '') : '—'));
  ctx.appendChild(srow('This chat (est.)', '~'+fmtN(used)+' / '+(budget?fmtN(budget):'—')+' tokens'));
  const bar=el('div','bar'); const fill=el('div','fill'); fill.style.width=pct+'%';
  if(pct>=90) fill.style.background='var(--bad)'; else if(pct>=70) fill.style.background='var(--gate-line)';
  bar.appendChild(fill); ctx.appendChild(bar);
  ctx.appendChild(srow('Fill', pct+'%   ('+fmtN(s.msg_count||0)+' messages)'));
  const mem=byId('memInfo'); mem.innerHTML='';
  const t=s.target||HOST;
  ctx.appendChild(srow('Running on', (t.label||'—')+(t.card_text ? ' · '+t.card_text : '')));
  if(t.engine_note) mem.appendChild(el('div','note', t.engine_note));
  if(t.kind==='local' && t.lazy){ mem.appendChild(el('div','note','Chat isn\'t started on this computer yet — it starts when a model loads, and stops when you close Bootleg Claude.')); return; }
  if(s.loaded===null){ mem.appendChild(el('div','note', t.kind==='ssh' ? 'Ollama unreachable — open your tunnel, then refresh.' : 'Can\'t reach the models on '+(t.label||'the host')+' — run the troubleshooter.')); return; }
  if(!s.loaded.length){ mem.appendChild(el('div','note','No models currently resident in memory.')); return; }
  let total=0;
  s.loaded.forEach(function(m){
    const name=m.name||m.model||'?'; const bytes=(m.size_vram||m.size||0); total+=bytes;
    const gb=bytes? (bytes/1e9).toFixed(1)+' GB' : '?';
    const exp=m.expires_at? '  · idle-unload '+String(m.expires_at).slice(11,16) : '';
    mem.appendChild(srow(name, gb+exp));
  });
  if(s.loaded.length>1) mem.appendChild(srow('Total resident', (total/1e9).toFixed(1)+' GB'));
}

// ------------------------------------------------------------ axioms
let revertArmed=false;
const axiomBox=hostText('axioms', 'axiomState', 'axiomWhere', 'axioms', 'get_axioms', 'set_axioms');
function loadAxioms(){ axiomBox.load(); }
function revertAxioms(){
  if(!ready()) return;
  const btn=byId('revertBtn');
  if(!revertArmed){ revertArmed=true; if(btn) btn.textContent='☢ Click again to confirm'; setTimeout(function(){ revertArmed=false; if(btn) btn.textContent='☢ Revert to original axioms'; },3000); return; }
  revertArmed=false; if(btn) btn.textContent='☢ Revert to original axioms';
  clearTimeout(axiomBox.timer); axiomBox.timer=null;
  window.pywebview.api.reset_axioms(axiomBox.ver).then(function(r){
    if(r && (r.ok!==false || r.conflict) && typeof r.axioms==='string'){ byId('axioms').value=r.axioms; axiomBox.edits++; }
    axiomBox.took(r);
    const e=byId('axiomState');
    if(e && r && r.ok===false){ e.textContent='not reverted — '+(r.error||'the host didn\'t answer'); return; }
    if(e){ e.textContent='reverted to original ✓'; setTimeout(function(){ e.textContent=''; },2000); }
  });
}

// ---- is this the original AI Suite? (official.py)
var OFFICIAL=null;
function officialAgree(){
  window.pywebview.api.official_agree().then(function(){ byId('officialModal').style.display='none'; byId('ta').focus(); });
}
function officialQuit(){ window.pywebview.api.official_quit(); }

window.addEventListener('pywebviewready', function(){
  window.pywebview.api.official().then(function(o){
    OFFICIAL=o;
    if(o && o.ask){
      byId('ofText').textContent=o.text; byId('ofUrl').textContent=o.url;
      byId('officialModal').style.display='flex';
      setTimeout(function(){ byId('ofAgree').focus(); }, 50);
    }
  });
  window.pywebview.api.list_models().then(applyState);
  loadUpdates();
  loadConversations();
  loadDogmas();
  loadAxioms();
  loadTheme();
  byId('ta').focus();
});
</script>
"""


# --------------------------------------------------------------------------- #
# Fatal-error surfacing. Under --windowed / pythonw there is NO console, so an
# unhandled exception (missing packaged dep, WebView2 init failure, a raise in
# Api.__init__) would otherwise make the app vanish silently. We log the full
# traceback to a file and pop a last-resort native message box.
# --------------------------------------------------------------------------- #
def _log_dir() -> str:
    # (Windows %LOCALAPPDATA%\BootlegClaude; macOS ~/Library/Application Support/BootlegClaude;
    # Linux ~/.local/share/BootlegClaude - osbits)
    try:
        import osbits  # noqa: PLC0415
        d = osbits.app_data_dir()
    except Exception:  # noqa: BLE001 - never let the reporter itself fail
        d = os.path.join(os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"), "BootlegClaude")
    try:
        os.makedirs(d, exist_ok=True)
    except OSError:
        d = os.path.dirname(os.path.abspath(__file__))
    return d


def _log_path() -> str:
    return os.path.join(_log_dir(), "app.log")


def _report_fatal(exc_text: str) -> None:
    path = _log_path()
    try:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(exc_text + "\n")
    except OSError:
        pass
    # A notice a person sees (Windows: a message box; macOS: a notification; Linux: notify-send
    # when there is one) - never let the reporter itself crash; the log file is the fallback.
    msg = f"Bootleg Claude failed to start.\n\n{exc_text}\n\nLog: {path}"
    try:
        import osbits  # noqa: PLC0415 - lazy; only on the fatal path
        osbits.tell("Bootleg Claude", msg)
    except Exception:
        sys.stderr.write(exc_text + "\n")


def _install_excepthooks() -> None:
    def _hook(exc_type, exc, tb):
        _report_fatal("".join(traceback.format_exception(exc_type, exc, tb)))

    sys.excepthook = _hook
    # Worker threads: _run_agent and _do_switch already catch, but this covers
    # anything else (e.g. an unexpected raise in a callback).
    if hasattr(threading, "excepthook"):
        def _thook(args):
            _report_fatal(
                "".join(
                    traceback.format_exception(
                        args.exc_type, args.exc_value, args.exc_traceback
                    )
                )
            )

        threading.excepthook = _thook


def _already_running() -> bool:
    """One Bootleg Claude at a time. Every instance opens (and on close tears
    down) the same SSH tunnel on TUNNEL_LOCAL_PORT, so a second copy fights the
    first for it and closing either one cuts the other's connection to its host.
    A named Windows mutex (a locked file on macOS / Linux: osbits) lives exactly
    as long as the process holding it."""
    try:
        import osbits  # noqa: PLC0415
        return not osbits.claim_single("Local\\BootlegClaudeSingleInstance")
    except Exception:  # noqa: BLE001 - can't tell: allow it
        return False


def main() -> None:
    if _already_running():
        import osbits  # noqa: PLC0415
        osbits.tell("Bootleg Claude", f"Bootleg Claude is already open — check {osbits.where_windows_are()}.\n\n"
                                      "Running two copies makes them fight over the connection to the host.")
        return
    default_model = None
    for i, arg in enumerate(sys.argv):
        if arg == "--model" and i + 1 < len(sys.argv):
            default_model = sys.argv[i + 1]
        elif arg.startswith("--model="):
            default_model = arg.split("=", 1)[1]

    # Running on the Mac (the "Running on" choice, shared with the AI Suite): auto-open
    # the SSH tunnel to its Ollama (before the registry reconcile inside Api()), so the
    # app connects on launch without a second terminal. Needs passwordless key auth; on
    # failure we proceed and the UI shows the tunnel-down banner. Started here (briefly
    # blocks) so reconcile sees Ollama. On This computer nothing starts at launch: its
    # chat engine starts with the first model load.
    if config.AUTO_TUNNEL and host_link.kind() == "ssh":
        try:
            ok, msg = host_link.start_tunnel(wait=8.0)
            print(f"[tunnel] {msg}")  # visible on console launch; harmless under pythonw
        except Exception as e:  # noqa: BLE001 - never let tunnel setup block the app
            print(f"[tunnel] skipped: {e}")

    api = Api(default_model=default_model)
    window = webview.create_window(
        "Bootleg Claude",
        html=HTML,
        js_api=api,
        width=1040,
        height=820,
        min_size=(720, 560),
        background_color="#1f1e1d",
        text_select=True,
    )
    api._bind_window(window)
    # start() blocks the main thread until the window closes. On Windows 11 the
    # renderer auto-selects EdgeChromium (WebView2). Set debug=True for devtools.
    webview.start(debug=False)
    # The window is gone: close the tunnel (if the close event didn't) and stop this
    # computer's chat engine if this process started it — nothing keeps running.
    try:
        host_link.shutdown()
    except Exception:  # noqa: BLE001
        pass


if __name__ == "__main__":
    _install_excepthooks()
    try:
        main()
    except Exception:
        _report_fatal(traceback.format_exc())
        sys.exit(1)
