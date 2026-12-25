"""osbits: the few things the AI Suite and Chat-Bot do differently on Windows, macOS and Linux.

Everything here is standard library only and never raises: on a system where a feature has no
equivalent it quietly does nothing (the caller already has a fallback - the page's own chime, the
log file). On Windows each helper behaves exactly as the code it replaced.

  app_data_dir()            where logs and per-user state go:
                              Windows  %LOCALAPPDATA%\\AI Suite
                              macOS    ~/Library/Application Support/AI Suite
                              Linux    $XDG_DATA_HOME/AI Suite (~/.local/share/AI Suite)
  claim_single(name)        True when this process is now the only one holding `name` (a named
                            mutex on Windows, a locked file elsewhere); held until the process ends
                            or release_single(name).
  running(name)             is another process holding `name` right now?
  tell(title, text)         a short notice for a person when there is no window yet ("already open")
  system_sound()            the system's own notification sound, without waiting for it
  venv_python(app_dir, windowed)   the app's own Python (.venv), or this one
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys

APP_NAME = "AI Suite"                 # the folder for all of its programs
OLD_APP_NAME = "BootlegClaude"        # what that folder was called before 2026-12-24: moved over once
CHAT_SINGLE = "Local\\ChatBotSingleInstance"      # Chat-Bot is open (claim_single / running)
IS_WIN = os.name == "nt"
IS_MAC = sys.platform == "darwin"

_held = {}                            # name -> the open handle / file that holds it


def app_data_dir(create: bool = True) -> str:
    """This person's folder for the apps' logs and state (see the module docstring)."""
    home = os.path.expanduser("~")
    if IS_WIN:
        base = os.environ.get("LOCALAPPDATA") or os.path.join(home, "AppData", "Local")
    elif IS_MAC:
        base = os.path.join(home, "Library", "Application Support")
    else:
        base = os.environ.get("XDG_DATA_HOME") or os.path.join(home, ".local", "share")
    d, old = os.path.join(base, APP_NAME), os.path.join(base, OLD_APP_NAME)
    if not os.path.isdir(d) and os.path.isdir(old):
        try:
            os.rename(old, d)
        except OSError:                        # (a log in it is open: the next start moves it)
            if not os.path.isdir(d):
                return old
    if create:
        try:
            os.makedirs(d, exist_ok=True)
        except OSError:
            pass
    return d


def _lock_path(name: str) -> str:
    safe = "".join(ch if ch.isalnum() or ch in "-_." else "_" for ch in name.split("\\")[-1])
    return os.path.join(app_data_dir(), safe + ".lock")


def claim_single(name: str) -> bool:
    """Become the one process holding `name` ("Local\\AISuiteSingleInstance"). False when another
    process already holds it. When it can't be told (an odd file system), True: never block a start."""
    if name in _held:
        return True
    if IS_WIN:
        try:
            import ctypes
            k = ctypes.windll.kernel32
            h = k.CreateMutexW(None, False, name)
            already = k.GetLastError() == 183          # ERROR_ALREADY_EXISTS
            if already:
                if h:
                    k.CloseHandle(h)
                return False
            _held[name] = h
            return True
        except Exception:  # noqa: BLE001
            return True
    try:
        import fcntl
        fh = open(_lock_path(name), "a+")
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            fh.close()
            return False
        _held[name] = fh
        return True
    except Exception:  # noqa: BLE001
        return True


def release_single(name: str) -> None:
    """Let go of `name` (the app is closing: it may be opened again at once)."""
    h = _held.pop(name, None)
    if h is None:
        return
    try:
        if IS_WIN:
            import ctypes
            ctypes.windll.kernel32.CloseHandle(h)
        else:
            import fcntl
            fcntl.flock(h.fileno(), fcntl.LOCK_UN)
            h.close()
    except Exception:  # noqa: BLE001
        pass


