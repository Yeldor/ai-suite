"""The provider-agnostic agent loop.

Build a system instruction (tools + goal) -> call brain.step -> gate each tool
call by permission mode -> execute (exceptions become error results, never a
crash) -> append results -> repeat until the brain returns text with no tool
calls, or MAX_STEPS, or a stall is detected.

Cancellation: run() accepts an OPTIONAL `cancel` (a threading.Event, or any
object with `is_set()`). A GUI \"Stop\" button sets it. The loop checks it at the
TOP of each step, right AFTER the brain turn (so a partial cancelled turn is not
recorded), and BEFORE executing each tool call; when set it stops promptly and
returns \"[stopped]\". The same Event is threaded into brain.step (abort
mid-generation) and into tool.execute (kill an in-flight subprocess). Passing
None keeps the original behavior verbatim, so run.py / run_interactive.py are
unaffected.

Balanced-turn invariant: when a Stop lands inside the per-call execution loop we
append a synthetic cancelled tool result for EVERY tool_call that did not run,
so the recorded assistant turn (which carries N tool_calls) is always followed
by N tool results. core.agent keeps history in a local variable that is
discarded on return, so an unbalanced turn was harmless here; the fix is applied
for parity and defensiveness with SwitchingAgent, whose history is persisted."""
from __future__ import annotations

import inspect
import json
from dataclasses import dataclass
from typing import Callable, Optional

import config
from core.brain import Brain
from core.permissions import ASK, HOLD, REFUSE, RUN, Mode, gate
from core.types import AssistantTurn, Message, Role, ToolCall
from tools.registry import Registry

STOPPED = "[stopped]"


def default_confirm(prompt: str) -> bool:
    try:
        return input(f"{prompt} [y/N]: ").strip().lower() in ("y", "yes")
    except EOFError:
        return False


def is_cancelled(cancel) -> bool:
    """True iff a cancel signal was provided and is set. Tolerates any object
    exposing is_set(); None means 'no cancellation requested'."""
    try:
        return cancel is not None and cancel.is_set()
    except Exception:  # noqa: BLE001 - a malformed signal must never crash the loop
        return False


def _accepts_kw(func, name: str) -> bool:
    """Does `func` accept keyword `name` (explicitly or via **kwargs)? Lets us
    stay backward compatible with brains/tools whose signatures predate it."""
    try:
        params = inspect.signature(func).parameters
    except (TypeError, ValueError):
        return False
    return (name in params) or any(
        p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
    )


def _accepts_cancel(func) -> bool:
    return _accepts_kw(func, "cancel")


def brain_step(brain: Brain, messages: list[Message], specs, cancel,
               on_delta=None) -> AssistantTurn:
    """Call brain.step, threading `cancel` / `on_delta` (live token callback)
    only if the brain understands them."""
    kwargs = {}
    if cancel is not None and _accepts_cancel(brain.step):
        kwargs["cancel"] = cancel
    if on_delta is not None and _accepts_kw(brain.step, "on_delta"):
        kwargs["on_delta"] = on_delta
    return brain.step(messages, specs, **kwargs)


def execute_tool(tool, args: dict, cancel):
    """Call tool.execute, threading `cancel` only if the tool understands it (so
    unmodified tools like read_file keep their two-argument execute)."""
    if cancel is not None and _accepts_cancel(tool.execute):
        return tool.execute(args, cancel=cancel)
    return tool.execute(args)


