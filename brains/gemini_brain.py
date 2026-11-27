"""GeminiBrain: google-genai, model 'gemini-2.0-flash', MANUAL function calling.

Translation:
  ToolSpec         -> types.FunctionDeclaration (parameters_json_schema OR a
                      types.Schema fallback for older SDKs)
  history Messages -> system_instruction + list[types.Content]
  function_call    -> ToolCall
  tool result      -> types.Part.from_function_response(...)

Automatic function calling is DISABLED so we dispatch tools ourselves.
API key from GOOGLE_API_KEY / GEMINI_API_KEY (env only).
"""
from __future__ import annotations

import base64
import os
import uuid

from google import genai
from google.genai import types

import config
from core.brain import Brain
from core.types import AssistantTurn, Message, Role, ToolCall, ToolSpec


def _to_plain(obj):
    """Recursively convert Gemini arg maps/lists to plain python."""
    if isinstance(obj, dict):
        return {k: _to_plain(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_to_plain(v) for v in obj]
    try:
        # MapComposite / proto structs are dict-like.
        return {k: _to_plain(v) for k, v in dict(obj).items()}
    except Exception:  # noqa: BLE001
        return obj


def _json_schema_to_schema(node):
    """Convert a JSON-Schema (OpenAPI-subset) dict into a types.Schema.

    Fallback path for older google-genai releases whose FunctionDeclaration does
    NOT accept `parameters_json_schema` and require a `parameters=types.Schema`
    object. Handles the subset our tools use: object/array/string/number/
    integer/boolean, properties, required, items, enum, description.
    """
    if not isinstance(node, dict):
        return None
    t = node.get("type", "object")
    kwargs = {}
    if isinstance(t, str):
        kwargs["type"] = t.upper()  # types.Type enum values are upper-case
    if node.get("description"):
        kwargs["description"] = node["description"]
    if node.get("enum"):
        kwargs["enum"] = [str(v) for v in node["enum"]]
    if isinstance(t, str) and t.lower() == "object" or "properties" in node:
        props = node.get("properties") or {}
        kwargs["properties"] = {
            k: _json_schema_to_schema(v) for k, v in props.items()
        }
        if node.get("required"):
            kwargs["required"] = list(node["required"])
    if isinstance(t, str) and t.lower() == "array" and node.get("items"):
        kwargs["items"] = _json_schema_to_schema(node["items"])
    return types.Schema(**kwargs)


def _build_function_declaration(spec: ToolSpec):
    """Build a FunctionDeclaration in a way that works across google-genai
    versions. Newer releases accept `parameters_json_schema` (a plain dict);
    older 1.x require `parameters=types.Schema(...)`. Try the modern path first
    and fall back to constructing a Schema so a satisfied-but-older SDK does not
    raise inside step() and get masked as a generic brain error."""
    try:
        return types.FunctionDeclaration(
            name=spec.name,
            description=spec.description,
            parameters_json_schema=spec.parameters,
        )
    except Exception:  # noqa: BLE001 - unsupported kwarg on older SDKs
        return types.FunctionDeclaration(
            name=spec.name,
            description=spec.description,
            parameters=_json_schema_to_schema(spec.parameters),
        )


class GeminiBrain(Brain):
    name = "gemini"

    def __init__(self, model: str = None):
        if not (os.environ.get("GOOGLE_API_KEY") or os.environ.get("GEMINI_API_KEY")):
            raise RuntimeError(
                "set GOOGLE_API_KEY or GEMINI_API_KEY in the environment for GeminiBrain"
            )
        self.model = model or config.GEMINI_MODEL
        # Client auto-reads GOOGLE_API_KEY / GEMINI_API_KEY.
        self.client = genai.Client()
        # Fail LOUDLY at startup if the installed SDK cannot build a tool
        # declaration at all, instead of masking it later as a per-step
        # "[brain error]" (which reads as an unexplained no-op).
        try:
            _build_function_declaration(ToolSpec(
                name="_probe",
                description="startup capability probe",
                parameters={
                    "type": "object",
                    "properties": {"x": {"type": "string"}},
                    "required": ["x"],
                },
            ))
        except Exception as e:  # noqa: BLE001
            raise RuntimeError(
                "installed google-genai cannot build a FunctionDeclaration "
                f"({type(e).__name__}: {e}); upgrade the SDK "
                "(`pip install -U 'google-genai>=1.10.0'`)."
            ) from e

    # --- translation: our tools -> Gemini declarations --------------------
    @staticmethod
    def _tools(specs: list[ToolSpec]):
        decls = [_build_function_declaration(s) for s in specs]
        return [types.Tool(function_declarations=decls)]

    # --- translation: our history -> Gemini contents ----------------------
    @staticmethod
    def _contents(messages: list[Message]):
        system_parts: list[str] = []
        contents: list[types.Content] = []
        i = 0
        n = len(messages)
        while i < n:
            m = messages[i]
            if m.role == Role.SYSTEM:
                if m.content:
                    system_parts.append(str(m.content))
                i += 1
                continue
            if m.role == Role.USER:
                parts = []
                for b64 in getattr(m, "images", None) or []:
                    try:
                        raw = base64.b64decode(b64)
                        mime = "image/png" if raw.startswith(b"\x89PNG") else "image/jpeg"
                        parts.append(types.Part.from_bytes(data=raw, mime_type=mime))
                    except Exception:  # noqa: BLE001 - a bad picture must not break the turn
                        continue
                parts.append(types.Part(text=str(m.content or "")))
                contents.append(types.Content(role="user", parts=parts))
                i += 1
                continue
            if m.role == Role.ASSISTANT:
                parts = []
                if m.content:
                    parts.append(types.Part(text=str(m.content)))
                for tc in m.tool_calls:
                    parts.append(types.Part(function_call=types.FunctionCall(
                        name=tc.name, args=tc.args or {}
                    )))
                if not parts:
                    parts = [types.Part(text="")]
                contents.append(types.Content(role="model", parts=parts))
                i += 1
                continue
            if m.role == Role.TOOL:
                # Batch consecutive tool results into one role="tool" Content
                # (correct for parallel function calls).
                tool_parts = []
                while i < n and messages[i].role == Role.TOOL:
                    tm = messages[i]
                    response = tm.content
                    if not isinstance(response, dict):
                        response = {"result": response}
                    tool_parts.append(types.Part.from_function_response(
                        name=tm.name or "tool", response=response
                    ))
                    i += 1
                contents.append(types.Content(role="tool", parts=tool_parts))
                continue
            i += 1
        return ("\n\n".join(system_parts) or None), contents

    def step(self, messages: list[Message], tools: list[ToolSpec], cancel=None) -> AssistantTurn:
        # `cancel` is accepted for interface parity with the cancellable loop but
        # intentionally IGNORED here: Gemini stays non-streaming, so a stop takes
        # effect BETWEEN steps (the loop checks the signal), not mid-generation.
        system_instruction, contents = self._contents(messages)
        cfg = types.GenerateContentConfig(
            system_instruction=system_instruction,
            tools=self._tools(tools),
            automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
        )
        response = self.client.models.generate_content(
            model=self.model, contents=contents, config=cfg
        )
        # A safety-blocked or otherwise empty response has no candidates; surface
        # the block reason instead of raising IndexError (which the loop would
        # mask as a generic brain error).
        candidates = getattr(response, "candidates", None) or []
        if not candidates:
            feedback = getattr(response, "prompt_feedback", None)
            return AssistantTurn(
                text=f"[gemini returned no candidates; prompt_feedback={feedback}]",
                tool_calls=[],
            )
        candidate = candidates[0]
        content = getattr(candidate, "content", None)
        parts = (getattr(content, "parts", None) if content else None) or []
        if not parts:
            finish = getattr(candidate, "finish_reason", None)
            safety = getattr(candidate, "safety_ratings", None)
            return AssistantTurn(
                text=f"[gemini returned an empty candidate; finish_reason={finish} "
                     f"safety_ratings={safety}]",
                tool_calls=[],
            )
        text_chunks: list[str] = []
        tool_calls: list[ToolCall] = []
        for part in parts:
            if getattr(part, "text", None):
                text_chunks.append(part.text)
            fc = getattr(part, "function_call", None)
            if fc:
                tool_calls.append(ToolCall(
                    name=fc.name,
                    args=_to_plain(fc.args or {}),
                    id=getattr(fc, "id", None) or ("call_" + uuid.uuid4().hex[:12]),
                ))
        text = "\n".join(text_chunks).strip() or None
        return AssistantTurn(text=text, tool_calls=tool_calls)
