"""SwitchingAgent: the agent loop with ON-THE-FLY model switching.

This is a thin variant of core.agent.Agent. The differences, and ONLY these:
  - Conversation history lives in the ModelManager (the single source of truth),
    not in a local variable. Switching models never loses it.
  - Each step asks the ModelManager for the ACTIVE brain (so a switch that
    happened between steps is picked up) and sends `manager.context_view()` — a
    per-model trimmed COPY — instead of the raw canon.
  - Before each step the Router may switch the active model (capability-guarded,
    hysteresis-damped).

Tool gating, permission modes, stall detection, and error handling are reused
verbatim from core.agent.Agent (composition), so behavior there is identical.

Cancellation: run() accepts an OPTIONAL `cancel` (a threading.Event). A GUI
\"Stop\" button sets it. It is checked at the TOP of each step, right AFTER the
brain turn, and BEFORE executing each tool call, and is threaded into both
brain.step (abort mid-generation) and the tool gate/execute (kill an in-flight
run_shell). When set the loop returns \"[stopped]\" promptly, releasing any GUI
lock. Passing None keeps today's behavior verbatim.

Balanced-turn invariant (BLOCKER FIX): history lives in the ModelManager and is
PERSISTED by the GUI after every turn. The recorded assistant turn carries N
tool_calls, so it MUST be followed by N tool results or the next provider
request (and the saved thread) is malformed — Ollama's /v1 endpoint rejects an
assistant-with-tool_calls not immediately answered per id, and Gemini's contents
are likewise unbalanced. When a Stop lands inside the execution loop we therefore
append a synthetic {\"cancelled\": True} tool result for the current call and
every remaining un-executed call before breaking, so the thread stays valid and
a follow-up message never fails.

Streaming + effort (GUI): `stream(kind, text)` receives live tokens ("think" /
"text") from brains that support on_delta, plus ("end", "") after every model
turn. When a turn was streamed, its thinking/text are NOT re-logged (the GUI
already rendered them live) and `final_streamed` tells the caller the final
answer is on screen. `on_usage(dict)` gets each turn's token stats. The
manager's effort level sets the step budget (unless max_steps is passed) and
appends an effort note to the system message of the per-call view.
"""
from __future__ import annotations

import dataclasses
import json
from typing import Callable, Optional

import config
from core.agent import (
    Agent, STOPPED, StepLog, _call_signature, brain_step, build_system_instruction,
    default_confirm, is_cancelled,
)
from core.permissions import Mode
from core.types import AssistantTurn, Message, Role
from model_manager import ModelManager
from router import RouteContext, Router
from tools.registry import Registry


