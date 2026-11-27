"""Auto SSH tunnel so the app reaches a remote Ollama over localhost — no second
terminal window.

Spawns `ssh -N -L <local>:<rhost>:<rport> user@host` as a managed background
process with NO console window, then waits until the forwarded port answers.
Requires PASSWORDLESS key auth: it runs ssh with BatchMode=yes, so a password-only
login fails FAST (rather than hanging on an unanswerable prompt) and start()
returns a clear "set up a key" message. The GUI starts this on launch and calls
stop() on close so no tunnel is left dangling.

On Windows the ssh process is also put in a job object that kills it when this
process ends, however it ends (crash, Task Manager), so a tunnel never outlives
the app that opened it. ssh's messages go to a temp file, never an undrained pipe:
a full pipe would freeze the tunnel after a few dozen refused connections.
"""
from __future__ import annotations

import os
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request


def _no_window_kwargs() -> dict:
    # CREATE_NO_WINDOW on Windows so spawning ssh doesn't flash a console.
    if os.name == "nt":
        return {"creationflags": 0x08000000}
    return {}


# --- Windows: tunnels die with this process ---------------------------------------
_job = None                      # None = not tried yet, 0 = unavailable, else the job handle
_job_lock = threading.Lock()
_k32 = None


def _kernel32():
    """Our own kernel32 handle, so argtypes set here never touch ctypes.windll's."""
    global _k32
    if _k32 is None:
        import ctypes
        from ctypes import wintypes
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        k.CreateJobObjectW.restype = wintypes.HANDLE
        k.CreateJobObjectW.argtypes = (ctypes.c_void_p, wintypes.LPCWSTR)
        k.SetInformationJobObject.restype = wintypes.BOOL
        k.SetInformationJobObject.argtypes = (wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD)
        k.AssignProcessToJobObject.restype = wintypes.BOOL
        k.AssignProcessToJobObject.argtypes = (wintypes.HANDLE, wintypes.HANDLE)
        k.CloseHandle.restype = wintypes.BOOL
        k.CloseHandle.argtypes = (wintypes.HANDLE,)
        _k32 = k
    return _k32


