"""Engine configuration. Secrets come from ENV ONLY (never hardcode keys or
passphrases). Non-secret defaults can be overridden by environment variables."""
from __future__ import annotations

import os

# Load a local .env (if present) so vars don't have to be re-exported each shell.
# Non-fatal if python-dotenv isn't installed.
try:
    from dotenv import load_dotenv
    load_dotenv()
except Exception:
    pass

# --- Models ---------------------------------------------------------------
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-2.0-flash")
OLLAMA_MODEL = os.environ.get("OLLAMA_MODEL", "qwen3")

# Ollama OpenAI-compatible endpoint. Default: the auto SSH tunnel's local end
# (TUNNEL_LOCAL_PORT below, 11435), so requests go where the tunnel listens; for
# the Mac Studio on the LAN set OLLAMA_HOST_URL=http://mac-studio.local:11434/v1.
# Must include the /v1 suffix.
OLLAMA_HOST_URL = os.environ.get(
    "OLLAMA_HOST_URL", f"http://localhost:{int(os.environ.get('TUNNEL_LOCAL_PORT', '11435'))}/v1")
# The chat context window (tokens) on the Mac and on big graphics cards. A smaller chat card
# gets less (8 GB or less: 8192, 12 GB or less: 16384; see host_link.chat_ctx).
OLLAMA_NUM_CTX = int(os.environ.get("OLLAMA_NUM_CTX", "32768"))

# --- Filesystem sandbox ---------------------------------------------------
# All file tools are confined to this root. Paths outside it are rejected.
ALLOWED_FS_ROOT = os.path.abspath(
    os.environ.get("ALLOWED_FS_ROOT", os.path.join(os.path.dirname(__file__), "workspace"))
)

# Local dir where remote files are SFTP-downloaded before edits, and where
# edit_file .bak files live (edit_file backs up in place next to the file).
BACKUP_DIR = os.path.abspath(
    os.environ.get("BACKUP_DIR", os.path.join(os.path.dirname(__file__), "backups"))
)

# --- Loop tuning ----------------------------------------------------------
DEFAULT_MODE = os.environ.get("DEFAULT_MODE", "approve")  # plan | approve | bypass
MAX_STEPS = int(os.environ.get("MAX_STEPS", "20"))
STALL_REPEATS = int(os.environ.get("STALL_REPEATS", "3"))
SHELL_TIMEOUT = int(os.environ.get("SHELL_TIMEOUT", "60"))
SSH_TIMEOUT = int(os.environ.get("SSH_TIMEOUT", "60"))

# --- Auto SSH tunnel (GUI) ------------------------------------------------
# When on, the desktop app opens an SSH tunnel to the Mac's Ollama on launch
# (so you don't run a second `ssh -L ...` window) and closes it on exit. Needs
# passwordless key auth via the mac-studio host in SSH_HOSTS (MAC_SSH_* env).
AUTO_TUNNEL = os.environ.get("AUTO_TUNNEL", "1").strip().lower() not in ("0", "false", "no", "off")
# 11435 by default: 11434 is where a Windows PC's own Ollama app listens, and a tunnel there
# would make this computer's Ollama look like the Mac's.
TUNNEL_LOCAL_PORT = int(os.environ.get("TUNNEL_LOCAL_PORT", "11435"))
# Which host Bootleg Claude chats on is chosen in the app ("Running on" switcher, shared with
# the AI Suite hub through nodes.json); see host_link.py. OLLAMA_HOST_URL above is only used
# when the AI Suite's host files are missing.

