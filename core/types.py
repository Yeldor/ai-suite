"""Provider-agnostic core types.

Nothing in this module (or anything that imports only this module) may import a
provider SDK. Brains translate these types to/from their vendor formats; the
agent loop and the tools speak ONLY these types.
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Optional


class Role(str, Enum):
    SYSTEM = "system"
    USER = "user"
    ASSISTANT = "assistant"
    TOOL = "tool"


class Sensitivity(str, Enum):
    SAFE = "safe"
    SENSITIVE = "sensitive"
    FORBIDDEN = "forbidden"


@dataclass
class ToolSpec:
    """A vendor-neutral tool description. `parameters` is a JSON Schema object
    (the OpenAPI-subset both Gemini and OpenAI/Ollama accept)."""

    name: str
    description: str
    parameters: dict  # {"type": "object", "properties": {...}, "required": [...]}


@dataclass
class ToolCall:
    """A model's request to call one tool. `id` is our own stable handle; it is
    reused when we hand the result back so both provider formats stay consistent."""

    name: str
    args: dict
    id: str = field(default_factory=lambda: "call_" + uuid.uuid4().hex[:12])


@dataclass
class ToolResult:
    tool_call_id: str
    name: str
    content: Any  # dict (preferred) or str
    is_error: bool = False


@dataclass
class Message:
    """One turn of provider-agnostic conversation history.

    - role SYSTEM/USER/ASSISTANT: `content` is text (may be empty for an
      assistant turn that is purely tool calls).
    - role ASSISTANT: may also carry `tool_calls`.
    - role TOOL: a tool result. `content` holds the structured result
      (dict or str), `tool_call_id` and `name` identify which call it answers.
    """

    role: Role
    content: Any = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    tool_call_id: Optional[str] = None
    name: Optional[str] = None
    # USER turns with attachments (attachments.py): `images` are base64 PNG/JPEG
    # for vision models; `attachments` describes each dropped file for the chat
    # (name, kind, size, thumbnail); `shown` is what the user typed, since
    # `content` also carries the attached files' text in front of it.
    images: list = field(default_factory=list)
    attachments: list = field(default_factory=list)
    shown: Optional[str] = None


@dataclass
class AssistantTurn:
    """What a Brain returns from one step: optional text plus zero or more tool
    calls. No tool calls => the loop treats `text` as the final answer.
    `thinking` is an optional chain-of-thought (from reasoning models) to surface
    in the UI; it is never fed back into conversation history. `usage` is an
    optional provider-neutral stats dict (prompt_tokens, output_tokens,
    tok_per_s, ...) for the GUI token meter; None when the brain can't say."""

    text: Optional[str] = None
    tool_calls: list[ToolCall] = field(default_factory=list)
    thinking: Optional[str] = None
    usage: Optional[dict] = None
