"""Runtime-settable workspace root for the sandboxed file tools.

Originally the file tools (read_file / edit_file / list_dir) were confined to the
IMPORT-TIME config.ALLOWED_FS_ROOT. CODE MODE needs to open an arbitrary project
folder as the working dir at RUNTIME, so the sandbox root now lives here as a
MUTABLE value:

  get_root()      -> the folder the file tools are currently confined to.
  set_root(path)  -> point them at a new project folder (must exist + be a dir).
  reset_root()    -> back to config.ALLOWED_FS_ROOT.

Per-run snapshot (pin) — the safety-critical part:
  pin_root() / unpin_root() capture the current root onto the CURRENT THREAD for
  the duration of an agent run. The file tools execute on that run's worker
  thread and read get_root(), which returns the thread pin when one is set. So a
  set_root() fired from the GUI js_api worker thread while a run is in flight
  updates the GLOBAL root but NOT the running thread's pinned snapshot — the
  in-flight run keeps resolving against the tree the model believes it is editing,
  and the switch takes effect on the NEXT run. This is belt-and-suspenders with
  the GUI also refusing to switch roots while a run holds the single-run lock.

IMPORTANT — none of this weakens the sandbox. tools/files.py re-derives the root
from get_root() on EVERY call and still rejects '..' traversal, absolute paths
outside the root, and symlink escapes — against whatever root is active. Widening
the root to a real project just moves the fence; containment WITHIN the fence is
unchanged. The one deliberate semantic: an operator choosing 'Open project
folder' is explicitly authorising file access to THAT tree.

Thread-safety: the global root is a single, atomic string swap guarded by a lock;
the pin is thread-local so each run has its own isolated snapshot.
"""
from __future__ import annotations

import os
import threading

import config

# Remember the opened project folder across restarts (Code Mode persistence).
WORKSPACE_FILE = os.path.abspath(
    os.environ.get("WORKSPACE_FILE",
                   os.path.join(os.path.dirname(__file__), "workspace_root.txt"))
)

_lock = threading.Lock()
_pins = threading.local()


def _default_root() -> str:
    return os.path.realpath(config.ALLOWED_FS_ROOT)


_root: str = _default_root()


def _global_root() -> str:
    """The process-wide root (ignores any thread pin)."""
    with _lock:
        return _root


def get_root() -> str:
    """The root the file tools should use RIGHT NOW. A per-run thread pin (if set)
    wins over the global root, so a mid-run global switch never repoints an
    in-flight run. Absolute, symlink-resolved."""
    pinned = getattr(_pins, "root", None)
    return pinned if pinned else _global_root()


def set_root(path: str, persist: bool = True) -> str:
    """Point the file-tool sandbox at `path` (GLOBAL; affects future runs, not a
    thread that has already pinned). Returns the resolved absolute root. Raises
    ValueError if the path is empty, missing, or not a directory (we never
    silently point the sandbox at a non-existent or file path). With persist=True
    the folder is remembered so it survives an app restart."""
    if path is None or not str(path).strip():
        raise ValueError("empty workspace path")
    real = os.path.realpath(os.path.expanduser(str(path).strip()))
    if not os.path.isdir(real):
        raise ValueError(f"not a directory: {path!r}")
    global _root
    with _lock:
        _root = real
    if persist:
        try:
            with open(WORKSPACE_FILE, "w", encoding="utf-8") as f:
                f.write(real)
        except OSError:
            pass
    return real


def reset_root() -> str:
    """Reset the GLOBAL sandbox root back to config.ALLOWED_FS_ROOT and forget the
    persisted project folder."""
    global _root
    with _lock:
        _root = _default_root()
        root = _root
    try:
        if os.path.isfile(WORKSPACE_FILE):
            os.remove(WORKSPACE_FILE)
    except OSError:
        pass
    return root


def restore() -> str:
    """Restore the last-opened project folder (if it still exists) so Code Mode
    persists across restarts instead of resetting to the default each launch.
    Returns the active root. Call once at startup."""
    try:
        with open(WORKSPACE_FILE, encoding="utf-8") as f:
            saved = f.read().strip()
    except (OSError, ValueError):
        saved = ""
    if saved and os.path.isdir(saved):
        global _root
        with _lock:
            _root = os.path.realpath(saved)
    return _global_root()


def pin_root(path: str | None = None) -> str:
    """Snapshot a root onto the CURRENT thread for the length of a run. With no
    argument it captures the current global root. Returns the pinned root. Call
    unpin_root() in a finally so the pin never leaks to a reused worker thread."""
    resolved = _global_root() if not (path and str(path).strip()) else os.path.realpath(
        os.path.expanduser(str(path).strip())
    )
    _pins.root = resolved
    return resolved


def unpin_root() -> None:
    """Drop the current thread's pin (fall back to the global root)."""
    _pins.root = None
