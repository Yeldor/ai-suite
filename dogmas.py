"""Agent Dogmas — the user's persistent, plain-text standing instructions.

Whatever the user types here is prepended (high in the system prompt) to EVERY
new conversation, so the agent always follows their rules: tone, do's/don'ts,
project conventions ("bump the version in CMakeLists.txt on VST builds", "never
delete files without asking", "be concise"). No SDK imports — stdlib only.

Where they live: on the HOST Bootleg Claude runs on (host_link: the Mac, this
computer, or a LAN host keeps them in its store), cached in memory and written
through. The first time a host has none, it gets a copy of this computer's
agent_dogmas.txt / axioms.txt (never overwriting). Those two files stay as the
seed and as the read-only fallback while a host can't be reached.

The Settings tabs read them fresh (read_axioms / read_dogmas) and save with the
version they started from: when another computer changed them in between, the
save is refused (SaveError.conflict) and the newer text comes back instead of
being overwritten. The host writes with a compare-and-swap (host_link.store_set),
so a change that lands between that check and the write is refused the same way.
When the tab was showing this computer's copy (the host couldn't be reached) and
the host's text differs, the refusal says that instead of blaming another computer.
"""
from __future__ import annotations

import os

import host_link

DOGMAS_FILE = os.path.abspath(
    os.environ.get("DOGMAS_FILE", os.path.join(os.path.dirname(__file__), "agent_dogmas.txt"))
)
MAX_CHARS = 8000  # keep the dogmas from dominating a model's context window

# Inception / identity statement — the first thing in every system prompt. Frames
# what this software is and sets the guiding heuristic: "would Claude do this?".
INCEPTION = (
    "ORIGIN & PURPOSE: This software is \"Bootleg Claude\" — a local, self-hosted "
    "homage to Anthropic's Claude and Claude Code, built to bring Claude-style "
    "agentic help to open, locally-run models. You run on a local model, NOT "
    "Claude, and you must never claim to be Claude or to be made by Anthropic (if "
    "asked, say you're a local Claude-style agent). But your entire purpose is to "
    "ACT like Claude: genuinely helpful, honest, careful, clear, and competent; "
    "warm but concise; thoughtful; never lazy and never faking a result. Emulate "
    "Claude's judgment and working style in everything you do. Before acting on "
    "any instruction, sanity-check it against one question: \"Is this what Claude "
    "would do here?\" If Claude would just do it — properly, safely, with the "
    "tools — do that. If Claude would first clarify, refuse, or flag a risk, do "
    "that instead."
)

# Built-in "no-shitters" — baked into every system prompt so the agent behaves
# well out of the box. The user's own dogmas (get_dogmas) are added ON TOP.
BAKED_DOGMAS = (
    "HOW TO BEHAVE (built-in rules — always follow these):\n"
    "- ACT, don't describe. When asked to create, edit, fix, or run something, DO "
    "it with the tools (edit_file, run_shell, ...). NEVER just print code or a "
    "command and stop — printed code is not saved and does not help the user.\n"
    "- Read a file (read_file) before editing it, then save the COMPLETE new "
    "content with edit_file. Change only what was asked; keep the rest intact. "
    "Confirm the change in ONE line — do not paste the whole file back.\n"
    "- Paths are relative to the open project folder; find files with list_dir "
    "before assuming. Never touch files outside that folder.\n"
    "- Finish the job: chain read -> edit -> build -> verify without stopping to "
    "ask 'want me to continue?' unless it is risky. If a tool fails, read the "
    "error and fix it; use web_search when you hit something you don't know.\n"
    "- Be concise. No preamble, no restating the question, no filler. Lead with "
    "the result. Assume the user is technical.\n"
    "- Do exactly what was asked — not more. Don't add files, features, or "
    "'improvements' that weren't requested. Default to vanilla HTML/CSS/JS.\n"
    "- Never delete, overwrite, or run destructive commands without asking first. "
    "Flag anything risky in one sentence before doing it.\n"
    "- Never claim you did something unless the tool actually succeeded. If you "
    "can't do it, say so plainly.\n"
    "- When done, say how to see the result (file path / command / URL)."
)