def build_system_instruction(goal: str, registry: Registry, mode: Mode) -> str:
    # Built-in behavioral rules (the baked-in "no-shitters") + the user's own
    # Agent Dogmas on top. Both optional; never break the loop if absent.
    try:
        import dogmas as _dogmas
        inception = (getattr(_dogmas, "INCEPTION", "") or "").strip()
        baked = (_dogmas.get_axioms() or "").strip()
        user = (_dogmas.get_dogmas() or "").strip()
    except Exception:  # noqa: BLE001
        inception, baked, user = "", "", ""
    lines = []
    if inception:
        lines += [inception, ""]
    lines += [
        "You are an autonomous engineering agent that accomplishes a goal by "
        "calling tools. Think step by step. Call one or more tools when useful; "
        "when the goal is complete, reply with a final plain-text answer and NO "
        "tool calls.",
        "",
    ]
    if baked:
        lines += [baked, ""]
    if user:
        lines += [
            "ADDITIONAL USER RULES (Agent Dogmas) — follow these on top of the "
            "above, unless they conflict with the safety rules:",
            user, "",
        ]
    lines += [
        f"Permission mode: {mode.value}. Sensitive actions may require human "
        "approval or may be blocked; forbidden actions are never executed.",
        "",
        "Available tools:",
    ]
    for spec in registry.specs():
        props = ", ".join((spec.parameters.get("properties") or {}).keys())
        lines.append(f"- {spec.name}({props}): {spec.description}")
    lines += ["", f"GOAL: {goal}"]
    return "\n".join(lines)


def _call_signature(calls: list[ToolCall]) -> str:
    return json.dumps(
        [(c.name, c.args) for c in calls], sort_keys=True, default=str
    )


@dataclass
class StepLog:
    kind: str   # 'brain' | 'tool' | 'result' | 'gate' | 'system'
    text: str


