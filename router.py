"""Router: decide WHICH model should handle the current step, safely.

Modes:
  manual         - never auto-switches; the human owns the active model
                   (via /model). decide() just re-affirms the current model.
  auto_heuristic - classify the current goal/step into a ROLE, then pick the
                   fastest AVAILABLE model that fills that role.
  auto_llm       - ask a small, hot model (default qwen3:8b) to pick from the
                   available candidates by their role tags, returning strict
                   JSON. Falls back to the heuristic on any error.

Two guards make auto-routing safe and non-thrashing:
  CAPABILITY GUARD (hard, overrides everything): whenever the RUN has tools
    available (not merely once a tool loop already exists), only tool_capable
    models are eligible — this catches loop INITIATION, so step 1 of a
    tool-dependent goal can't be routed to a non-tool model that answers in prose
    and ends the run undone. A model too small to hold the current history is also
    dropped. If the CURRENT model fails the guard, we switch immediately
    regardless of hysteresis.
  HYSTERESIS (soft): outside a hard gate, don't switch unless the recommendation
    differs from the current model AND at least `min_steps_between_switches`
    steps have elapsed since the last switch. This prevents per-step oscillation.
    Dwell is per-run and reset() must be called at the start of each goal.

The router never performs the switch itself beyond asking the ModelManager; it
returns a RouteDecision and (optionally) drives manager.switch_to().
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from enum import Enum
from typing import Optional

import model_registry as mr
from core.types import Message, Role
from model_manager import ModelManager, SwitchResult, estimate_tokens


class RouterMode(str, Enum):
    MANUAL = "manual"
    AUTO_HEURISTIC = "auto_heuristic"
    AUTO_LLM = "auto_llm"


def parse_router_mode(value: str) -> RouterMode:
    v = (value or "").strip().lower()
    aliases = {
        "manual": RouterMode.MANUAL,
        "auto": RouterMode.AUTO_HEURISTIC,
        "auto_heuristic": RouterMode.AUTO_HEURISTIC,
        "heuristic": RouterMode.AUTO_HEURISTIC,
        "auto_llm": RouterMode.AUTO_LLM,
        "llm": RouterMode.AUTO_LLM,
    }
    if v not in aliases:
        raise ValueError(f"unknown route mode {value!r}; choose manual|auto|auto_llm")
    return aliases[v]


# --------------------------------------------------------------------------- #
# Per-turn context the policy reasons over.
# --------------------------------------------------------------------------- #
@dataclass
class RouteContext:
    goal: str
    step_index: int
    in_tool_loop: bool                 # are we mid tool-call/result sequence?
    history_tokens: int                # estimate over the CANON
    last_text: str = ""                # most recent user/goal text to classify
    tools_available: bool = False      # does the RUN have tools at all?
    needs_vision: bool = False         # the latest user message carries pictures

    @classmethod
    def from_history(cls, goal: str, step_index: int, history: list[Message],
                     tools_available: bool) -> "RouteContext":
        in_loop = False
        if tools_available and history:
            last = history[-1]
            prev_assistant_tools = any(
                m.role == Role.ASSISTANT and m.tool_calls for m in history[-2:]
            )
            in_loop = last.role == Role.TOOL or prev_assistant_tools
        # classify against the goal + the latest user turn
        texts = [goal]
        needs_vision = False
        for m in reversed(history):
            if m.role == Role.USER:
                needs_vision = bool(getattr(m, "images", None))
                if m.content:
                    texts.append(str(m.content))
                break
        return cls(
            goal=goal, step_index=step_index, in_tool_loop=in_loop,
            history_tokens=estimate_tokens(history), last_text=" ".join(texts),
            tools_available=tools_available, needs_vision=needs_vision,
        )

    @property
    def require_tools(self) -> bool:
        """Tool-capability is a HARD requirement whenever the run has tools —
        not only once a tool loop already exists. A tool-dependent goal routed to
        a non-tool model on step 1 would answer in prose, the loop would see no
        tool_calls and terminate with that prose as the 'answer' — a silent
        capability failure. So we gate on tools_available, catching loop
        INITIATION, not just continuation."""
        return self.tools_available or self.in_tool_loop


@dataclass
class RouteDecision:
    target: str                        # tag the router recommends / enforces
    role: str                          # role it classified the turn as
    reason: str                        # short 'why', for the step log
    switch: bool                       # should the caller move to `target`?
    hard_gate: bool = False            # capability/context forced this


# --------------------------------------------------------------------------- #
# Heuristic classification
# --------------------------------------------------------------------------- #
_CODE_RE = re.compile(
    r"\b(refactor|implement|code|function|class|module|bug|debug|patch|"
    r"compile|unit test|write (a|the) (script|program|function)|stack ?trace)\b",
    re.I,
)
_REASON_RE = re.compile(
    r"\b(why|analyz|reason|prove|derive|design|architect|plan out|"
    r"trade-?off|step by step|think (hard|deep)|complex|strategy)\b",
    re.I,
)
_LONGCTX_RE = re.compile(
    r"\b(whole (repo|file|codebase)|entire|summari[sz]e (the )?(document|log|"
    r"transcript)|long (document|context)|across (all|many) files)\b",
    re.I,
)


class Router:
    def __init__(
        self,
        manager: ModelManager,
        mode: RouterMode = RouterMode.AUTO_HEURISTIC,
        min_steps_between_switches: int = 2,
        llm_router_tag: str = mr.DEFAULT_ROUTER_TAG,
        long_context_token_threshold: int = 8000,
    ):
        self.manager = manager
        self.mode = mode
        self.min_steps_between_switches = min_steps_between_switches
        self.llm_router_tag = llm_router_tag
        self.long_context_token_threshold = long_context_token_threshold
        self.autoswitch = True   # /autoswitch off freezes the active model
        # Dwell tracking for hysteresis. Measured against the per-run step index,
        # so it MUST be reset between goals (see reset()) or a switch late in one
        # goal would suppress all switches early in the next.
        self._last_switch_step = -(10 ** 9)
        self._warned_router_missing = False

    def reset(self) -> None:
        """Clear per-run dwell state. Called at the start of each goal so the
        hysteresis counter, which is measured against a per-run step index that
        restarts at 1, doesn't leak across goals in the REPL (a switch at step 18
        of goal A would otherwise freeze auto-routing for steps 1..19 of goal B)."""
        self._last_switch_step = -(10 ** 9)

    # --- eligibility ------------------------------------------------------- #
    def _eligible(self, ctx: RouteContext) -> list[mr.ModelRecord]:
        """Hard capability + context filter applied BEFORE any scoring.

        The tool-capability filter fires whenever the run has tools available
        (ctx.require_tools), not only once a tool loop already exists — otherwise
        step 1 of a tool-dependent goal could be routed to a non-tool model that
        silently answers in prose and ends the run with the work undone."""
        budget = ctx.history_tokens + 512
        pool = []
        for r in self.manager.registry.available():
            if ctx.require_tools and not r.is_tool_capable:
                continue
            # Context guard: the model must be able to hold the history we intend
            # to send. (context_view will still trim, but we prefer a model that
            # doesn't force lossy trimming when one exists.)
            if r.context_length < budget:
                continue
            pool.append(r)
        # Pictures in this message: keep to models that can see, when there are any.
        if ctx.needs_vision:
            seeing = [r for r in pool if r.vision]
            if seeing:
                return seeing
        if pool:
            return pool
        # Nothing passes the context guard — relax it (context_view will trim),
        # but KEEP the tool-capability guard; that one is never relaxed.
        relaxed = [
            r for r in self.manager.registry.available()
            if not (ctx.require_tools and not r.is_tool_capable)
        ]
        return relaxed

    # --- role classification ---------------------------------------------- #
    def classify_role(self, ctx: RouteContext) -> str:
        if ctx.in_tool_loop:
            # Prefer the tool specialist, but only if it can hold the history;
            # otherwise a big-context tool-capable model.
            return "tool-specialist"
        text = ctx.last_text or ""
        if ctx.history_tokens > self.long_context_token_threshold or _LONGCTX_RE.search(text):
            return "big-context"
        if _CODE_RE.search(text):
            return "coding"
        if _REASON_RE.search(text):
            return "reasoning"
        return "light"

    # --- role -> model ----------------------------------------------------- #
    _ROLE_FALLBACK = {
        "tool-specialist": ["tool-specialist", "big-context", "general", "coding"],
        "big-context": ["big-context", "general", "reasoning"],
        "coding": ["coding", "general", "reasoning"],
        "reasoning": ["reasoning", "big", "general"],
        "light": ["light", "fast", "general", "router"],
        "general": ["general", "fast", "light"],
    }

    def _pick_for_role(self, role: str, pool: list[mr.ModelRecord],
                       ctx: RouteContext) -> Optional[mr.ModelRecord]:
        pool_tags = {r.tag for r in pool}

        # Tool-specialist special case: if the specialist can't hold the history,
        # jump straight to a big-context tool-capable model.
        if role == "tool-specialist":
            budget = ctx.history_tokens + 512
            specialists = [r for r in pool if "tool-specialist" in r.roles]
            fitting = [r for r in specialists if r.context_length >= budget]
            if fitting:
                fitting.sort(key=lambda r: r.speed_tier, reverse=True)
                return fitting[0]
            # else fall through to the fallback chain (big-context etc.)

        for candidate_role in self._ROLE_FALLBACK.get(role, [role, "general"]):
            matches = [r for r in pool if candidate_role in r.roles]
            if matches:
                matches.sort(key=lambda r: r.speed_tier, reverse=True)
                return matches[0]
        # Nothing matched a role — return the fastest eligible model at all.
        if pool:
            return sorted(pool, key=lambda r: r.speed_tier, reverse=True)[0]
        _ = pool_tags
        return None

    # --- LLM router -------------------------------------------------------- #
    def _pick_via_llm(self, ctx: RouteContext,
                      pool: list[mr.ModelRecord]) -> Optional[mr.ModelRecord]:
        router_rec = self.manager.registry.get(self.llm_router_tag)
        # Require the router tag to resolve to ITS OWN record and be available.
        # Family aliasing (e.g. "qwen3:8b" -> "qwen3") would silently route via the
        # heavy all-rounder and lose the small-hot-model latency benefit, so reject
        # a tag that doesn't match exactly.
        if (router_rec is None or router_rec.tag != self.llm_router_tag
                or not router_rec.is_available):
            if not self._warned_router_missing:
                self.manager.status(
                    f"auto_llm router '{self.llm_router_tag}' not available as its own "
                    f"model (pull it: ollama pull {self.llm_router_tag}); falling back "
                    f"to the heuristic router")
                self._warned_router_missing = True
            return None  # caller falls back to heuristic
        try:
            brain = self.manager._get_brain(router_rec.provider, router_rec.tag)
        except Exception:  # noqa: BLE001
            return None

        catalog = [
            {"model": r.tag, "roles": r.roles, "tools": r.is_tool_capable,
             "context": r.context_length, "speed_tier": r.speed_tier}
            for r in pool
        ]
        allowed = {r.tag for r in pool}
        sys = (
            "You are a model router. Choose exactly ONE model from CANDIDATES to "
            "handle the CURRENT TASK. Prefer the smallest/fastest model that can "
            "do the job; escalate to heavy/big models only for hard reasoning or "
            "long context. If a tool call is imminent, choose a model with "
            "\"tools\": true. Respond with STRICT JSON only: "
            '{"model": "<one of the candidate model ids>", "reason": "<short>"}'
        )
        user = (
            f"CURRENT TASK: {ctx.last_text[:800]}\n"
            f"in_tool_loop: {ctx.in_tool_loop}\n"
            f"history_tokens (approx): {ctx.history_tokens}\n"
            f"CANDIDATES: {json.dumps(catalog)}"
        )
        try:
            turn = brain.step(
                [Message(role=Role.SYSTEM, content=sys),
                 Message(role=Role.USER, content=user)],
                tools=[],
            )
        except Exception:  # noqa: BLE001 - router must never crash the loop
            return None
        pick = self._extract_model(turn.text or "", allowed)
        if pick is None:
            return None
        return self.manager.registry.get(pick)

    @staticmethod
    def _extract_model(text: str, allowed: set[str]) -> Optional[str]:
        # Try strict JSON first, then a loose regex, then any allowed tag mention.
        try:
            obj = json.loads(text)
            m = obj.get("model")
            if m in allowed:
                return m
        except (ValueError, TypeError, AttributeError):
            pass
        match = re.search(r'"model"\s*:\s*"([^"]+)"', text)
        if match and match.group(1) in allowed:
            return match.group(1)
        for tag in allowed:
            if re.search(rf"\b{re.escape(tag)}\b", text):
                return tag
        return None

    # --- the decision ------------------------------------------------------ #
    def decide(self, ctx: RouteContext) -> RouteDecision:
        current = self.manager.active_model
        pool = self._eligible(ctx)
        pool_tags = {r.tag for r in pool}

        # HARD GATE: is the CURRENT model ineligible (e.g. non-tool model while a
        # tool call is imminent)? If so we MUST move, ignoring hysteresis.
        current_ineligible = current is not None and current not in pool_tags

        if self.mode == RouterMode.MANUAL:
            if current_ineligible and pool:
                # Even in manual mode we refuse to silently break a tool loop:
                # recommend a safe model but flag it; the caller decides.
                target = self._pick_for_role(self.classify_role(ctx), pool, ctx)
                if target:
                    return RouteDecision(
                        target=target.tag, role=self.classify_role(ctx),
                        reason=(f"manual mode, but pinned model {current!r} can't "
                                f"handle this step (needs tools / bigger context)"),
                        switch=True, hard_gate=True,
                    )
            return RouteDecision(
                target=current or "", role="(manual)",
                reason="manual mode: human-pinned model", switch=False,
            )

        # AUTO modes: classify -> pick.
        role = self.classify_role(ctx)
        pick: Optional[mr.ModelRecord] = None
        if self.mode == RouterMode.AUTO_LLM:
            pick = self._pick_via_llm(ctx, pool)
        if pick is None:  # heuristic (also the auto_llm fallback)
            pick = self._pick_for_role(role, pool, ctx)

        if pick is None:
            # No eligible model at all — stay put, let the loop try current.
            return RouteDecision(
                target=current or "", role=role,
                reason="no eligible model found; keeping current", switch=False,
            )

        # HARD GATE overrides hysteresis.
        if current_ineligible:
            return RouteDecision(
                target=pick.tag, role=role,
                reason=f"capability/context gate: {current!r} ineligible -> {pick.tag}",
                switch=(pick.tag != current), hard_gate=True,
            )

        # Same as current -> no switch.
        if pick.tag == current:
            return RouteDecision(
                target=pick.tag, role=role,
                reason=f"already optimal ({pick.tag}) for role={role}", switch=False,
            )

        # HYSTERESIS: enforce a minimum dwell time before a voluntary switch.
        steps_since = ctx.step_index - self._last_switch_step
        if steps_since < self.min_steps_between_switches:
            return RouteDecision(
                target=current or pick.tag, role=role,
                reason=(f"sticky: {pick.tag} preferred for role={role} but only "
                        f"{steps_since} step(s) since last switch "
                        f"(<{self.min_steps_between_switches}); staying on {current}"),
                switch=False,
            )

        return RouteDecision(
            target=pick.tag, role=role,
            reason=f"role={role} -> {pick.tag} (dwell {steps_since} steps ok)",
            switch=True,
        )

    def maybe_route(self, ctx: RouteContext) -> tuple[RouteDecision, Optional[SwitchResult]]:
        """decide() and, if it says switch, drive manager.switch_to(). Records the
        step so hysteresis is measured from the actual switch."""
        decision = self.decide(ctx)
        # /autoswitch off freezes the active model, EXCEPT a hard capability gate
        # (never silently run a tool loop on a non-tool model).
        if not self.autoswitch and not decision.hard_gate:
            if decision.switch:
                decision = RouteDecision(
                    target=self.manager.active_model or decision.target,
                    role=decision.role,
                    reason=f"autoswitch off: would pick {decision.target}, staying put",
                    switch=False,
                )
        if not decision.switch or not decision.target:
            return decision, None
        # Anti-thrash / RAM: an auto switch UNLOADS the outgoing model and does
        # NOT block-warm the incoming one. Rationale:
        #   - unload_previous keeps at most one heavy model resident, honoring the
        #     README no-thrash recipe in code (independent of the server's
        #     OLLAMA_MAX_LOADED_MODELS), so routing among 65GB+42GB models can't
        #     pile up ~100GB waiting on Ollama's LRU.
        #   - warm=False avoids a synchronous up-to-120s /api/generate block inside
        #     the step loop; the incoming model pays cold-start on the first /v1
        #     call instead, which is the same wall-clock but doesn't read as a hang.
        result = self.manager.switch_to(
            decision.target, warm=False, unload_previous=True)
        if result.ok and result.model == decision.target:
            self._last_switch_step = ctx.step_index
        return decision, result
