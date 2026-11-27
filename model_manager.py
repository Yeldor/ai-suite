"""ModelManager: the single owner of conversation history + the ACTIVE brain.

Responsibilities (all provider-agnostic to the loop):
  1. Own the canonical conversation history (list[Message]). This is the SOURCE
     OF TRUTH and is NEVER mutated to fit a model — switching models must not
     lose history. Per-model context fitting is done on a COPY (`context_view`).
  2. Own the active (provider, model) pointer and hand the loop the right Brain
     each step via `active_brain()`. Brains are constructed lazily and cached.
  3. `switch_to(tag)`:
       - resolve the target in the registry;
       - if it is an Ollama model that isn't installed -> FALL BACK to the
         current/default brain and return a 'run: ollama pull <tag>' message
         (never crash);
       - if availability could not be verified (server unreachable at reconcile)
         -> stay put with a 'could not verify' message rather than flip to an
         unconfirmed pointer;
       - warm the target (pay the cold-start cost up front) with a clear
         "loading <model>…" status and a timeout;
       - flip the active pointer. History is untouched.
  4. Ollama keep_alive lifecycle: warm the models we route among, unload others
     on request. keep_alive is controlled ONLY over the native /api/* endpoints
     (it is unreliable over /v1 — see research issue #11458). A residency cap
     (MAX_LOADED_MODELS, optional MAX_RESIDENT_GB) is enforced HERE so it holds
     regardless of the server's OLLAMA_MAX_LOADED_MODELS.

  5. The EFFORT scale (low / medium / high / xhigh / max, Claude's "smartness"
     levels). Effort maps onto each model's OWN thinking values from /api/show
     (e.g. [False, True], [False, "low", "medium", "high", "max"]) via
     think_for(), and also sizes the output reserve, the step budget and a short
     effort note in the system prompt, so it means something even for models
     with no thinking knob.

Token accounting note: there is no provider-neutral tokenizer here, so context
fitting uses a coarse chars/token estimate. It is deliberately conservative
(assumes MORE tokens than a real tokenizer would) so we trim early rather than
overflow. Swap in a real tokenizer if one is available for the target model.
"""
from __future__ import annotations

import dataclasses
import json
import math
import os
from dataclasses import dataclass
from typing import Callable, Optional

import config
import host_link
import model_registry as mr
from core.brain import Brain
from core.types import Message, Role


# keep_alive values (native /api/* accept duration strings, seconds, 0, -1).
KEEP_ALIVE_WARM = os.environ.get("OLLAMA_KEEP_ALIVE_WARM", "30m")  # bounded warm window
KEEP_ALIVE_UNLOAD = 0                                              # free RAM now
WARM_TIMEOUT_S = float(os.environ.get("OLLAMA_WARM_TIMEOUT_S", "120"))

# Anti-thrash residency policy (enforced in code so it holds regardless of the
# server's OLLAMA_MAX_LOADED_MODELS). MAX_LOADED caps how many models WE keep
# warm at once; MAX_RESIDENT_GB (0 = disabled) additionally caps their summed
# approx RAM. The auto-route path also unloads the outgoing model on each switch.
MAX_LOADED_MODELS = int(os.environ.get("OLLAMA_MAX_LOADED_MODELS", "1"))
MAX_RESIDENT_GB = float(os.environ.get("OLLAMA_MAX_RESIDENT_GB", "0"))

# Coarse token estimate. ~4 chars/token is typical English; we use 3.5 to
# over-count and trim conservatively. Reserve headroom for the model's reply.
_CHARS_PER_TOKEN = 3.5
_CTX_SAFETY_FRACTION = 0.90  # never fill more than this fraction of the window