def _kill_on_exit_job():
    """A job object whose processes are killed when its last handle closes, i.e.
    when this process ends. Created once; None where unavailable."""
    global _job
    with _job_lock:
        if _job is not None:
            return _job or None
        _job = 0
        if os.name != "nt":
            return None
        try:
            import ctypes
            from ctypes import wintypes

            class _Basic(ctypes.Structure):          # JOBOBJECT_BASIC_LIMIT_INFORMATION
                _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64),
                            ("PerJobUserTimeLimit", ctypes.c_int64),
                            ("LimitFlags", wintypes.DWORD),
                            ("MinimumWorkingSetSize", ctypes.c_size_t),
                            ("MaximumWorkingSetSize", ctypes.c_size_t),
                            ("ActiveProcessLimit", wintypes.DWORD),
                            ("Affinity", ctypes.c_size_t),
                            ("PriorityClass", wintypes.DWORD),
                            ("SchedulingClass", wintypes.DWORD)]

            class _Io(ctypes.Structure):             # IO_COUNTERS
                _fields_ = [(n, ctypes.c_uint64) for n in (
                    "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
                    "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]

            class _Extended(ctypes.Structure):       # JOBOBJECT_EXTENDED_LIMIT_INFORMATION
                _fields_ = [("BasicLimitInformation", _Basic), ("IoInfo", _Io),
                            ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
                            ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t)]

            k = _kernel32()
            job = k.CreateJobObjectW(None, None)
            if not job:
                return None
            info = _Extended()
            info.BasicLimitInformation.LimitFlags = 0x2000      # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            if not k.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info)):
                k.CloseHandle(job)                              # 9 = JobObjectExtendedLimitInformation
                return None
            _job = job
            return job
        except Exception:  # noqa: BLE001 - best effort: the tunnel still works without it
            return None


def tie_to_this_process(proc) -> bool:
    """Make a child process die with this one (Windows; elsewhere a no-op). Only
    for helpers like tunnels — never for anything meant to outlive the app."""
    job = _kill_on_exit_job()
    if not job or proc is None:
        return False
    try:
        return bool(_kernel32().AssignProcessToJobObject(job, int(proc._handle)))
    except Exception:  # noqa: BLE001
        return False


class TunnelManager:
    def __init__(self, host, user, key_path=None, local_port=11434,
                 remote_host="localhost", remote_port=11434, health_path="/api/tags"):
        self.host = host
        self.user = user
        self.key_path = os.path.expanduser(key_path) if key_path else None
        self.local_port = int(local_port)
        self.remote_host = remote_host
        self.remote_port = int(remote_port)
        # What to GET on the forwarded port to know the far side answers
        # (Ollama: /api/tags, ComfyUI: /system_stats).
        self.health_path = health_path
        self.proc = None
        self._err = None                 # temp file holding ssh's messages

    def ollama_up(self, timeout: float = 1.5) -> bool:
        """True if the service answers on the local (forwarded) port."""
        url = f"http://localhost:{self.local_port}{self.health_path}"
        try:
            with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(url, timeout=timeout):
                return True
        except (urllib.error.URLError, OSError, ValueError):
            return False

    def _cmd(self) -> list:
        cmd = [
            "ssh", "-N", "-T",
            "-o", "BatchMode=yes",            # never prompt — needs a key
            "-o", "ExitOnForwardFailure=yes",
            # Errors only: every refused forwarded connection would otherwise log a line.
            "-o", "LogLevel=ERROR",
            "-o", "ServerAliveInterval=30",
            "-o", "ServerAliveCountMax=3",
            "-o", "StrictHostKeyChecking=accept-new",
            "-L", f"{self.local_port}:{self.remote_host}:{self.remote_port}",
        ]
        if self.key_path and os.path.isfile(self.key_path):
            cmd += ["-i", self.key_path]
        cmd.append(f"{self.user}@{self.host}" if self.user else self.host)
        return cmd

    def start(self, wait: float = 8.0):
        """Bring the tunnel up. Returns (ok: bool, message: str).
        No-op (ok=True) if Ollama is already reachable (e.g. a manual tunnel)."""
        if self.ollama_up():
            return True, "Ollama already reachable (no tunnel needed)"
        if not self.host:
            return False, "no Mac host configured (set MAC_SSH_HOST in .env)"
        if self.proc is not None:
            self.stop()                       # an earlier attempt that never answered
        try:
            self._err = tempfile.TemporaryFile()
        except OSError:
            self._err = None
        try:
            self.proc = subprocess.Popen(
                self._cmd(),
                stdout=subprocess.DEVNULL,
                # A file, not a pipe: nothing reads ssh's messages while the tunnel
                # runs, and a full pipe would block ssh (and the tunnel with it).
                stderr=self._err if self._err is not None else subprocess.DEVNULL,
                stdin=subprocess.DEVNULL,
                **_no_window_kwargs(),
            )
        except FileNotFoundError:
            self._close_err()
            return False, "ssh not found on PATH"
        except OSError as e:
            self._close_err()
            return False, f"couldn't start ssh: {e}"
        tie_to_this_process(self.proc)

        deadline = time.time() + wait
        while time.time() < deadline:
            if self.proc.poll() is not None:  # ssh exited early -> failure
                err = self._read_err()[-300:]
                self._close_err()
                hint = ""
                low = err.lower()
                if "permission denied" in low or "publickey" in low or "password" in low:
                    hint = "  Passwordless key auth failed — set up a key (see README/.env)."
                return False, f"tunnel failed: {err.strip() or 'ssh exited'}.{hint}"
            if self.ollama_up():
                return True, f"tunnel up (localhost:{self.local_port} -> {self.host})"
            time.sleep(0.4)
        return self.ollama_up(), f"tunnel slow to answer on :{self.local_port}"

    def stop(self) -> None:
        if self.proc and self.proc.poll() is None:
            try:
                self.proc.terminate()
                try:
                    self.proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    self.proc.kill()
            except Exception:  # noqa: BLE001
                pass
        self.proc = None
        self._close_err()

    def _read_err(self) -> str:
        f = self._err
        if f is None:
            return ""
        try:
            f.seek(0)
            return (f.read(64 * 1024) or b"").decode("utf-8", "replace")
        except Exception:  # noqa: BLE001
            return ""

    def _close_err(self) -> None:
        f, self._err = self._err, None
        if f is not None:
            try:
                f.close()
            except Exception:  # noqa: BLE001
                pass


def from_config(config) -> "TunnelManager | None":
    """Build a TunnelManager from config's mac-studio host, or None if unset."""
    mac = (config.SSH_HOSTS or {}).get("mac-studio", {})
    if not mac.get("host"):
        return None
    return TunnelManager(
        host=mac.get("host"),
        user=mac.get("user"),
        key_path=mac.get("key_path"),
        local_port=int(getattr(config, "TUNNEL_LOCAL_PORT", 11434)),
    )