class SwitchingAgent:
    def __init__(
        self,
        manager: ModelManager,
        router: Router,
        registry: Registry,
        mode: Mode,
        confirm: Optional[Callable[[str], bool]] = None,
        printer: Optional[Callable[[StepLog], None]] = None,
        max_steps: int = None,
        stall_repeats: int = None,
        stream: Optional[Callable[[str, str], None]] = None,
        on_usage: Optional[Callable[[dict], None]] = None,
        research: Optional[str] = None,
    ):
        self.manager = manager
        # Research before answering (research.py): "auto" | "always" | "off".
        # None = off, so scripts using this loop make no web calls they didn't ask for.
        self.research = research
        self._research_note = None
        self.stream = stream
        self.on_usage = on_usage
        self.final_streamed = False
        if max_steps is None and hasattr(manager, "max_steps"):
            max_steps = manager.max_steps()
        self.router = router
        self.registry = registry
        self.mode = mode
        self.max_steps = max_steps if max_steps is not None else config.MAX_STEPS
        self.stall_repeats = stall_repeats if stall_repeats is not None else config.STALL_REPEATS
        # Reuse Agent purely for _handle_call (tool gating/exec) + logging. Its
        # .brain is never used by _handle_call, so we leave it unset.
        self._gate = Agent(
            brain=None, registry=registry, mode=mode,
            confirm=confirm or default_confirm,
            printer=printer, max_steps=self.max_steps, stall_repeats=self.stall_repeats,
        )
        self.printer = self._gate.printer

    def _log(self, kind: str, text: str) -> None:
        self.printer(StepLog(kind, text))

    def run(self, goal: str, reset: bool = True, cancel=None, attached: Optional[dict] = None) -> str:
        # reset=True (default): start a fresh task — system prompt + this goal.
        # reset=False: CONTINUE the conversation — append this message as a user
        # turn to the existing history so the model remembers prior context
        # (this is what a chat thread uses for follow-up messages).
        # cancel (optional threading.Event): a GUI Stop button; see module docstring.
        # attached (optional, from attachments.prepare): files' text goes in front of
        # the message, pictures ride along for vision models, and the chat keeps what
        # the user typed (`shown`) plus a list of what was attached.
        user = Message(role=Role.USER, content=goal)
        if attached and (attached.get("text") or attached.get("images") or attached.get("meta")):
            files = attached.get("text") or ""
            user = Message(
                role=Role.USER,
                content=(files + "\n\n" + goal).strip() if files else goal,
                images=list(attached.get("images") or []),
                attachments=list(attached.get("meta") or []),
                shown=goal,
            )
        if reset or not self.manager.history:
            system = build_system_instruction(goal, self.registry, self.mode)
            self.manager.reset_history([Message(role=Role.SYSTEM, content=system), user])
        else:
            self.manager.append(user)
        # Clear the router's per-run dwell counter so hysteresis measured against
        # this run's step index doesn't inherit a switch step from a prior goal.
        self.router.reset()
        # Look the message's subjects up on the web before the first model turn.
        self._research_note = None
        if self.research and self.research != "off" and goal.strip() and not is_cancelled(cancel):
            self._pre_research(goal, cancel)
        tools_available = bool(self.registry.specs())
        recent_sigs: list[str] = []
        final_text = ""
        last_streamed_text = None
        self.final_streamed = False

        for step in range(1, self.max_steps + 1):
            # Level-1 cancel: bail before spending a step.
            if is_cancelled(cancel):
                self._log("system", "[stopped] run cancelled")
                final_text = STOPPED
                break

            # --- routing (before the step) -------------------------------- #
            ctx = RouteContext.from_history(
                goal=goal, step_index=step,
                history=self.manager.history, tools_available=tools_available,
            )
            decision, switch = self.router.maybe_route(ctx)
            if switch is not None:
                self._log("system", f"[route] {decision.reason}")
                self._log("system", f"[route] {switch.message}")
            elif decision.switch is False and decision.reason and step == 1:
                self._log("system", f"[route] {decision.reason}")

            active = self.manager.active_model or "(none)"
            self._log("system",
                      f"--- step {step}/{self.max_steps} "
                      f"[model={active}] (mode={self.mode.value}) ---")

            # --- the model turn ------------------------------------------- #
            streamed = {"think": False, "text": False}

            def on_delta(kind, text, _s=streamed):
                _s[kind] = True
                self.stream(kind, text)

            try:
                brain = self.manager.active_brain()
                view = self._with_research_note(
                    self._with_effort_note(self.manager.context_view()))
                turn: AssistantTurn = brain_step(
                    brain, view, self.registry.specs(), cancel,
                    on_delta=on_delta if self.stream else None,
                )
            except Exception as e:  # noqa: BLE001 - a brain failure must not crash
                self._log("system", f"brain error on {active}: {type(e).__name__}: {e}")
                final_text = f"[brain error on {active}] {e}"
                break
            finally:
                if self.stream:
                    self.stream("end", "")
            if getattr(turn, "usage", None):
                if hasattr(self.manager, "record_usage"):
                    self.manager.record_usage(turn.usage)
                if self.on_usage:
                    self.on_usage(turn.usage)

            # Cancel fired during generation: don't record a partial turn, stop.
            if is_cancelled(cancel):
                self._log("system", "[stopped] run cancelled during generation")
                final_text = STOPPED
                break

            if getattr(turn, "thinking", None) and not streamed["think"]:
                self._log("thinking", turn.thinking)
            if turn.text and not streamed["text"]:
                self._log("brain", turn.text)
            last_streamed_text = (turn.text or "") if streamed["text"] else None

            self.manager.append(Message(
                role=Role.ASSISTANT,
                content=turn.text or "",
                tool_calls=list(turn.tool_calls),
            ))

            if not turn.tool_calls:
                final_text = turn.text or ""
                if not final_text:
                    self._log("system", "brain returned no text and no tool calls; stopping.")
                break

            sig = _call_signature(turn.tool_calls)
            recent_sigs.append(sig)
            if (len(recent_sigs) >= self.stall_repeats
                    and all(s == sig for s in recent_sigs[-self.stall_repeats:])):
                self._log("system", f"stall detected (same calls x{self.stall_repeats}); stopping.")
                final_text = turn.text or "[stopped: repeated identical tool calls]"
                break

            if self.mode == Mode.PLAN:
                self._log("system", "PLAN mode: intended tool calls (nothing executed):")
                for tc in turn.tool_calls:
                    level = self.registry.classify(tc.name, tc.args) or "unknown"
                    self._log("tool", f"{tc.name}({json.dumps(tc.args, default=str)}) -> {level}")
                return "[plan] stopped for human review; see intended tool calls above."

            # Cross-provider caveat: the GeminiBrain correlates tool RESULTS to
            # calls by function NAME (the SDK's from_function_response drops ids).
            # If a single turn emits parallel calls to the SAME tool name and we
            # later switch to Gemini mid-loop, those results can't be
            # disambiguated. Ollama is id-correct; warn so the ambiguity isn't
            # silent. (Rare: most tools aren't called twice in parallel.)
            names = [tc.name for tc in turn.tool_calls]
            if len(names) != len(set(names)):
                dupes = sorted({n for n in names if names.count(n) > 1})
                self._log("system",
                          f"[warn] parallel calls to the same tool name {dupes} in one "
                          f"turn; results are name-correlated on the Gemini side — avoid "
                          f"switching to a Gemini model across this turn.")

            stopped = False
            calls = turn.tool_calls
            for idx, tc in enumerate(calls):
                # Level-1 cancel: never start another tool once stop is requested.
                if is_cancelled(cancel):
                    self._log("system", "[stopped] run cancelled before tool execution")
                    final_text = STOPPED
                    stopped = True
                    # BALANCE THE TURN: the assistant message already recorded N
                    # tool_calls. Append a synthetic cancelled result for this
                    # and every remaining un-executed call so the persisted
                    # history stays valid and the next follow-up message in this
                    # thread does not fail the provider's tool-pairing contract.
                    for pending in calls[idx:]:
                        self.manager.append(Message(
                            role=Role.TOOL,
                            content={"cancelled": True, "reason": "run stopped by user"},
                            tool_call_id=pending.id,
                            name=pending.name,
                        ))
                    break
                result = self._gate._handle_call(tc, cancel=cancel)
                self.manager.append(Message(
                    role=Role.TOOL, content=result, tool_call_id=tc.id, name=tc.name,
                ))
            if stopped:
                break
        else:
            self._log("system", f"reached MAX_STEPS ({self.max_steps}); stopping.")
            final_text = final_text or "[stopped: reached max steps]"

        if final_text:
            self._log("system", "DONE")
        self.final_streamed = bool(final_text) and final_text == last_streamed_text
        return final_text

    def _pre_research(self, goal: str, cancel) -> None:
        """research.py: write queries with the active model, search, read the top
        pages, and put the notes into the thread (a finished research tool call +
        result) — or, for a model without tool support, keep them for this run's
        message only. Never raises; a failure just means no notes."""
        try:
            import research as _research
            view = self._with_effort_note(self.manager.context_view())
            result = _research.pre_research(
                goal, self.manager, view, self.registry.specs(), cancel=cancel,
                log=lambda s: self._log("system", s), mode=self.research)
            if result and not is_cancelled(cancel):
                self._research_note = _research.inject(self.manager, result)
        except Exception as e:  # noqa: BLE001
            self._log("system", f"[research] skipped: {type(e).__name__}: {e}")

    def _with_research_note(self, view: list[Message]) -> list[Message]:
        """No-tools models: add the research notes to this run's message (the last
        user message of the view COPY). The saved thread never carries them."""
        note = self._research_note
        if not note:
            return view
        for i in range(len(view) - 1, -1, -1):
            if view[i].role == Role.USER:
                m = dataclasses.replace(view[i], content=str(view[i].content or "") + "\n\n" + note)
                return view[:i] + [m] + view[i + 1:]
        return view

    def _with_effort_note(self, view: list[Message]) -> list[Message]:
        """Append the effort note to the leading system message of this call's
        view COPY. The persisted canon never carries it, so changing effort
        mid-thread just changes the note on the next call."""
        note = getattr(self.manager, "effort_note", None)
        if not note or not view or view[0].role != Role.SYSTEM:
            return view
        first = dataclasses.replace(view[0], content=str(view[0].content) + "\n\n" + note())
        return [first] + view[1:]