# --- Effort ("smartness") scale ------------------------------------------- #
EFFORTS = ("low", "medium", "high", "xhigh", "max")
DEFAULT_EFFORT = "medium"
_LEGACY_DEPTH = {"fast": "low", "balanced": "medium", "deep": "high"}
# Room left in the window for the reply. Higher effort = longer thinking, so the
# history trimmer must leave more space or the server truncates mid-thought.
_OUTPUT_RESERVE = {"low": 1024, "medium": 4096, "high": 8192, "xhigh": 12288, "max": 16384}
# Agent-loop step budget per run.
_STEP_BUDGET = {"low": 10, "medium": 20, "high": 30, "xhigh": 40, "max": 60}
# Appended to the system prompt (on the per-call copy, never the saved canon).
_EFFORT_NOTES = {
    "low": "EFFORT: LOW. Answer directly and briefly. Keep deliberation and tool "
           "calls to the minimum the request needs.",
    "medium": "EFFORT: MEDIUM. Balance speed and care: think as much as the task "
              "needs, verify with tools when it matters, then answer.",
    "high": "EFFORT: HIGH. Work carefully. Think the problem through, check your "
            "assumptions with tools where possible, and confirm the result before "
            "answering.",
    "xhigh": "EFFORT: EXTRA HIGH. Be thorough. Consider alternative approaches, "
             "verify each claim and change with tools, check edge cases, and "
             "re-read your answer for mistakes before sending it.",
    "max": "EFFORT: MAX. Use your full capability. Reason exhaustively, verify "
           "everything you can with tools, test your work, look for edge cases and "
           "failure modes, and only answer once you are confident it is right.",
}
PREFS_FILE = os.path.abspath(
    os.environ.get("PREFS_FILE", os.path.join(os.path.dirname(__file__), "prefs.json"))
)


def normalize_effort(e) -> str:
    e = e.lower() if isinstance(e, str) else ""
    e = _LEGACY_DEPTH.get(e, e)
    return e if e in EFFORTS else DEFAULT_EFFORT


def think_ladder(values) -> list:
    """Order a model's /api/show thinking.values from least to most thinking:
    False (off) first, then named levels as listed, then True (full) unless a
    named top level already covers it."""
    if not values:
        return []
    named = [v for v in values if isinstance(v, str)]
    ladder = [False] if False in values else []
    ladder += named
    if True in values and not (set(named) & {"high", "xhigh", "max"}):
        ladder.append(True)
    return ladder


def think_for(values, effort: str):
    """The `think` value to send for this effort on a model with these
    thinking.values, or None to send nothing (no thinking knob / unknown).
    Low turns thinking off where the model allows it; medium..max spread over
    the model's remaining levels."""
    ladder = think_ladder(values)
    if not ladder or ladder == [False]:
        return None
    e = EFFORTS.index(normalize_effort(effort))
    if ladder[0] is False:
        if e == 0:
            return False
        rest = ladder[1:]
        n = len(rest)
        return rest[0] if n == 1 else rest[math.floor((e - 1) * (n - 1) / 3 + 0.5)]
    n = len(ladder)
    return ladder[math.floor(e * (n - 1) / 4 + 0.5)]