def running(name: str) -> bool:
    """Is another process holding `name` (that app is open)? False when it can't be told."""
    if name in _held:
        return False                                  # (that's this process)
    if IS_WIN:
        try:
            import ctypes
            h = ctypes.windll.kernel32.OpenMutexW(0x00100000, False, name)   # SYNCHRONIZE
            if h:
                ctypes.windll.kernel32.CloseHandle(h)
                return True
        except Exception:  # noqa: BLE001
            pass
        return False
    path = _lock_path(name)
    if not os.path.isfile(path):
        return False
    try:
        import fcntl
        with open(path, "a+") as fh:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                return True
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    except Exception:  # noqa: BLE001
        pass
    return False


def where_windows_are() -> str:
    """Where a person finds an open app's window, in their system's words."""
    return "your taskbar" if IS_WIN else "the Dock" if IS_MAC else "your open windows"


def tell(title: str, text: str) -> None:
    """A short notice when the app has no window to show it in (it is already open, it couldn't
    start). Windows: a message box. macOS: a notification. Linux: notify-send when there is one.
    Always also on stderr (a terminal launch shows it)."""
    try:
        sys.stderr.write(f"{title}: {text}\n")
    except Exception:  # noqa: BLE001
        pass
    try:
        if IS_WIN:
            import ctypes
            ctypes.windll.user32.MessageBoxW(0, text[:1800], title, 0x40)
        elif IS_MAC and shutil.which("osascript"):
            def q(s):
                return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'
            subprocess.run(["osascript", "-e", f"display notification {q(text[:400])} with title {q(title)}"],
                           timeout=10, capture_output=True)
        elif shutil.which("notify-send"):
            subprocess.run(["notify-send", title, text[:400]], timeout=10, capture_output=True)
    except Exception:  # noqa: BLE001
        pass


_SOUNDS_LINUX = ("/usr/share/sounds/freedesktop/stereo/message-new-instant.oga",
                 "/usr/share/sounds/freedesktop/stereo/message.oga",
                 "/usr/share/sounds/freedesktop/stereo/complete.oga")


def system_sound() -> None:
    """The system's own notification sound (the page's chime couldn't play). Never waits."""
    try:
        if IS_WIN:
            import winsound
            winsound.MessageBeep(0x40)               # MB_ICONASTERISK; asynchronous
            return
        if IS_MAC:
            snd = "/System/Library/Sounds/Glass.aiff"
            if shutil.which("afplay") and os.path.isfile(snd):
                subprocess.Popen(["afplay", snd], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL)
            return
        if shutil.which("canberra-gtk-play"):
            subprocess.Popen(["canberra-gtk-play", "-i", "message-new-instant"], stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return
        player = shutil.which("paplay") or shutil.which("pw-play")
        snd = next((s for s in _SOUNDS_LINUX if os.path.isfile(s)), None)
        if player and snd:
            subprocess.Popen([player, snd], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL)
    except Exception:  # noqa: BLE001
        pass


def open_folder(path: str) -> bool:
    """Show a folder in this computer's file manager (Explorer, Finder, the desktop's own) - only on a
    person's click. Never a file (that would run or open it). False when it couldn't."""
    try:
        if not os.path.isdir(path):
            return False
        if IS_WIN:
            os.startfile(path)                                    # noqa: S606 - a folder, checked above
        else:
            subprocess.Popen(["open" if IS_MAC else "xdg-open", path], stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        return True
    except Exception:  # noqa: BLE001
        return False


def venv_python(app_dir: str, windowed: bool = False) -> str:
    """The app's own Python in <app_dir>/.venv (pythonw on Windows when windowed: no console),
    else the Python running now."""
    if IS_WIN:
        names = (["pythonw.exe"] if windowed else []) + ["python.exe"]
        cands = [os.path.join(app_dir, ".venv", "Scripts", n) for n in names]
    else:
        cands = [os.path.join(app_dir, ".venv", "bin", n) for n in ("python3", "python")]
    for c in cands:
        if os.path.isfile(c):
            return c
    return sys.executable
