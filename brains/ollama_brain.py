"""OllamaBrain (V3): Ollama's NATIVE /api/chat endpoint, streamed as NDJSON.

Why native instead of the OpenAI-compatible /v1 (what V2 used):
  * num_ctx. Over /v1 Ollama IGNORES options.num_ctx (verified on 0.40.11: a
    request with num_ctx=12288 left the model at its server default), so the
    runtime window never matched the ModelManager's trim budget. /api/chat
    honors options.num_ctx, so the window the server uses == the window we trim
    for. The ModelManager constructs each brain with the SAME num_ctx it derives
    its trim budget from.
  * Thinking control. /v1 dropped `think: false` (qwen3 kept thinking in "Fast"
    mode). /api/chat takes `think` exactly as documented: true/false, or a named
    level from the model's /api/show `thinking.values` ("low", "medium", "max").
    The ModelManager maps the effort scale onto those values and sets
    `self.think`; None means "send nothing, use the model default".
  * Real token stats. The final chunk carries prompt_eval_count, eval_count and
    the durations, which feed the GUI token meter and the learned speed sort.

Streaming: every chunk's `message.thinking` / `message.content` piece is handed
to the optional `on_delta(kind, text)` callback ("think" / "text") so the GUI
can render tokens as they arrive. Tool calls arrive whole (not as deltas).

Cancellation: step() accepts an optional `cancel` (threading.Event, or anything
with is_set()). A watcher thread closes the HTTP response the moment cancel is
set, so Stop works even while the server is silent (cold-loading a 66GB model
or evaluating a long prompt), not just between chunks. On cancel we return
whatever partial turn was accumulated.

Which server: unless a base_url is passed, every request goes to the host
Bootleg Claude currently runs on (host_link.ollama_base() + ollama_headers():
the Mac through its tunnel, this computer's private Ollama, or a LAN host's
/ollama with this computer's key), looked up per request.
"""
from __future__ import annotations

import json
import threading
import time
import uuid

import requests

import config
import host_link
from core.brain import Brain
from core.types import AssistantTurn, Message, Role, ToolCall, ToolSpec

# (connect, read) timeouts. The read timeout is per-chunk, so it only has to
# cover the longest silence: a cold load of the biggest model + prompt eval.
_TIMEOUT = (10, 900)


def _native_base(url: str) -> str:
    url = (url or "http://localhost:11434").rstrip("/")
    if url.endswith("/v1"):
        url = url[: -len("/v1")]
    return url.rstrip("/")


class _ThinkSplitter:
    """Routes an inline <think>...</think> prefix in streamed CONTENT to the
    thinking channel. Ollama's parsers usually split thinking out already; this
    covers models whose template leaves the tags inline. Only a leading block is
    treated as thinking (that's where reasoning models put it)."""

    OPEN, CLOSE = "<think>", "</think>"

    def __init__(self):
        self.buf = ""            # all content seen so far
        self.sent_think = 0      # chars of thinking already emitted
        self.sent_text = 0       # chars of answer already emitted

    def _split(self):
        s = self.buf.lstrip()
        if s.startswith(self.OPEN):
            body = s[len(self.OPEN):]
            end = body.find(self.CLOSE)
            if end < 0:
                # Hold back a partial closing tag at the tail.
                for k in range(len(self.CLOSE) - 1, 0, -1):
                    if body.endswith(self.CLOSE[:k]):
                        body = body[:-k]
                        break
                return body, ""
            return body[:end], body[end + len(self.CLOSE):].lstrip("\n")
        if s and self.OPEN.startswith(s):
            return "", ""        # could still become "<think>": hold
        return "", self.buf

    def feed(self, piece: str):
        """Returns (new_thinking, new_text) to emit for this piece."""
        self.buf += piece
        think, text = self._split()
        out_t, out_a = think[self.sent_think:], text[self.sent_text:]
        self.sent_think, self.sent_text = len(think), len(text)
        return out_t, out_a

    def final(self):
        think, text = self._split()
        return think.strip() or None, text.strip()


