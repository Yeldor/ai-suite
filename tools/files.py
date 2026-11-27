"""Sandboxed file tools: read_file, list_dir (safe) and edit_file (sensitive).

Every path is resolved against the CURRENT sandbox root (workspace.get_root(),
which defaults to config.ALLOWED_FS_ROOT but is repointed at runtime by CODE
MODE / 'Open project folder', and pinned per-run so a mid-run switch can't
repoint an in-flight run). Absolute paths outside the root are rejected, '..'
traversal is rejected, and the FINAL real (symlink-resolved) path is re-checked
to be inside the real root. edit_file writes a .bak first.

Consistency: each execute() reads the root ONCE at the top and threads that same
root through both _resolve() and the relative-path formatting on return. This
avoids a latent bug where re-reading the mutable root twice per call could make
os.path.relpath raise (e.g. the root changed to a different Windows drive between
resolve and return) — the whole tool call is now computed against one root.
The traversal/symlink checks still enforce containment WITHIN whatever root is
active, so widening the root never weakens the sandbox WITHIN that root."""
from __future__ import annotations

import os
import shutil
import time

import workspace
from core.types import ToolSpec
from tools.base import SAFE, SENSITIVE, Tool


class SandboxError(Exception):
    pass


def _root() -> str:
    """The CURRENT sandbox root, read live from the workspace module (with the
    per-run thread pin applied)."""
    return os.path.realpath(workspace.get_root())


def _resolve(rel_path: str, root: str) -> str:
    """Resolve a user/model-supplied path inside `root` (captured once by the
    caller). Raises SandboxError for anything that escapes the root."""
    if rel_path is None:
        raise SandboxError("no path provided")
    p = str(rel_path).strip()
    if not p:
        raise SandboxError("empty path")
    # Reject explicit parent traversal in the raw input.
    if ".." in p.replace("\\", "/").split("/"):
        raise SandboxError(f"'..' traversal is not allowed: {rel_path!r}")
    # Absolute paths must already be inside the root.
    if os.path.isabs(p):
        candidate = os.path.normpath(p)
    else:
        candidate = os.path.normpath(os.path.join(root, p))
    # Resolve symlinks on whatever prefix exists, then re-check containment.
    real = os.path.realpath(candidate)
    root_prefix = root + os.sep
    if real != root and not real.startswith(root_prefix):
        raise SandboxError(
            f"path escapes sandbox root {root!r}: {rel_path!r} -> {real!r}"
        )
    return real


def _relpath(real: str, root: str) -> str:
    """Best-effort path relative to `root`; falls back to the absolute path if the
    two live on different mounts (Windows) so a report line can never crash."""
    try:
        return os.path.relpath(real, root)
    except ValueError:
        return real


class ReadFileTool(Tool):
    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name="read_file",
            description="Read a UTF-8 text file inside the sandbox root and return its contents.",
            parameters={
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Path relative to the sandbox root."}
                },
                "required": ["path"],
            },
        )

    def classify(self, args: dict) -> str:
        return SAFE

    def execute(self, args: dict) -> dict:
        root = _root()
        try:
            real = _resolve(args.get("path"), root)
        except SandboxError as e:
            return {"error": str(e)}
        if not os.path.isfile(real):
            return {"error": f"not a file: {args.get('path')!r}"}
        try:
            with open(real, "r", encoding="utf-8", errors="replace") as f:
                data = f.read()
        except Exception as e:  # noqa: BLE001
            return {"error": f"{type(e).__name__}: {e}"}
        if len(data) > 50_000:
            data = data[:50_000] + f"\n...[truncated {len(data) - 50_000} chars]"
        return {"path": _relpath(real, root), "content": data}


class ListDirTool(Tool):
    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name="list_dir",
            description="List the entries of a directory inside the sandbox root.",
            parameters={
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "Directory path relative to the sandbox root. Defaults to root.",
                    }
                },
                "required": [],
            },
        )

    def classify(self, args: dict) -> str:
        return SAFE

    def execute(self, args: dict) -> dict:
        root = _root()
        try:
            real = _resolve(args.get("path") or ".", root)
        except SandboxError as e:
            return {"error": str(e)}
        if not os.path.isdir(real):
            return {"error": f"not a directory: {args.get('path')!r}"}
        try:
            entries = []
            for name in sorted(os.listdir(real)):
                full = os.path.join(real, name)
                entries.append({"name": name, "is_dir": os.path.isdir(full)})
        except Exception as e:  # noqa: BLE001
            return {"error": f"{type(e).__name__}: {e}"}
        return {"path": _relpath(real, root), "entries": entries}


class EditFileTool(Tool):
    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name="edit_file",
            description=(
                "Overwrite (or create) a text file inside the sandbox root with "
                "the provided full contents. A timestamped .bak backup of any "
                "existing file is written first. This is a sensitive operation."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Path relative to the sandbox root."},
                    "content": {"type": "string", "description": "The full new file contents."},
                },
                "required": ["path", "content"],
            },
        )

    def classify(self, args: dict) -> str:
        return SENSITIVE

    def execute(self, args: dict) -> dict:
        root = _root()
        try:
            real = _resolve(args.get("path"), root)
        except SandboxError as e:
            return {"error": str(e)}
        content = args.get("content")
        if content is None:
            return {"error": "no content provided"}
        backup_path = None
        try:
            parent = os.path.dirname(real)
            if parent and not os.path.isdir(parent):
                os.makedirs(parent, exist_ok=True)
            if os.path.isfile(real):
                backup_path = real + "." + time.strftime("%Y%m%d-%H%M%S") + ".bak"
                shutil.copy2(real, backup_path)
            with open(real, "w", encoding="utf-8", newline="") as f:
                f.write(str(content))
        except Exception as e:  # noqa: BLE001
            return {"error": f"{type(e).__name__}: {e}"}
        return {
            "path": _relpath(real, root),
            "bytes_written": len(str(content).encode("utf-8")),
            "backup": _relpath(backup_path, root) if backup_path else None,
        }
