"""Shared command-safety heuristics used by the shell and ssh tools.

IMPORTANT: this is a heuristic classifier, NOT a sandbox. Regex denylists over
raw shell strings are fundamentally bypassable (quoting, indirection, base64,
command substitution), so the classifier here is ALLOWLIST-based: a command is
only labelled 'safe' (auto-run in APPROVE mode) when its leading verb is on a
strict read-only allowlist AND it contains no shell metacharacters. Everything
else defaults to 'sensitive' (human prompt) or 'forbidden'. This is
defense-in-depth on top of the loop's mode gating, NOT a security boundary:
still run the agent as a least-privilege user in a disposable/containerized
environment.
"""
from __future__ import annotations

import re

import config

_DENY = [re.compile(p, re.IGNORECASE) for p in config.DENYLIST]

# Shell metacharacters that enable quoting/indirection/chaining/redirection.
# ANY of these downgrades a command out of the 'safe' bucket, because they can
# hide a destructive verb from a leading-verb allowlist (e.g. r''m, $(echo rm),
# `rm`, a|b, a;b, a>b). Globs (*, ?) are intentionally excluded so benign reads
# like `ls *.log` stay safe.
_METACHAR = re.compile(r"""['\"$`|;&<>\\(){}\n\r]""")

# Read-only leading verbs. These base commands cannot mutate state, install,
# or perform network egress on their own. Verbs that CAN mutate with a flag but
# no metacharacter (find -delete, sed -i, awk, tee, dd, git, docker, systemctl,
# curl, wget, ...) are deliberately NOT here -> they classify 'sensitive'.
_READONLY_VERBS = {
    "cat", "ls", "dir", "pwd", "echo", "whoami", "id", "hostname", "uname",
    "uptime", "date", "df", "du", "free", "ps", "stat", "file", "head", "tail",
    "grep", "egrep", "fgrep", "wc", "sort", "uniq", "cut", "which", "type",
    "env", "printenv", "readlink", "getent", "lsblk", "lscpu", "tree",
    "md5sum", "sha256sum", "sha1sum", "basename", "dirname", "realpath",
}


def _dequote(text: str) -> str:
    """Collapse trivial quoting/escaping so the denylist sees the real verb.

    Removes single/double quotes, backticks and backslash escapes and collapses
    whitespace. This only makes matching MORE aggressive (the safe direction):
    `r''m -rf /`, `\"rm\" -rf /`, `rm\\ -rf /` all normalize toward `rm -rf /`.
    """
    if not text:
        return ""
    stripped = re.sub(r"""['\"`\\]""", "", text)
    return re.sub(r"\s+", " ", stripped).strip()


def is_forbidden(command: str) -> bool:
    """True if the command matches the hard denylist. Refused in EVERY mode.

    Checked against both the raw command and a dequoted/whitespace-normalized
    form so simple quoting/escaping evasions still trip the denylist. This is a
    speed bump, not a guarantee -- OS-level isolation is the real boundary.
    """
    text = command or ""
    normalized = _dequote(text)
    return any(p.search(text) or p.search(normalized) for p in _DENY)


def _leading_verb(command: str) -> str:
    stripped = (command or "").strip()
    if not stripped:
        return ""
    first = re.split(r"\s+", stripped)[0]
    # normalize path-qualified verbs like /bin/cat or /usr/bin/ls
    return first.rsplit("/", 1)[-1].lower()


def shell_sensitivity(command: str) -> str:
    """Classify a LOCAL shell command: 'forbidden' | 'sensitive' | 'safe'.

    Allowlist-based: 'safe' requires (a) not forbidden, (b) no shell
    metacharacters, and (c) a leading verb on the read-only allowlist. Anything
    else is 'sensitive' so it is gated behind human approval in APPROVE mode and
    never silently auto-run. 'Unrecognized' is treated as sensitive, NOT safe.
    """
    if is_forbidden(command):
        return "forbidden"
    stripped = (command or "").strip()
    if not stripped:
        return "safe"
    # Any metacharacter (quotes, $, backtick, pipe, ;, &, redirection, escape,
    # subshell) means we cannot trust the leading-verb reading -> sensitive.
    if _METACHAR.search(stripped):
        return "sensitive"
    verb = _leading_verb(stripped)
    if verb in _READONLY_VERBS:
        return "safe"
    return "sensitive"


def ssh_sensitivity(command: str) -> str:
    """Classify a remote (ssh) command: 'forbidden' | 'sensitive' | 'safe'.

    Same allowlist philosophy as the local shell: only a small set of read-only
    leading verbs with no metacharacters is 'safe'; a few common admin verbs
    (systemctl/docker/git) are 'safe' only for explicitly read-only
    subcommands. Everything else is 'sensitive'."""
    if is_forbidden(command):
        return "forbidden"
    stripped = (command or "").strip()
    if not stripped:
        return "safe"
    # Chaining / redirection / pipe-to-shell -> never safe.
    if _METACHAR.search(stripped):
        return "sensitive"
    verb = _leading_verb(stripped)
    if verb in _READONLY_VERBS:
        return "safe"
    # A handful of admin verbs are read-only for specific subcommands only.
    if verb == "systemctl" and re.search(r"\b(status|show|list-|is-|cat)\b", stripped):
        return "safe"
    if verb == "docker" and re.search(r"\b(ps|images|inspect|logs|version|info)\b", stripped):
        return "safe"
    if verb == "git" and re.search(r"\b(status|log|show|diff|ls-files|branch|remote|rev-parse)\b", stripped):
        return "safe"
    if verb in {"journalctl", "netstat", "ss", "ip", "ifconfig", "mount"}:
        return "safe"
    return "sensitive"
