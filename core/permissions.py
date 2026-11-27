"""Permission modes and the pre-execution gate.

Three modes, enforced in the loop BEFORE any tool runs:
  PLAN              - never execute; print intended calls and stop for the human.
  APPROVE_SENSITIVE - auto-run 'safe' calls; console y/N for 'sensitive' calls.
  BYPASS            - run everything EXCEPT 'forbidden' (which is NEVER run).

'forbidden' can never be run in any mode.
"""
from __future__ import annotations

from enum import Enum

from core.types import Sensitivity


class Mode(str, Enum):
    PLAN = "plan"
    APPROVE_SENSITIVE = "approve"
    BYPASS = "bypass"


# Decisions the gate can return.
RUN = "run"      # execute now
ASK = "ask"      # prompt the human (y/N) before executing
REFUSE = "refuse"  # never execute (forbidden), report refusal
HOLD = "hold"    # PLAN mode: do not execute, this is a dry run


def gate(mode: Mode, level: str) -> str:
    """Map (mode, sensitivity) -> gate decision. Pure; the loop does the I/O."""
    if level == Sensitivity.FORBIDDEN.value:
        return REFUSE  # never, in any mode

    if mode == Mode.PLAN:
        return HOLD  # dry run: nothing executes

    if mode == Mode.BYPASS:
        return RUN  # everything non-forbidden

    # APPROVE_SENSITIVE
    if level == Sensitivity.SENSITIVE.value:
        return ASK
    return RUN  # safe


def parse_mode(value: str) -> Mode:
    v = (value or "").strip().lower()
    aliases = {
        "plan": Mode.PLAN,
        "approve": Mode.APPROVE_SENSITIVE,
        "approve_sensitive": Mode.APPROVE_SENSITIVE,
        "bypass": Mode.BYPASS,
    }
    if v not in aliases:
        raise ValueError(f"unknown mode {value!r}; choose plan|approve|bypass")
    return aliases[v]