def load_prefs() -> dict:
    try:
        with open(PREFS_FILE, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def save_prefs(**updates) -> None:
    d = load_prefs()
    d.update(updates)
    tmp = PREFS_FILE + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(d, f, indent=2)
        os.replace(tmp, PREFS_FILE)
    except OSError:
        pass


def remembered_model(node_id: Optional[str]) -> Optional[str]:
    """The model last picked on a host (prefs.json "model_by_host")."""
    by = load_prefs().get("model_by_host")
    return by.get(node_id) if isinstance(by, dict) and node_id else None


def remember_model(node_id: Optional[str], tag: Optional[str]) -> None:
    if not node_id or not tag:
        return
    by = load_prefs().get("model_by_host")
    by = dict(by) if isinstance(by, dict) else {}
    if by.get(node_id) != tag:
        by[node_id] = tag
        save_prefs(model_by_host=by)


IMAGE_TOKENS = 1000   # rough cost of one attached picture (models use ~250-1600)


def estimate_tokens(messages: list[Message]) -> int:
    chars = 0
    pics = 0
    for m in messages:
        chars += len(str(m.content or ""))
        for tc in m.tool_calls:
            chars += len(tc.name) + len(str(tc.args))
        pics += len(getattr(m, "images", None) or [])
    return int(chars / _CHARS_PER_TOKEN) + 4 * len(messages) + IMAGE_TOKENS * pics


def without_images(messages: list[Message]) -> list[Message]:
    """For a model that can't see: each attached picture becomes a short note, so the
    model knows a picture was there (and Ollama isn't sent images it would refuse)."""
    out = []
    for m in messages:
        imgs = getattr(m, "images", None)
        if not imgs:
            out.append(m)
            continue
        names = [a.get("name") for a in (getattr(m, "attachments", None) or [])
                 if isinstance(a, dict) and a.get("kind") in ("image", "pdf-scan")]
        what = ", ".join(n for n in names if n) or f"{len(imgs)} picture(s)"
        note = (f"[The user attached {what}, but this model can't see pictures. "
                f"Say so if the message needs them; a vision model can read them.]")
        out.append(dataclasses.replace(m, images=[], content=f"{note}\n\n{m.content or ''}"))
    return out


@dataclass
class SwitchResult:
    ok: bool                       # did the active pointer actually move to `model`?
    provider: str
    model: str                     # the tag now active (may be the fallback)
    previous: Optional[str]        # tag that was active before
    message: str                   # human-readable status / reason
    loaded: bool = False           # did we (attempt to) warm it?
    trimmed: bool = False          # will the next call send a trimmed history view?
    fell_back: bool = False        # target unavailable -> stayed on current/default


class ModelManager:
    def __init__(
        self,
        registry: Optional[mr.ModelRegistry] = None,
        status_cb: Optional[Callable[[str], None]] = None,
        target_num_ctx: Optional[int] = None,
    ):
        self.registry = registry or mr.build_model_registry(reconcile=True)
        self.status = status_cb or (lambda s: print(f"[model] {s}"))
        # Requested num_ctx for Ollama calls (OLLAMA_NUM_CTX); smaller on a small chat card
        # (host_link.chat_ctx) and capped per model by its max ctx (_num_ctx_for).
        self.target_num_ctx = target_num_ctx or int(os.environ.get("OLLAMA_NUM_CTX", "32768"))
        # Effort level (see EFFORTS). Remembered across launches in prefs.json.
        self.effort = normalize_effort(load_prefs().get("effort"))
        self.last_usage: Optional[dict] = None

        self.max_loaded = MAX_LOADED_MODELS
        self.max_resident_gb = MAX_RESIDENT_GB

        self.history: list[Message] = []          # CANON — never trimmed in place
        self._brains: dict[tuple[str, str], Brain] = {}
        # Ordered LRU of ollama tags we've warmed (oldest first, newest last).
        self._warmed: list[str] = []

        # Seed the active pointer with the configured default, if available.
        self.active_provider: Optional[str] = None
        self.active_model: Optional[str] = None
        self._seed_default()

    # --- default selection ------------------------------------------------- #
    def _seed_default(self) -> None:
        # Prefer the user's configured OLLAMA_MODEL (what they actually pulled),
        # then the registry default, then any available model. This way a slow
        # startup reconcile can't strand us on an UNINSTALLED default: we fall
        # through to `want` (their configured, installed model) at the bottom.
        want = (self.registry.get(config.OLLAMA_MODEL)
                or self.registry.get(mr.DEFAULT_OLLAMA_TAG)
                or self.registry.default())
        if want and want.is_available:
            self.active_provider, self.active_model = want.provider, want.tag
            return
        # Prefer an AVAILABLE LOCAL (Ollama) model. Don't silently fall back to a
        # cloud model (Gemini is "available" whenever an API key is set, even if
        # billing-dead) when the user is clearly running locally.
        for r in self.registry.all():
            if r.is_available and r.provider == "ollama":
                self.active_provider, self.active_model = r.provider, r.tag
                self.status(f"default {want.tag if want else '?'} unavailable; using {r.tag}")
                return
        # The configured default exists but its availability wasn't confirmed
        # (e.g. the SSH tunnel is still coming up): use it anyway — it is the
        # user's explicit choice and works once Ollama is reachable.
        if want:
            self.active_provider, self.active_model = want.provider, want.tag
            return
        # Last resort: any available model at all (including cloud).
        for r in self.registry.all():
            if r.is_available:
                self.active_provider, self.active_model = r.provider, r.tag

    # --- the host (target) ------------------------------------------------- #
    def retarget(self, registry: mr.ModelRegistry) -> Optional[str]:
        """Bootleg Claude moved to another host: use that host's catalog. History
        (the open conversation) is untouched. The active model becomes the one last
        used on that host, else the current one if that host has it, else the usual
        default. Brains are rebuilt (each host reports its own context windows and
        thinking levels). Returns the active tag."""
        self.registry = registry
        self._brains.clear()
        self._warmed.clear()
        self.last_usage = None
        prefer = [remembered_model(registry.node_id), self.active_model]
        for tag in prefer:
            rec = registry.get(tag) if tag else None
            if rec is not None and rec.is_available:
                self.active_provider, self.active_model = rec.provider, rec.tag
                return self.active_model
        self.active_provider = self.active_model = None
        self._seed_default()
        return self.active_model

    def ensure_engine(self) -> tuple:
        """The first model load on this computer: start its private Ollama (on the
        host's chat card), then re-read the real model details — until now the list
        came from disk. No-op on the Mac and LAN hosts. (ok, message)."""
        started = False
        if host_link.lazy_pending():
            ok, msg = host_link.ensure_llm()
            if not ok:
                return False, msg
            started = True
        if getattr(self.registry, "listed_from_disk", False) and not host_link.lazy_pending():
            try:
                self.registry.reconcile()
            except Exception:  # noqa: BLE001 - the guessed details still work
                pass
            self._brains.clear()     # rebuilt with the real context window / thinking levels
        return True, "started" if started else "ready"

    # --- history ownership ------------------------------------------------- #
    def reset_history(self, messages: list[Message]) -> None:
        self.history = list(messages)

    def append(self, message: Message) -> None:
        self.history.append(message)

    def extend(self, messages: list[Message]) -> None:
        self.history.extend(messages)

    def active_record(self) -> Optional[mr.ModelRecord]:
        if not self.active_model:
            return None
        return self.registry.get(self.active_model)

    # --- brain construction ------------------------------------------------ #
    def active_brain(self) -> Brain:
        """Return the Brain for the current (provider, model), building+caching
        it lazily. The loop calls this EACH STEP so a mid-run switch is picked up."""
        if not self.active_provider or not self.active_model:
            raise RuntimeError("no active model set")
        return self._get_brain(self.active_provider, self.active_model)

    def _get_brain(self, provider: str, model: str) -> Brain:
        key = (provider, model)
        brain = self._brains.get(key)
        if brain is not None:
            if provider == "ollama":
                # Keep the window in step with the trim budget (the chat card may have
                # become known since the brain was built).
                rec = self.registry.get(model)
                if rec is not None:
                    brain.num_ctx = self._num_ctx_for(rec, ask=True)
            return brain
        if provider == "ollama":
            from brains.ollama_brain import OllamaBrain
            rec = self.registry.get(model)
            num_ctx = self._num_ctx_for(rec, ask=True) if rec else self.ctx_ceiling(ask=True)
            # num_ctx MUST equal the value context_budget_tokens() derives its trim
            # budget from, so the runtime window and the trim agree — otherwise the
            # server silently front-truncates a history the trimmer thought fit.
            # No base_url: the brain follows the current host (host_link) per request.
            brain = OllamaBrain(model=(rec.installed_name if rec else None) or model,
                                num_ctx=num_ctx, think=self.think_value(rec))
        elif provider == "gemini":
            from brains.gemini_brain import GeminiBrain
            brain = GeminiBrain(model=model)  # raises if no API key
        else:
            raise RuntimeError(f"unknown provider {provider!r}")
        self._brains[key] = brain
        return brain

    # --- effort ------------------------------------------------------------ #
    @property
    def reasoning_depth(self) -> str:
        """Back-compat alias: the old Fast/Bal/Deep knob is now the effort scale."""
        return self.effort

    def think_value(self, rec: Optional[mr.ModelRecord], effort: Optional[str] = None):
        v = think_for(rec.thinking_values, effort or self.effort) if rec else None
        if v is False and getattr(rec, "think_forced", False):
            # Its template always opens a thinking block, so "off" can't happen; asking
            # for it only stops Ollama from filing the reasoning as thinking (it then
            # leaks into the answer). Let it think and keep the answer clean.
            return True
        return v

    def set_effort(self, effort, persist: bool = True) -> str:
        """Set the effort level and push the matching `think` value onto every
        already-built Ollama brain, so it applies on the very next call."""
        self.effort = normalize_effort(effort)
        for (prov, model), brain in self._brains.items():
            if prov == "ollama":
                brain.think = self.think_value(self.registry.get(model))
        if persist:
            save_prefs(effort=self.effort)
        return self.effort

    set_reasoning_depth = set_effort   # legacy name

    def max_steps(self) -> int:
        return _STEP_BUDGET[self.effort]

    def effort_note(self) -> str:
        return _EFFORT_NOTES[self.effort]

    def effort_preview(self, rec: Optional[mr.ModelRecord]) -> dict:
        """effort -> what it does on this model, for the GUI tooltip."""
        out = {}
        forced = bool(getattr(rec, "think_forced", False))
        for e in EFFORTS:
            t = self.think_value(rec, e) if rec else None
            if t is None:
                out[e] = "prompt guidance only (no thinking knob)"
            elif t is False:
                out[e] = "thinking off"
            elif t is True:
                out[e] = "thinking on" + (" (this model always thinks)" if forced else "")
            else:
                out[e] = f"thinking: {t}"
        return out

    def record_usage(self, usage: Optional[dict]) -> None:
        """Remember the last call's stats and learn the model's real speed."""
        if not usage:
            return
        self.last_usage = usage
        if (usage.get("output_tokens") or 0) >= 24 and usage.get("tok_per_s"):
            self.registry.record_speed(self.active_model or usage.get("model", ""),
                                       usage["tok_per_s"])

    # --- context fitting (non-destructive) --------------------------------- #
    def ctx_ceiling(self, ask: bool = False) -> int:
        """The window the target's chat card can hold: OLLAMA_NUM_CTX on the Mac and big
        cards, 8192 / 16384 on small ones (host_link.chat_ctx). ask=True may ask the host
        which card does chat (off the UI thread only)."""
        return int(host_link.chat_ctx(self.target_num_ctx, ask=ask)["num_ctx"])

    def _num_ctx_for(self, rec: mr.ModelRecord, ask: bool = False) -> int:
        """The num_ctx sent for `rec` (and the trim budget's base): the card's ceiling,
        never more than the model's own context length."""
        ceiling = max(2048, self.ctx_ceiling(ask))
        own = int(rec.context_length or ceiling)
        return max(1, min(own, ceiling))

    def ctx_info(self, rec: Optional[mr.ModelRecord], ask: bool = False) -> dict:
        """The effective window for the System tab: {"num_ctx", "why", "configured",
        "card", "card_gb"}."""
        c = host_link.chat_ctx(self.target_num_ctx, ask=ask)
        out = dict(c)
        if rec is None:
            out["num_ctx"] = None
            return out
        out["num_ctx"] = self._num_ctx_for(rec)
        if rec.context_length and int(rec.context_length) < max(2048, int(c["num_ctx"])):
            out["why"] = "the model's own limit"
        return out

    def context_budget_tokens(self, rec: mr.ModelRecord, ask: bool = False) -> int:
        num_ctx = self._num_ctx_for(rec, ask=ask)
        usable = int(num_ctx * _CTX_SAFETY_FRACTION) - _OUTPUT_RESERVE[self.effort]
        return max(512, usable)

    def context_view(self, rec: Optional[mr.ModelRecord] = None) -> list[Message]:
        """A trimmed COPY of the canon sized to the given (default: active) model.
        CANON is never mutated. Oldest turns are evicted first; SYSTEM messages
        are always kept; a synthetic system note marks where trimming happened so
        the model knows history was elided (and it is reversible — switch back to
        a big-context model and the full canon is sent again)."""
        rec = rec or self.active_record()
        if rec is None:
            return list(self.history)
        # A model that can't see gets a note in place of each attached picture.
        hist = list(self.history) if getattr(rec, "vision", False) else without_images(self.history)
        # The run's thread: may ask which card does chat, so the trim matches the brain's window.
        budget = self.context_budget_tokens(rec, ask=True)
        if estimate_tokens(hist) <= budget:
            return hist
        return self._trim_to_budget(hist, budget)

    def would_trim(self, rec: mr.ModelRecord) -> bool:
        return estimate_tokens(self.history) > self.context_budget_tokens(rec)

    @staticmethod
    def _trim_to_budget(history: list[Message], budget: int) -> list[Message]:
        systems = [m for m in history if m.role == Role.SYSTEM]
        body = [m for m in history if m.role != Role.SYSTEM]

        sys_tokens = estimate_tokens(systems)
        remaining = max(256, budget - sys_tokens)

        # Walk from the newest backwards, keeping messages until the budget runs
        # out, then repair tool-call/tool-result boundaries.
        kept: list[Message] = []
        used = 0
        for m in reversed(body):
            t = estimate_tokens([m])
            if used + t > remaining and kept:
                break
            kept.append(m)
            used += t
        kept.reverse()
        kept = ModelManager._repair_boundaries(kept)

        note = Message(
            role=Role.SYSTEM,
            content=(f"[history trimmed to fit the active model's context: "
                     f"{len(body) - len(kept)} older message(s) elided. Full "
                     f"history is preserved and restored on switching to a "
                     f"larger-context model.]"),
        )
        return systems + [note] + kept

    @staticmethod
    def _repair_boundaries(msgs: list[Message]) -> list[Message]:
        """Ensure the window doesn't start with orphaned TOOL results (whose
        assistant tool_calls got trimmed) and doesn't end with an assistant turn
        whose tool_calls have no following results. Both shapes make OpenAI-style
        endpoints error."""
        # Drop leading tool results with no preceding assistant tool_calls.
        while msgs and msgs[0].role == Role.TOOL:
            msgs = msgs[1:]
        # Drop a trailing assistant turn that requested tools but whose results
        # were cut off the tail.
        while msgs and msgs[-1].role == Role.ASSISTANT and msgs[-1].tool_calls:
            # Are all its call ids answered later? If this is the last message,
            # they can't be — drop it.
            msgs = msgs[:-1]
        return msgs

    # --- keep_alive lifecycle (native /api/*) ------------------------------ #
    def _resident_gb(self, extra_tag: Optional[str] = None) -> float:
        tags = set(self._warmed)
        if extra_tag:
            tags.add(extra_tag)
        total = 0.0
        for t in tags:
            r = self.registry.get(t)
            if r:
                total += float(r.approx_ram_gb or 0.0)
        return total

    def _evict_for(self, incoming_tag: str) -> None:
        """Unload the oldest warmed models until warming `incoming_tag` respects
        both the count cap (max_loaded) and, if configured, the RAM cap
        (max_resident_gb). Never evicts the incoming or the active model."""
        protected = {incoming_tag}
        if self.active_model:
            protected.add(self.active_model)

        def _evictable() -> list[str]:
            return [t for t in self._warmed if t not in protected]

        # Count cap: keep at most max_loaded models resident INCLUDING the incoming.
        while self.max_loaded > 0 and (len(set(self._warmed) | {incoming_tag}) > self.max_loaded):
            victims = _evictable()
            if not victims:
                break
            self.unload(victims[0])  # oldest
        # RAM cap (optional).
        while self.max_resident_gb > 0 and self._resident_gb(incoming_tag) > self.max_resident_gb:
            victims = _evictable()
            if not victims:
                break
            self.unload(victims[0])

    def warm(self, tag: str, keep_alive=KEEP_ALIVE_WARM,
             timeout: float = WARM_TIMEOUT_S) -> bool:
        """Preload an Ollama model into memory (empty prompt = load, no
        generation) so the first real call is fast. Returns True on a confirmed
        load, False otherwise (never raises). No-op for non-ollama models.

        Before loading, evicts the oldest warmed models to respect the residency
        caps so warming among big models can't pile up RAM."""
        rec = self.registry.get(tag)
        if rec is None or rec.provider != "ollama":
            return False
        ok, msg = self.ensure_engine()       # this computer: its Ollama starts on the first load
        if not ok:
            self.status(msg)
            return False
        rec = self.registry.get(tag) or rec  # a fresh reconcile may have replaced the record
        self._evict_for(rec.tag)
        name = rec.installed_name or rec.tag
        self.status(f"loading {name}… (warming into memory)")
        # Warm with the SAME num_ctx the brain will send, or the first real
        # call reloads the model at the new window size and pays the load twice.
        resp = mr._http_json(
            "/api/generate",
            {"model": name, "keep_alive": keep_alive,
             "options": {"num_ctx": self._num_ctx_for(rec, ask=True)}},
            timeout=timeout,
        )
        if resp is None:
            self.status(f"warm request for {name} failed or timed out; the first "
                        f"real call will pay the cold-start cost instead")
            return False
        # Record as most-recently-warmed (move to the tail).
        if rec.tag in self._warmed:
            self._warmed.remove(rec.tag)
        self._warmed.append(rec.tag)
        done = resp.get("done_reason")
        self.status(f"{name} ready" + (f" (done_reason={done})" if done else ""))
        return True

    def unload(self, tag: str) -> bool:
        """Explicitly unload an Ollama model (keep_alive:0, empty prompt) to free
        RAM immediately. No-op for non-ollama models. Never raises."""
        rec = self.registry.get(tag)
        if rec is None or rec.provider != "ollama":
            return False
        if host_link.lazy_pending():         # this computer's Ollama isn't running: nothing loaded
            if rec.tag in self._warmed:
                self._warmed.remove(rec.tag)
            return False
        name = rec.installed_name or rec.tag
        resp = mr._http_json(
            "/api/generate",
            {"model": name, "keep_alive": KEEP_ALIVE_UNLOAD},
            timeout=10.0,
        )
        if rec.tag in self._warmed:
            self._warmed.remove(rec.tag)
        if resp is None:
            self.status(f"unload request for {name} failed (it may already be idle)")
            return False
        self.status(f"unloaded {name}")
        return True

    def is_resident(self, tag: str) -> bool:
        """Is this model already loaded on the server (so a switch is instant)?"""
        rec = self.registry.get(tag)
        loaded = self.loaded_models() if rec and rec.provider == "ollama" else None
        if not loaded:
            return False
        names = {rec.tag, rec.installed_name, f"{rec.tag}:latest"}
        return any((m.get("name") or m.get("model")) in names for m in loaded)

    def loaded_models(self) -> Optional[list[dict]]:
        """What Ollama currently has resident (GET /api/ps). None if unreachable;
        [] when this computer's Ollama isn't started (nothing can be loaded)."""
        if host_link.lazy_pending():
            return []
        data = mr._http_json("/api/ps", None, timeout=3.0)
        if data is None:
            return None
        return data.get("models") or []

    # --- the switch -------------------------------------------------------- #
    def switch_to(self, tag: str, *, warm: bool = True,
                  unload_previous: bool = False) -> SwitchResult:
        """Change the active brain to `tag` without losing history.

        Safe by construction:
          - unknown tag         -> no change, ok=False, guidance message.
          - ollama not installed-> FALL BACK to current/default, ok=False,
                                    'run: ollama pull <tag>' message.
          - ollama unverifiable  -> if the server was unreachable at reconcile,
                                    stay put with a 'could not verify' message
                                    rather than flip to an unconfirmed pointer.
          - gemini w/o API key  -> caught, fall back, ok=False.
        On success the active pointer moves; history (canon) is untouched; the
        next call will send a context_view trimmed to the new model if needed.
        The auto-route path passes warm=False (cold-start on first /v1 call, no
        blocking preload) and unload_previous=True (bounded residency).
        """
        previous = self.active_model
        rec = self.registry.get(tag)

        if rec is None:
            return SwitchResult(
                ok=False, provider=self.active_provider or "", model=previous or "",
                previous=previous,
                message=f"unknown model {tag!r}; see /models for the catalog",
            )

        if rec.tag == self.active_model:
            trimmed = self.would_trim(rec)
            return SwitchResult(
                ok=True, provider=rec.provider, model=rec.tag, previous=previous,
                message=f"already on {rec.tag}", trimmed=trimmed,
            )

        # Availability guard.
        if rec.provider == "ollama" and rec.available is False:
            return SwitchResult(
                ok=False, provider=self.active_provider or "", model=previous or "",
                previous=previous, fell_back=True,
                message=(f"model '{rec.tag}' is not installed. "
                         f"run: ollama pull {rec.tag}  — staying on "
                         f"{previous or 'current model'}"),
            )
        # Unverified availability. Distinguish "server was unreachable at reconcile"
        # (actionable: check the server) from "never reconciled" (proceed
        # optimistically — the brain call errors cleanly if the model is absent).
        if rec.provider == "ollama" and rec.available is None:
            if getattr(self.registry, "ollama_reachable", None) is False:
                return SwitchResult(
                    ok=False, provider=self.active_provider or "", model=previous or "",
                    previous=previous, fell_back=True,
                    message=(f"couldn't check '{rec.tag}': the models on "
                             f"{host_link.label()} can't be reached right now. Staying on "
                             f"{previous or 'the current model'}; use the troubleshooter "
                             f"(the status dot) or refresh the model list."),
                )
        if rec.provider == "gemini" and rec.available is False:
            return SwitchResult(
                ok=False, provider=self.active_provider or "", model=previous or "",
                previous=previous, fell_back=True,
                message=(f"Gemini model '{rec.tag}' unavailable: set GOOGLE_API_KEY "
                         f"or GEMINI_API_KEY. staying on {previous or 'current model'}"),
            )

        # Try to construct the brain now so a failure falls back cleanly rather
        # than surfacing mid-loop.
        try:
            self._get_brain(rec.provider, rec.tag)
        except Exception as e:  # noqa: BLE001 - never crash on a switch
            return SwitchResult(
                ok=False, provider=self.active_provider or "", model=previous or "",
                previous=previous, fell_back=True,
                message=(f"could not initialise {rec.tag}: {type(e).__name__}: {e}; "
                         f"staying on {previous or 'current model'}"),
            )

        loaded = False
        if warm and rec.provider == "ollama":
            loaded = self.warm(rec.tag)

        if unload_previous and previous:
            prev_rec = self.registry.get(previous)
            if prev_rec and prev_rec.provider == "ollama" and prev_rec.tag != rec.tag:
                self.unload(prev_rec.tag)

        # Flip the pointer. CANON history stays intact.
        self.active_provider, self.active_model = rec.provider, rec.tag
        trimmed = self.would_trim(rec)
        msg = f"switched to {rec.tag} ({rec.human_name})"
        if trimmed:
            msg += " — history will be trimmed to fit its context for the next call"
        return SwitchResult(
            ok=True, provider=rec.provider, model=rec.tag, previous=previous,
            message=msg, loaded=loaded, trimmed=trimmed,
        )