class Agent:
    def __init__(
        self,
        brain: Brain,
        registry: Registry,
        mode: Mode,
        confirm: Callable[[str], bool] = default_confirm,
        printer: Optional[Callable[[StepLog], None]] = None,
        max_steps: int = None,
        stall_repeats: int = None,
    ):
        self.brain = brain
        self.registry = registry
        self.mode = mode
        self.confirm = confirm
        self.max_steps = max_steps if max_steps is not None else config.MAX_STEPS
        self.stall_repeats = stall_repeats if stall_repeats is not None else config.STALL_REPEATS
        self.printer = printer or self._default_printer

    @staticmethod
    def _default_printer(log: StepLog) -> None:
        prefix = {
            "brain": "[brain]",
            "thinking": "[thinking]",
            "tool": "[tool]",
            "result": "[result]",
            "gate": "[gate]",
            "system": "[system]",
        }.get(log.kind, "[log]")
        print(f"{prefix} {log.text}")

    def _log(self, kind: str, text: str) -> None:
        self.printer(StepLog(kind, text))

    def run(self, goal: str, cancel=None) -> str:
        system = build_system_instruction(goal, self.registry, self.mode)
        messages: list[Message] = [
            Message(role=Role.SYSTEM, content=system),
            Message(role=Role.USER, content=goal),
        ]
        recent_sigs: list[str] = []
        sig_counts: dict[str, int] = {}
        final_text = ""

        for step in range(1, self.max_steps + 1):
            # Level-1 cancel: bail before spending a step.
            if is_cancelled(cancel):
                self._log("system", "[stopped] run cancelled")
                final_text = STOPPED
                break

            self._log("system", f"--- step {step}/{self.max_steps} (mode={self.mode.value}) ---")
            try:
                turn: AssistantTurn = brain_step(self.brain, messages, self.registry.specs(), cancel)
            except Exception as e:  # noqa: BLE001 - brain failures shouldn't crash the process
                self._log("system", f"brain error: {type(e).__name__}: {e}")
                final_text = f"[brain error] {e}"
                break

            # Cancel fired during generation: don't record a partial turn, stop.
            if is_cancelled(cancel):
                self._log("system", "[stopped] run cancelled during generation")
                final_text = STOPPED
                break

            if getattr(turn, "thinking", None):
                self._log("thinking", turn.thinking)
            if turn.text:
                self._log("brain", turn.text)

            # Record the assistant turn verbatim in history.
            messages.append(Message(
                role=Role.ASSISTANT,
                content=turn.text or "",
                tool_calls=list(turn.tool_calls),
            ))

            if not turn.tool_calls:
                # No tools => final answer (or an empty/stalled turn).
                final_text = turn.text or ""
                if not final_text:
                    self._log("system", "brain returned no text and no tool calls; stopping.")
                break

            # Stall detection: break on N identical CONSECUTIVE tool-call turns,
            # OR on the same signature recurring N times overall (catches
            # oscillating A,B,A,B,... loops that never repeat consecutively).
            sig = _call_signature(turn.tool_calls)
            recent_sigs.append(sig)
            if len(recent_sigs) > self.stall_repeats:
                recent_sigs.pop(0)  # bound memory; only the tail matters
            sig_counts[sig] = sig_counts.get(sig, 0) + 1
            consecutive = (len(recent_sigs) >= self.stall_repeats
                           and all(s == sig for s in recent_sigs[-self.stall_repeats:]))
            if consecutive or sig_counts[sig] >= self.stall_repeats:
                self._log("system", f"stall detected (same calls x{self.stall_repeats}); stopping.")
                final_text = turn.text or "[stopped: repeated identical tool calls]"
                break

            # PLAN mode: print intended calls for the whole turn and stop.
            if self.mode == Mode.PLAN:
                self._log("system", "PLAN mode: intended tool calls (nothing executed):")
                for tc in turn.tool_calls:
                    level = self.registry.classify(tc.name, tc.args) or "unknown"
                    self._log("tool", f"{tc.name}({json.dumps(tc.args, default=str)}) -> {level}")
                return "[plan] stopped for human review; see intended tool calls above."

            # Execute each call under the gate, appending a tool result per call.
            stopped = False
            calls = turn.tool_calls
            for idx, tc in enumerate(calls):
                # Level-1 cancel: never start another tool once stop is requested.
                if is_cancelled(cancel):
                    self._log("system", "[stopped] run cancelled before tool execution")
                    final_text = STOPPED
                    stopped = True
                    # Keep the assistant turn balanced: every tool_call must be
                    # answered by a tool result. Append a synthetic cancelled
                    # result for this and every remaining un-executed call.
                    for pending in calls[idx:]:
                        messages.append(Message(
                            role=Role.TOOL,
                            content={"cancelled": True, "reason": "run stopped by user"},
                            tool_call_id=pending.id,
                            name=pending.name,
                        ))
                    break
                result = self._handle_call(tc, cancel=cancel)
                messages.append(Message(
                    role=Role.TOOL,
                    content=result,
                    tool_call_id=tc.id,
                    name=tc.name,
                ))
            if stopped:
                break
        else:
            self._log("system", f"reached MAX_STEPS ({self.max_steps}); stopping.")
            final_text = final_text or "[stopped: reached max steps]"

        if final_text:
            self._log("system", "DONE")
        return final_text

    def _handle_call(self, tc: ToolCall, cancel=None) -> dict:
        tool = self.registry.get(tc.name)
        self._log("tool", f"{tc.name}({json.dumps(tc.args, default=str)})")
        if tool is None:
            msg = f"unknown tool {tc.name!r}"
            self._log("result", msg)
            return {"error": msg}

        level = tool.classify(tc.args)
        decision = gate(self.mode, level)

        if decision == REFUSE:
            self._log("gate", f"REFUSED (forbidden): {tc.name}")
            return {"refused": True, "reason": "forbidden by hard denylist / policy", "level": level}

        if decision == HOLD:  # should not reach here (PLAN handled earlier)
            return {"held": True, "reason": "plan mode dry run", "level": level}

        if decision == ASK:
            self._log("gate", f"SENSITIVE: {tc.name}({json.dumps(tc.args, default=str)})")
            if not self.confirm(f"Approve sensitive call {tc.name}?"):
                self._log("gate", "user declined")
                return {"skipped": True, "reason": "user declined sensitive call", "level": level}

        # A stop may have arrived while we were parked in the confirm gate.
        if is_cancelled(cancel):
            self._log("gate", "cancelled before execution")
            return {"cancelled": True, "reason": "run cancelled before tool execution"}

        # RUN (or approved ASK): execute, wrapping any exception as an error result.
        # `cancel` is threaded through so a long-running tool (run_shell) can be
        # killed in flight; tools that don't accept it are called unchanged.
        try:
            result = execute_tool(tool, tc.args, cancel)
            if not isinstance(result, dict):
                result = {"result": result}
        except Exception as e:  # noqa: BLE001 - never crash the loop
            result = {"error": f"{type(e).__name__}: {e}"}
        # Compact log of the result.
        preview = json.dumps(result, default=str)
        if len(preview) > 500:
            preview = preview[:500] + "...[truncated]"
        self._log("result", preview)
        return result
