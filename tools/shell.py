"""run_shell: local command execution with a timeout, output capture, a hard
denylist (refused in every mode) and an allowlist-based sensitivity classifier.

Execution is launched via subprocess.Popen so a run can be KILLED in flight: when
the agent loop passes a `cancel` Event (a GUI \"Stop\" button), we poll it while
waiting and, on cancel, terminate() then kill() the whole process TREE (the shell
plus any children) and return a {\"cancelled\": True} result. The timeout, hard
denylist and output cap behave exactly as before; with cancel=None the path is
equivalent to the original subprocess.run(...)."""
from __future__ import annotations

import os
import signal
import subprocess
import time

import config
from core.safety import is_forbidden, shell_sensitivity
from core.types import ToolSpec
from tools.base import FORBIDDEN, Tool

_MAX_OUTPUT = 20_000  # chars per stream fed back to the model
_POLL_INTERVAL = 0.1  # seconds between cancel checks while a command runs


def _truncate(s: str) -> str:
    if len(s) > _MAX_OUTPUT:
        return s[:_MAX_OUTPUT] + f"\n...[truncated {len(s) - _MAX_OUTPUT} chars]"
    return s


def _cancelled(cancel) -> bool:
    try:
        return cancel is not None and cancel.is_set()
    except Exception:  # noqa: BLE001
        return False


def _popen(command: str) -> subprocess.Popen:
    kwargs = dict(shell=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    if os.name == "posix":
        # Own process group so we can signal the whole tree with killpg.
        kwargs["start_new_session"] = True
    return subprocess.Popen(command, **kwargs)


def _kill_tree(proc: subprocess.Popen) -> None:
    """terminate() then, after a short grace, kill() the process TREE. A bare
    proc.terminate() only signals the shell, leaving its children running, so we
    kill the whole tree: taskkill /T on Windows, the process group on POSIX."""
    if proc.poll() is not None:
        return
    # --- polite terminate ---
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/T", "/PID", str(proc.pid)],
                           capture_output=True, timeout=10)
        else:
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
            except Exception:  # noqa: BLE001 - group may be gone; fall back
                proc.terminate()
    except Exception:  # noqa: BLE001
        try:
            proc.terminate()
        except Exception:  # noqa: BLE001
            pass
    # --- grace, then hard kill ---
    try:
        proc.wait(timeout=3)
        return
    except Exception:  # noqa: BLE001 - still alive; escalate
        pass
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                           capture_output=True, timeout=10)
            proc.kill()
        else:
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            except Exception:  # noqa: BLE001
                proc.kill()
    except Exception:  # noqa: BLE001
        pass


def _drain(proc: subprocess.Popen):
    """Collect whatever output is buffered after the process has ended/been killed,
    never blocking for long."""
    try:
        out, err = proc.communicate(timeout=5)
    except Exception:  # noqa: BLE001
        out, err = "", ""
    return out or "", err or ""


class RunShellTool(Tool):
    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name="run_shell",
            description=(
                "Run a shell command on the LOCAL machine and return its exit "
                "code, stdout and stderr. Dangerous commands (rm -rf, mkfs, dd, "
                "shutdown, fork bombs, disk formatting, ...) are always refused. "
                "Only a strict read-only allowlist of commands runs as 'safe'; "
                "everything else (anything with shell metacharacters or an "
                "unrecognized verb) is 'sensitive' and requires human approval "
                "depending on the permission mode."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "command": {
                        "type": "string",
                        "description": "The exact command line to execute.",
                    }
                },
                "required": ["command"],
            },
        )

    def classify(self, args: dict) -> str:
        return shell_sensitivity(str(args.get("command", "")))

    def execute(self, args: dict, cancel=None) -> dict:
        command = str(args.get("command", "")).strip()
        if not command:
            return {"error": "no command provided", "exit_code": None}
        # Defense-in-depth: refuse hard-denylisted commands even if the loop
        # somehow dispatched us (e.g. a mis-set mode). Never runs a forbidden cmd.
        if is_forbidden(command):
            return {
                "refused": True,
                "reason": "command matches the hard denylist and is never executed",
                "command": command,
            }
        # Cancelled before we even launch: don't start the process.
        if _cancelled(cancel):
            return {"cancelled": True, "reason": "run cancelled before execution", "command": command}
        try:
            proc = _popen(command)
        except Exception as e:  # noqa: BLE001 - surface as feedback, never crash
            return {"error": f"{type(e).__name__}: {e}", "exit_code": None, "command": command}

        deadline = time.time() + config.SHELL_TIMEOUT
        while True:
            # KILL IN-FLIGHT: a stop request tears down the whole process tree.
            if _cancelled(cancel):
                _kill_tree(proc)
                out, err = _drain(proc)
                return {
                    "cancelled": True,
                    "reason": "run cancelled by user; process tree killed",
                    "exit_code": proc.returncode,
                    "stdout": _truncate(out),
                    "stderr": _truncate(err),
                    "command": command,
                }
            try:
                # communicate() with a short timeout doubles as our poll clock;
                # a TimeoutExpired just means the command is still running.
                out, err = proc.communicate(timeout=_POLL_INTERVAL)
                return {
                    "exit_code": proc.returncode,
                    "stdout": _truncate(out or ""),
                    "stderr": _truncate(err or ""),
                    "command": command,
                }
            except subprocess.TimeoutExpired:
                pass
            if time.time() > deadline:
                # Preserve the original timeout contract (same error shape), but
                # make sure the tree is actually dead.
                _kill_tree(proc)
                _drain(proc)
                return {
                    "error": f"timed out after {config.SHELL_TIMEOUT}s",
                    "exit_code": None,
                    "command": command,
                }


# Backwards-friendly export name.
_ = FORBIDDEN
