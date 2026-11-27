"""Tool contract. A Tool exposes a vendor-neutral ToolSpec, a classifier that
labels a specific call safe/sensitive/forbidden, and an execute() that returns a
JSON-serializable dict. Tools NEVER import a provider SDK."""
from __future__ import annotations

from abc import ABC, abstractmethod

from core.types import Sensitivity, ToolSpec

SAFE = Sensitivity.SAFE.value
SENSITIVE = Sensitivity.SENSITIVE.value
FORBIDDEN = Sensitivity.FORBIDDEN.value


class Tool(ABC):
    @property
    @abstractmethod
    def spec(self) -> ToolSpec:
        ...

    @property
    def name(self) -> str:
        return self.spec.name

    @abstractmethod
    def classify(self, args: dict) -> str:
        """Return SAFE | SENSITIVE | FORBIDDEN for these specific args."""
        ...

    @abstractmethod
    def execute(self, args: dict, cancel=None) -> dict:
        """Run the tool. Must return a JSON-serializable dict. May raise; the
        loop converts exceptions into an error result fed back to the model.

        `cancel` is an OPTIONAL threading.Event (or any object with is_set()).
        Long-running tools SHOULD poll it and abort promptly, returning a
        {\"cancelled\": True, ...} result. Tools with no interruptible work may
        accept and ignore it (or omit the parameter entirely — the agent loop
        only passes `cancel` to tools whose execute() declares it, so existing
        two-argument tools keep working unchanged)."""
        ...
