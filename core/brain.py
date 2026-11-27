"""The pluggable-brain contract. A Brain turns conversation history + tool specs
into one assistant turn. Implementations translate to/from a provider SDK; the
loop never sees the SDK."""
from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Optional

from core.types import AssistantTurn, Message, ToolSpec


class Brain(ABC):
    name: str = "brain"

    @abstractmethod
    def step(self, messages: list[Message], tools: list[ToolSpec],
             cancel: Optional["object"] = None) -> AssistantTurn:
        """Given the full history and the available tools, return the model's
        next turn (text and/or tool calls). Must not execute any tool.

        `cancel` is an OPTIONAL threading.Event (or any object exposing
        `is_set()`). When provided, an implementation SHOULD check it and abort
        generation early, returning whatever partial (or empty) AssistantTurn it
        has. Passing None (the default) preserves the original, non-cancellable
        behavior, so existing callers are unaffected."""
        raise NotImplementedError