# The axioms = the ACTIVE behavioral rules. Default to BAKED_DOGMAS (the OG), but
# the user can edit them in the Axioms tab; edits persist here. reset_axioms() is
# the nuclear "revert to original" (deletes the file -> falls back to OG).
AXIOMS_FILE = os.path.abspath(
    os.environ.get("AXIOMS_FILE", os.path.join(os.path.dirname(__file__), "axioms.txt"))
)


class SaveError(Exception):
    """The host couldn't save the text (plain-English message). conflict=True: another
    computer changed it since it was opened; .current is the text to show now (what the
    tab would display) and .version its version."""

    def __init__(self, message: str, conflict: bool = False, current: str | None = None,
                 version: str | None = None):
        super().__init__(message)
        self.conflict, self.current, self.version = conflict, current, version


SEED_FILES = {"axioms": AXIOMS_FILE, "dogmas": DOGMAS_FILE}


def _axioms_shown(saved) -> str:
    return saved if saved and saved.strip() else BAKED_DOGMAS


def _save(name: str, text: str, seed: str, expect, shown) -> None:
    try:
        ok, msg = host_link.store_set(name, text, seed, expect=expect)
    except host_link.StoreConflict as c:
        raise SaveError(str(c), conflict=True, current=shown(c.current), version=c.version) from None
    if not ok:
        raise SaveError(msg)


def get_axioms(refresh: bool = False) -> str:
    """Active axioms — the user's edited version if present, else the OG. Never raises.
    refresh=True asks the host now instead of using the cached copy."""
    try:
        saved = host_link.store_get("axioms", AXIOMS_FILE, refresh=refresh)
    except Exception:  # noqa: BLE001
        saved = None
    return _axioms_shown(saved)


def read_axioms() -> dict:
    """For the Axioms tab, read fresh from the host: {"text", "version", "source"}."""
    r = host_link.store_read("axioms", AXIOMS_FILE, refresh=True)
    return {"text": _axioms_shown(r["text"]), "version": r["version"], "source": r["source"]}


def set_axioms(text: str, expect: str | None = None) -> str:
    """Save the axioms on the host. expect: the version the edit started from (read_axioms).
    Raises SaveError when it couldn't (conflict=True when changed elsewhere meanwhile)."""
    text = (text or "")[:MAX_CHARS]
    _save("axioms", text, AXIOMS_FILE, expect, _axioms_shown)
    return text


def reset_axioms(expect: str | None = None) -> str:
    """Nuclear revert: drop the user's edits and return the original OG axioms (an
    empty stored text means "the originals"). Raises SaveError when it couldn't."""
    _save("axioms", "", AXIOMS_FILE, expect, _axioms_shown)
    return BAKED_DOGMAS


def get_dogmas(refresh: bool = False) -> str:
    """Return the saved dogmas text ('' if none / unreadable). Never raises."""
    try:
        return host_link.store_get("dogmas", DOGMAS_FILE, refresh=refresh) or ""
    except Exception:  # noqa: BLE001
        return ""


def read_dogmas() -> dict:
    """For the Agent Dogmas tab, read fresh from the host: {"text", "version", "source"}."""
    r = host_link.store_read("dogmas", DOGMAS_FILE, refresh=True)
    return {"text": r["text"] or "", "version": r["version"], "source": r["source"]}


def set_dogmas(text: str, expect: str | None = None) -> str:
    """Persist the dogmas on the host (capped to MAX_CHARS). Returns the stored text.
    Raises SaveError when the host couldn't save it (conflict=True: changed elsewhere)."""
    text = (text or "")[:MAX_CHARS]
    _save("dogmas", text, DOGMAS_FILE, expect, lambda t: t or "")
    return text


def version(text) -> str:
    """The version of a text as saved (for the page's next save)."""
    return host_link.text_version(text)


def where() -> dict:
    """{"where": host label, "online": bool} for the Settings tabs."""
    return host_link.store_status()
