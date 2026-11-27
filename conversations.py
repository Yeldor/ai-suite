"""Conversation persistence: separate chat threads, each with its own history.

A Conversation bundles the provider-agnostic message history plus its settings
(model, permission mode, reasoning depth) and a title. ConversationStore saves
each thread as one JSON file under a directory, so threads survive app restarts.

Messages are core.types.Message (with ToolCall). We (de)serialize them by hand
because they carry an enum Role, nested ToolCalls, and dict-or-str content.

Nothing here imports a provider SDK — only core.types, config, and stdlib.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import shutil
import time
import uuid
from dataclasses import dataclass, field
from typing import Optional

import config  # noqa: F401  (kept so CONVERSATIONS_DIR can key off project layout)
from core.types import Message, Role, ToolCall

CONVERSATIONS_DIR = os.path.abspath(
    os.environ.get(
        "CONVERSATIONS_DIR",
        os.path.join(os.path.dirname(__file__), "conversations"),
    )
)


# --- Message <-> dict -------------------------------------------------------
def _toolcall_to_dict(tc: ToolCall) -> dict:
    return {"id": tc.id, "name": tc.name, "args": tc.args}


def _toolcall_from_dict(d: dict) -> ToolCall:
    return ToolCall(
        name=d.get("name", ""),
        args=d.get("args") or {},
        id=d.get("id") or ("call_" + uuid.uuid4().hex[:12]),
    )


def message_to_dict(m: Message) -> dict:
    d = {
        "role": m.role.value,
        "content": m.content,
        "tool_calls": [_toolcall_to_dict(tc) for tc in (m.tool_calls or [])],
        "tool_call_id": m.tool_call_id,
        "name": m.name,
    }
    # Attachments (only on user turns that had some). `images` stay base64 here;
    # ConversationStore.save moves them into files next to the thread.
    if getattr(m, "images", None):
        d["images"] = list(m.images)
    if getattr(m, "attachments", None):
        d["attachments"] = list(m.attachments)
    if getattr(m, "shown", None) is not None:
        d["shown"] = m.shown
    return d


def message_from_dict(d: dict) -> Message:
    return Message(
        role=Role(d["role"]),
        content=d.get("content", ""),
        tool_calls=[_toolcall_from_dict(t) for t in (d.get("tool_calls") or [])],
        tool_call_id=d.get("tool_call_id"),
        name=d.get("name"),
        images=[i for i in (d.get("images") or []) if isinstance(i, str)],
        attachments=[a for a in (d.get("attachments") or []) if isinstance(a, dict)],
        shown=d.get("shown"),
    )


def auto_title(text: str, limit: int = 42) -> str:
    """Derive a thread title from the first user message."""
    t = " ".join((text or "").split())
    if not t:
        return "New chat"
    return t if len(t) <= limit else t[: limit - 1].rstrip() + "…"


# --- Conversation -----------------------------------------------------------
@dataclass
class Conversation:
    id: str
    title: str = "New chat"
    model: Optional[str] = None
    mode: str = "approve"
    reasoning_depth: Optional[str] = None   # the effort level (low..max); legacy fast/balanced/deep
    messages: list = field(default_factory=list)  # list[Message]
    usage: dict = field(default_factory=dict)     # running token totals for the token meter
    created_at: float = 0.0
    updated_at: float = 0.0

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "title": self.title,
            "model": self.model,
            "mode": self.mode,
            "reasoning_depth": self.reasoning_depth,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "usage": self.usage,
            "messages": [message_to_dict(m) for m in self.messages],
        }

    @classmethod
    def from_dict(cls, d: dict) -> "Conversation":
        c = cls(
            id=d["id"],
            title=d.get("title", "New chat"),
            model=d.get("model"),
            mode=d.get("mode", "approve"),
            reasoning_depth=d.get("reasoning_depth"),
            created_at=d.get("created_at", 0.0),
            updated_at=d.get("updated_at", 0.0),
        )
        c.messages = [message_from_dict(m) for m in (d.get("messages") or [])]
        c.usage = d.get("usage") if isinstance(d.get("usage"), dict) else {}
        return c


def _now() -> float:
    return time.time()


class ConversationStore:
    """Directory-backed store of Conversation JSON files (one file per thread)."""

    def __init__(self, directory: str = None):
        self.dir = os.path.abspath(directory or CONVERSATIONS_DIR)
        os.makedirs(self.dir, exist_ok=True)

    def _path(self, conv_id: str) -> str:
        # conv_id is our own uuid hex; still sanitize to keep it a bare filename.
        safe = "".join(ch for ch in str(conv_id) if ch.isalnum() or ch in "-_")
        if not safe:
            raise ValueError(f"invalid conversation id {conv_id!r}")
        return os.path.join(self.dir, safe + ".json")

    def _files_dir(self, conv_id: str) -> str:
        """Pictures attached in a thread live here, one file each (named by their
        hash), so the thread's JSON stays small and the sidebar listing stays fast."""
        return os.path.join(self.dir, "files", os.path.basename(self._path(conv_id))[:-5])

    def _images_out(self, conv_id: str, d: dict) -> None:
        """Before writing: base64 pictures -> files; the JSON keeps "file:<name>"."""
        refs = []
        for b64 in d.get("images") or []:
            if b64.startswith("file:"):
                refs.append(b64)
                continue
            try:
                raw = base64.b64decode(b64)
            except Exception:  # noqa: BLE001
                continue
            ext = "png" if raw.startswith(b"\x89PNG") else "jpg"
            name = hashlib.sha1(raw).hexdigest()[:20] + "." + ext
            folder = self._files_dir(conv_id)
            path = os.path.join(folder, name)
            if not os.path.isfile(path):
                os.makedirs(folder, exist_ok=True)
                with open(path, "wb") as f:
                    f.write(raw)
            refs.append("file:" + name)
        d["images"] = refs

    def _images_in(self, conv_id: str, d: dict) -> None:
        """After reading: "file:<name>" -> base64 again (a missing file is dropped)."""
        out = []
        for ref in d.get("images") or []:
            if not isinstance(ref, str):
                continue
            if not ref.startswith("file:"):
                out.append(ref)
                continue
            path = os.path.join(self._files_dir(conv_id), os.path.basename(ref[5:]))
            try:
                with open(path, "rb") as f:
                    out.append(base64.b64encode(f.read()).decode("ascii"))
            except OSError:
                continue
        d["images"] = out

    def new(self, title: str = "New chat", model=None, mode="approve",
            reasoning_depth=None) -> Conversation:
        c = Conversation(
            id=uuid.uuid4().hex[:12], title=title, model=model, mode=mode,
            reasoning_depth=reasoning_depth, created_at=_now(), updated_at=_now(),
        )
        self.save(c)
        return c

    def save(self, conv: Conversation) -> None:
        conv.updated_at = _now()
        path = self._path(conv.id)
        tmp = path + ".tmp"
        data = conv.to_dict()
        for md in data.get("messages") or []:
            if md.get("images"):
                self._images_out(conv.id, md)
        with open(tmp, "w", encoding="utf-8") as f:
            # default=str so any stray non-JSON value in a tool result degrades to
            # a string rather than raising and losing the whole thread.
            json.dump(data, f, ensure_ascii=False, indent=2, default=str)
        os.replace(tmp, path)  # atomic on the same volume

    def load(self, conv_id: str) -> Optional[Conversation]:
        path = self._path(conv_id)
        if not os.path.isfile(path):
            return None
        # A file can be corrupt, truncated, a valid-but-non-object JSON, or an
        # object missing required keys (e.g. hand-edited or half-written). None
        # of those may throw through the js_api bridge and turn a click into an
        # unhandled exception -- degrade to 'not found' like a missing file.
        try:
            with open(path, encoding="utf-8") as f:
                d = json.load(f)
            if not isinstance(d, dict):
                return None
            for md in d.get("messages") or []:
                if isinstance(md, dict) and md.get("images"):
                    self._images_in(conv_id, md)
            return Conversation.from_dict(d)
        except (ValueError, OSError, KeyError, TypeError):
            return None

    def delete(self, conv_id: str) -> bool:
        path = self._path(conv_id)
        shutil.rmtree(self._files_dir(conv_id), ignore_errors=True)   # its pictures
        if os.path.isfile(path):
            os.remove(path)
            return True
        return False

    def rename(self, conv_id: str, title: str) -> bool:
        c = self.load(conv_id)
        if not c:
            return False
        c.title = title
        self.save(c)
        return True

    def list(self) -> list[dict]:
        """Lightweight index for the sidebar (no message bodies), newest first."""
        out = []
        for fn in os.listdir(self.dir):
            if not fn.endswith(".json"):
                continue
            try:
                with open(os.path.join(self.dir, fn), encoding="utf-8") as f:
                    d = json.load(f)
                # A file that is VALID JSON but not an object (null, [], "x", 42)
                # would pass json.load yet make the d.get(...) calls below raise
                # AttributeError -- which, uncaught, previously took down the
                # ENTIRE listing. Treat any non-dict payload as a corrupt file
                # and skip it, same as a parse error.
                if not isinstance(d, dict):
                    continue
                entry = {
                    "id": d.get("id"),
                    "title": d.get("title", "Untitled"),
                    "updated_at": d.get("updated_at", 0.0),
                    "model": d.get("model"),
                    "message_count": len(d.get("messages") or []),
                }
            except (ValueError, OSError, AttributeError, TypeError):
                continue  # skip a corrupt/partial file rather than crash the list
            out.append(entry)
        out.sort(key=lambda x: x.get("updated_at", 0.0), reverse=True)
        return out
