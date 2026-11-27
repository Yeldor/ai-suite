"""ssh_exec: run a command on a preconfigured remote host with VERIFIED host
keys (known_hosts + RejectPolicy, never AutoAddPolicy), key-based auth from
env/agent, shlex-safe composition, and an SFTP helper that downloads a remote
file to a local backups/ dir before it is edited.

paramiko is imported lazily so the rest of the engine runs without it installed.

Cancellation: execute() accepts an OPTIONAL `cancel` (a threading.Event). It is
threaded into the read loop, which already polls the channel; on cancel we close
the channel and return a {\"cancelled\": True} result. (The remote process keeps
running on the far host — SSH can't guarantee remote kill — but the local call
returns promptly so the GUI unblocks.)
"""
from __future__ import annotations

import os
import shlex
import time

import config
from core.safety import is_forbidden, ssh_sensitivity
from core.types import ToolSpec
from tools.base import Tool


class _SshCancelled(Exception):
    """Raised inside _run when the cancel Event fires so execute() can report it."""


def _cancelled(cancel) -> bool:
    try:
        return cancel is not None and cancel.is_set()
    except Exception:  # noqa: BLE001
        return False


def _require_paramiko():
    try:
        import paramiko  # noqa: F401
    except ImportError as e:  # pragma: no cover - env dependent
        raise RuntimeError(
            "paramiko is not installed; `pip install paramiko` to use ssh_exec"
        ) from e
    return paramiko


def _connect(alias: str):
    """Open a paramiko SSHClient to a configured alias with pinned host keys."""
    paramiko = _require_paramiko()
    hosts = config.SSH_HOSTS
    if alias not in hosts:
        raise KeyError(f"unknown host alias {alias!r}; known: {sorted(hosts)}")
    cfg = hosts[alias]
    host = cfg.get("host")
    user = cfg.get("user")
    key_path = cfg.get("key_path")
    known_hosts = cfg.get("known_hosts")
    if not host:
        raise ValueError(f"host alias {alias!r} has no host configured (set env)")

    client = paramiko.SSHClient()
    # Pin host keys. load_system_host_keys() is read-only; load_host_keys() adds
    # an explicit vetted file. Keep the SECURE default RejectPolicy -> unknown or
    # mismatched keys raise instead of silently trusting a possible MITM.
    client.load_system_host_keys()
    if known_hosts and os.path.isfile(os.path.expanduser(known_hosts)):
        client.load_host_keys(os.path.expanduser(known_hosts))
    client.set_missing_host_key_policy(paramiko.RejectPolicy())

    pkey = None
    if key_path:
        kp = os.path.expanduser(key_path)
        passphrase = os.environ.get("SSH_KEY_PASSPHRASE") or None
        # Try common key types; prefer Ed25519.
        last_err = None
        for loader in (paramiko.Ed25519Key, paramiko.RSAKey, paramiko.ECDSAKey):
            try:
                pkey = loader.from_private_key_file(kp, password=passphrase)
                break
            except Exception as e:  # noqa: BLE001 - try next key type
                last_err = e
        if pkey is None and not os.path.isfile(kp):
            raise FileNotFoundError(f"key_path not found: {kp}")
        if pkey is None:
            raise ValueError(f"could not load private key {kp}: {last_err}")

    client.connect(
        hostname=host,
        port=int(cfg.get("port", 22)),
        username=user,
        pkey=pkey,
        allow_agent=True,          # fall back to ssh-agent so passphrase can stay out of process
        look_for_keys=(pkey is None),
        timeout=config.SSH_TIMEOUT,
    )
    return client


_SSH_OUTPUT_CAP = 20_000  # chars kept per stream (drained-and-discarded beyond)