# --- SSH hosts (alias -> connection info). Secrets (passphrase) via env. ---
# host/user/key_path/known_hosts are read from env so nothing sensitive is
# committed. Add more aliases as needed.
SSH_HOSTS = {
    "prod": {
        "host": os.environ.get("PROD_SSH_HOST", ""),           # e.g. prod.example.com
        "user": os.environ.get("PROD_SSH_USER", "deploy"),
        "port": int(os.environ.get("PROD_SSH_PORT", "22")),
        "key_path": os.environ.get("PROD_SSH_KEY", "~/.ssh/id_ed25519"),
        "known_hosts": os.environ.get("PROD_KNOWN_HOSTS", "~/.ssh/known_hosts"),
    },
    "mac-studio": {
        "host": os.environ.get("MAC_SSH_HOST", ""),            # e.g. mac-studio.local
        "user": os.environ.get("MAC_SSH_USER", ""),
        "port": int(os.environ.get("MAC_SSH_PORT", "22")),
        "key_path": os.environ.get("MAC_SSH_KEY", "~/.ssh/id_ed25519"),
        "known_hosts": os.environ.get("MAC_KNOWN_HOSTS", "~/.ssh/known_hosts"),
    },
}

# --- Hard denylist (regex, case-insensitive) ------------------------------
# Commands matching ANY pattern are REFUSED in every mode, on local shell and
# over ssh. Matched against both the raw command and a dequoted/normalized form
# (see core.safety.is_forbidden), so trivial quoting is caught. This is a speed
# bump for obvious catastrophes, NOT a security boundary -- a regex denylist over
# shell strings cannot be made unbypassable. Run the agent as a least-privilege
# user in a disposable/containerized environment; that is the real boundary.
DENYLIST = [
    r"\brm\s+-[a-z]*r[a-z]*f[a-z]*\b",            # rm -rf / -rfv (combined flag)
    r"\brm\s+-[a-z]*f[a-z]*r[a-z]*\b",            # rm -fr (combined flag)
    # rm with recursive AND force as SEPARATE flags, in any order (rm -r -f,
    # rm -f -r, rm --recursive --force, rm -r --force, ...).
    r"\brm\b(?=(?:\s+-{1,2}[a-z-]*\b)*\s+-{1,2}[a-z]*r)(?=(?:\s+-{1,2}[a-z-]*\b)*\s+-{1,2}[a-z]*f)",
    r"\brm\s+--recursive\b.*--force\b",
    r"\brm\s+--force\b.*--recursive\b",
    r"\brm\s+-[a-z]*r[a-z]*\s+(/|~|\*)\s*$",      # rm -r / , rm -r ~ , rm -r *
    r"\bmkfs(\.\w+)?\b",                           # make filesystem
    r"\bdd\b\s+.*\bof=",                           # dd of=... (disk overwrite)
    r"\bwipefs\b", r"\bshred\b", r"\bblkdiscard\b",
    r"\b(fdisk|parted|diskpart|gparted)\b",
    r"\bformat\b\s+[a-z]:",                        # windows format C:
    r"\b(shutdown|reboot|halt|poweroff|init\s+0|init\s+6)\b",
    r":\s*\(\s*\)\s*\{.*\}\s*;?\s*:",             # fork bomb :(){ ... };:
    r">\s*/dev/sd[a-z]", r">\s*/dev/disk", r">\s*/dev/nvme",
    r"\bchmod\s+-R\s+0*\s+/\s*$",                  # chmod -R 000 /
    r"\bchown\s+-R\b.*\s+/\s*$",
    r"\bmv\b\s+/\S*\s+/dev/null",
    r"\b(Remove-Item)\b.*-Recurse.*-Force",       # PowerShell rm -rf equivalent
    r"\bFormat-Volume\b",
    r"\bcurl\b.*\|\s*(sudo\s+)?(sh|bash)\b",       # curl | sh
    r"\bwget\b.*\|\s*(sudo\s+)?(sh|bash)\b",        # wget | sh
    # Any pipe-to-shell (fetch-and-exec, decoded payloads, etc.). Almost never
    # legitimate for an agent and a common denylist-evasion vector.
    r"\|\s*(sudo\s+)?(sh|bash|zsh|dash|ksh)\b",
    r"\bbase64\b\s+(-d|-D|--decode)\b.*\|",         # base64 -d ... | (decode & exec)
    r"\|\s*base64\b\s+(-d|-D|--decode)\b",
]