class OllamaBrain(Brain):
    name = "ollama"

    def __init__(self, model: str = None, base_url: str = None, num_ctx: int = None,
                 think=None, **_legacy):
        # **_legacy swallows the V2 kwargs (api_key, reasoning, reasoning_style)
        # so older callers keep constructing a brain without error.
        self.model = model or config.OLLAMA_MODEL
        # None = follow the current host (host_link), resolved per request.
        self._base = _native_base(base_url) if base_url else None
        self.num_ctx = num_ctx
        # Value sent as `think` (True/False/"low"/...); None = model default.
        # Mutated in place by the ModelManager when the effort level changes.
        self.think = think
        # More of Ollama's options for this brain ({"num_predict": 1800, ...}). The browser helper sets
        # them on its own copy: a model stuck in a loop would otherwise run for minutes with nothing to show.
        self.options = {}
        self.session = requests.Session()
        # Requests to the host's Ollama never go through a system proxy.
        self.session.trust_env = False

    @property
    def base(self) -> str:
        if self._base:
            return self._base
        base = host_link.ollama_base()
        if not base and host_link.lazy_pending():
            # This computer's private Ollama starts with the first model call (the GUI
            # normally starts it while loading the model; this covers other callers).
            ok, msg = host_link.ensure_llm()
            if not ok:
                raise RuntimeError(f"Chat couldn't start on {host_link.label()}: {msg}")
            base = host_link.ollama_base()
        if not base:
            raise RuntimeError(f"Chat isn't running on {host_link.label()} yet. Try sending again.")
        return base

    # --- translation: our tools -> Ollama tools schema --------------------
    @staticmethod
    def _tools(specs: list[ToolSpec]):
        return [
            {
                "type": "function",
                "function": {
                    "name": s.name,
                    "description": s.description,
                    "parameters": s.parameters,
                },
            }
            for s in specs
        ]

    # --- translation: our history -> Ollama messages ----------------------
    @staticmethod
    def _messages(messages: list[Message]):
        out = []
        for m in messages:
            if m.role in (Role.SYSTEM, Role.USER):
                msg = {"role": m.role.value, "content": str(m.content or "")}
                # Pictures for vision models (base64). The manager's context view
                # already took them out for models that can't see.
                if m.role == Role.USER and getattr(m, "images", None):
                    msg["images"] = list(m.images)
                out.append(msg)
            elif m.role == Role.ASSISTANT:
                msg = {"role": "assistant", "content": str(m.content or "")}
                if m.tool_calls:
                    msg["tool_calls"] = [
                        {"id": tc.id, "function": {"name": tc.name, "arguments": tc.args or {}}}
                        for tc in m.tool_calls
                    ]
                out.append(msg)
            elif m.role == Role.TOOL:
                content = m.content
                if not isinstance(content, str):
                    content = json.dumps(content, default=str)
                out.append({
                    "role": "tool",
                    "content": content,
                    "tool_call_id": m.tool_call_id or "",
                    "tool_name": m.name or "",
                })
        return out

    def _payload(self, messages: list[Message], tools: list[ToolSpec], think) -> dict:
        payload = {
            "model": self.model,
            "messages": self._messages(messages),
            "stream": True,
        }
        if tools:
            payload["tools"] = self._tools(tools)
        if self.num_ctx:
            payload["options"] = {"num_ctx": int(self.num_ctx)}
        if self.options:
            payload["options"] = {**payload.get("options", {}), **self.options}
        if think is not None:
            payload["think"] = think
        return payload

    @staticmethod
    def _cancelled(cancel) -> bool:
        try:
            return cancel is not None and cancel.is_set()
        except Exception:  # noqa: BLE001
            return False

    def _post(self, payload: dict):
        headers = {} if self._base else host_link.ollama_headers()
        resp = self.session.post(f"{self.base}/api/chat", json=payload, headers=headers or None,
                                 stream=True, timeout=_TIMEOUT)
        if resp.status_code >= 400:
            try:
                err = resp.json().get("error") or resp.text
            except ValueError:
                err = resp.text
            resp.close()
            raise RuntimeError(f"ollama {resp.status_code}: {err}")
        return resp

    def step(self, messages: list[Message], tools: list[ToolSpec], cancel=None,
             on_delta=None) -> AssistantTurn:
        if self._cancelled(cancel):
            return AssistantTurn(text=None, tool_calls=[], thinking=None)
        think = self.think
        t0 = time.time()   # before the POST: Ollama only sends headers with the first token
        # A model without a thinking knob rejects `think`, and one whose template
        # has no tool support rejects `tools` (many uncensored GGUFs): drop the
        # rejected field and retry, so the model still works as plain chat.
        for _ in range(3):
            try:
                resp = self._post(self._payload(messages, tools, think))
                break
            except RuntimeError as e:
                err = str(e).lower()
                if think is not None and "think" in err:
                    think = None
                elif tools and "tools" in err:
                    tools = []
                else:
                    raise
        else:
            raise RuntimeError("ollama rejected the request")
        return self._consume(resp, cancel, on_delta, t0)

    def _consume(self, resp, cancel, on_delta, t0: float) -> AssistantTurn:
        done = threading.Event()

        def _watch():
            # Close the stream as soon as Stop is pressed, even mid-silence.
            while not done.wait(0.1):
                if self._cancelled(cancel):
                    try:
                        resp.close()
                    except Exception:  # noqa: BLE001
                        pass
                    return

        if cancel is not None:
            threading.Thread(target=_watch, daemon=True).start()

        def emit(kind, text):
            if on_delta and text:
                try:
                    on_delta(kind, text)
                except Exception:  # noqa: BLE001 - a UI hiccup must not kill the turn
                    pass

        splitter = _ThinkSplitter()
        thinking_parts: list[str] = []
        tool_calls: list[ToolCall] = []
        final: dict = {}
        first_token = None
        try:
            for line in resp.iter_lines():
                if self._cancelled(cancel):
                    break
                if not line:
                    continue
                obj = json.loads(line)
                if obj.get("error"):
                    raise RuntimeError(f"ollama: {obj['error']}")
                msg = obj.get("message") or {}
                th = msg.get("thinking")
                if th:
                    first_token = first_token or time.time()
                    thinking_parts.append(th)
                    emit("think", th)
                piece = msg.get("content")
                if piece:
                    first_token = first_token or time.time()
                    t_new, a_new = splitter.feed(piece)
                    emit("think", t_new)
                    emit("text", a_new)
                for tc in (msg.get("tool_calls") or []):
                    fn = tc.get("function") or {}
                    args = fn.get("arguments")
                    if isinstance(args, str):
                        try:
                            args = json.loads(args) if args.strip() else {}
                        except ValueError:
                            args = {"_raw_arguments": args}
                    if fn.get("name"):
                        tool_calls.append(ToolCall(
                            name=fn["name"], args=args or {},
                            id=tc.get("id") or ("call_" + uuid.uuid4().hex[:12]),
                        ))
                if obj.get("done"):
                    final = obj
                    break
        except (requests.RequestException, AttributeError, ValueError, OSError):
            # A cancel closes the socket under iter_lines -> some read error.
            if not self._cancelled(cancel):
                raise
        finally:
            done.set()
            try:
                resp.close()
            except Exception:  # noqa: BLE001
                pass

        inline_think, answer = splitter.final()
        thinking = "".join(thinking_parts).strip() or inline_think
        return AssistantTurn(
            text=answer or None, tool_calls=tool_calls, thinking=thinking,
            usage=self._usage(final, t0, first_token),
        )

    def _usage(self, final: dict, t0: float, first_token) -> dict | None:
        if not final:
            return None
        ns = 1e9
        out_tok = int(final.get("eval_count") or 0)
        eval_s = (final.get("eval_duration") or 0) / ns
        return {
            "model": self.model,
            "prompt_tokens": int(final.get("prompt_eval_count") or 0),
            "cached_tokens": int(final.get("prompt_eval_cached_count") or 0),
            "output_tokens": out_tok,
            "tok_per_s": round(out_tok / eval_s, 1) if eval_s > 0 else None,
            "load_s": round((final.get("load_duration") or 0) / ns, 2),
            "prompt_s": round((final.get("prompt_eval_duration") or 0) / ns, 2),
            "ttft_s": round(first_token - t0, 2) if first_token else None,
            "total_s": round((final.get("total_duration") or 0) / ns, 2),
            "num_ctx": self.num_ctx,
            "done_reason": final.get("done_reason"),
        }