def _run(client, command: str, cancel=None):
    """Run a command, INTERLEAVING reads of stdout and stderr so a remote
    process that writes a lot to BOTH streams cannot deadlock (paramiko #1778):
    the client must keep draining both channels or the remote blocks writing one
    while we block reading the other. Output beyond the cap is still received
    (to unblock the remote) but discarded, bounding memory. A wall-clock
    deadline plus the channel timeout guarantee termination. If `cancel` fires we
    close the channel and raise _SshCancelled so the call returns promptly."""
    chan = client.get_transport().open_session(timeout=config.SSH_TIMEOUT)
    chan.settimeout(config.SSH_TIMEOUT)
    chan.exec_command(command)

    out_parts: list[str] = []
    err_parts: list[str] = []
    out_len = 0
    err_len = 0
    deadline = time.time() + config.SSH_TIMEOUT

    def _accum(data: bytes, parts: list, length: int) -> int:
        if not data:
            return length
        if length < _SSH_OUTPUT_CAP:
            s = data.decode("utf-8", "replace")
            room = _SSH_OUTPUT_CAP - length
            parts.append(s[:room])
            length += len(s)
        return length  # keep counting so we know how much was discarded

    while True:
        # KILL IN-FLIGHT: a stop request abandons the remote command locally.
        if _cancelled(cancel):
            try:
                chan.close()
            except Exception:  # noqa: BLE001
                pass
            raise _SshCancelled()
        progressed = False
        while chan.recv_ready():
            out_len = _accum(chan.recv(32768), out_parts, out_len)
            progressed = True
        while chan.recv_stderr_ready():
            err_len = _accum(chan.recv_stderr(32768), err_parts, err_len)
            progressed = True
        if (chan.exit_status_ready()
                and not chan.recv_ready()
                and not chan.recv_stderr_ready()):
            break
        if time.time() > deadline:
            raise TimeoutError(f"ssh command exceeded {config.SSH_TIMEOUT}s")
        if not progressed:
            time.sleep(0.05)

    out = "".join(out_parts)
    err = "".join(err_parts)
    if out_len > _SSH_OUTPUT_CAP:
        out += f"\n...[truncated {out_len - _SSH_OUTPUT_CAP} chars]"
    if err_len > _SSH_OUTPUT_CAP:
        err += f"\n...[truncated {err_len - _SSH_OUTPUT_CAP} chars]"
    code = chan.recv_exit_status()
    return code, out, err


class SshExecTool(Tool):
    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name="ssh_exec",
            description=(
                "Run a command on a preconfigured remote host (by alias). Host "
                "keys are verified against known_hosts. Read-only commands run "
                "as 'safe'; mutating commands are 'sensitive' and gated. The "
                "hard denylist is always refused. Optionally back up a remote "
                "file via SFTP to the local backups dir before editing it; if "
                "that backup fails the command is NOT executed."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "host_alias": {
                        "type": "string",
                        "description": "Alias from the configured SSH_HOSTS map (e.g. 'prod', 'mac-studio').",
                    },
                    "command": {
                        "type": "string",
                        "description": "The command to run remotely.",
                    },
                    "backup_remote_path": {
                        "type": "string",
                        "description": "Optional: SFTP-download this remote file to the local backups/ dir before running the command. If the download fails, the command is aborted.",
                    },
                },
                "required": ["host_alias", "command"],
            },
        )

    def classify(self, args: dict) -> str:
        return ssh_sensitivity(str(args.get("command", "")))

    def execute(self, args: dict, cancel=None) -> dict:
        alias = str(args.get("host_alias", "")).strip()
        command = str(args.get("command", "")).strip()
        if not command:
            return {"error": "no command provided"}
        if is_forbidden(command):
            return {"refused": True, "reason": "command matches the hard denylist", "command": command}
        if _cancelled(cancel):
            return {"cancelled": True, "reason": "run cancelled before execution", "command": command}
        try:
            client = _connect(alias)
        except Exception as e:  # noqa: BLE001
            return {"error": f"connect failed: {type(e).__name__}: {e}", "host_alias": alias}
        try:
            result: dict = {"host_alias": alias, "command": command}
            backup_path = args.get("backup_remote_path")
            if backup_path:
                # The caller asked for a pre-command backup. If it fails we must
                # NOT run the (possibly destructive) command -- otherwise an edit
                # could overwrite/delete a remote file whose backup never
                # succeeded. Abort and report instead.
                try:
                    result["backup"] = self._sftp_backup(client, str(backup_path))
                except Exception as e:  # noqa: BLE001
                    result["backup_error"] = f"{type(e).__name__}: {e}"
                    result["error"] = (
                        "aborted: pre-command backup failed; command NOT executed"
                    )
                    result["executed"] = False
                    return result
            code, out, err = _run(client, command, cancel=cancel)
            result.update({"exit_code": code, "stdout": out, "stderr": err, "executed": True})
            return result
        except _SshCancelled:
            return {
                "cancelled": True,
                "reason": "run cancelled by user; local channel closed",
                "host_alias": alias,
                "command": command,
                "executed": True,
            }
        except Exception as e:  # noqa: BLE001
            return {"error": f"{type(e).__name__}: {e}", "host_alias": alias, "command": command}
        finally:
            try:
                client.close()
            except Exception:  # noqa: BLE001
                pass

    @staticmethod
    def _sftp_backup(client, remote_path: str) -> str:
        os.makedirs(config.BACKUP_DIR, exist_ok=True)
        stamp = time.strftime("%Y%m%d-%H%M%S")
        local = os.path.join(config.BACKUP_DIR, os.path.basename(remote_path) + "." + stamp + ".bak")
        sftp = client.open_sftp()
        try:
            sftp.get(remote_path, local)
        finally:
            sftp.close()
        return local


# shlex is used to keep any caller that composes argv safe; ssh_exec here takes a
# ready command string, but expose the helper for callers/tests.
def safe_join(argv) -> str:
    return " ".join(shlex.quote(a) for a in argv)
