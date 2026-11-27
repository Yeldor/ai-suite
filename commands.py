"""Slash-command handler for the interactive model-switching REPL.

handle_command(line, manager, router) -> str  (the text to print back).
Only handles lines that start with '/'. Permission-mode (/mode) and quitting
are handled in run_interactive.py because they mutate REPL-local state.
"""
from __future__ import annotations

from typing import Optional

from model_manager import ModelManager
from router import Router, RouterMode, parse_router_mode

HELP = """commands:
  /models                 list the model catalog (installed / missing / tools / ctx)
  /model <tag>            switch the active model now (pins route mode to manual)
  /route <manual|auto|auto_llm>   set how the model is chosen each step
  /autoswitch <on|off>    freeze / unfreeze auto-routing (hard capability gate still applies)
  /warm <tag>             preload an Ollama model into memory (pay cold-start up front)
  /unload <tag>           unload an Ollama model to free RAM now
  /ps                     what Ollama currently has resident (GET /api/ps)
  /mode <plan|approve|bypass>   change the permission mode for the next goal
  /help                   this help
  /quit                   exit
type anything without a leading '/' to run it as a goal."""


def _fmt_models(manager: ModelManager) -> str:
    rows = manager.registry.summary_rows()
    active = manager.active_model
    head = f"  {'':1} {'tag':22} {'prov':6} {'tools':5} {'ctx':>8} {'ram':>6} {'status':9} roles"
    lines = [head, "  " + "-" * (len(head) - 2)]
    for r in rows:
        star = "*" if r["tag"] == active else " "
        lines.append(
            f"  {star:1} {r['tag']:22} {r['provider']:6} {r['tools']:5} "
            f"{r['ctx']:>8} {r['ram_gb']:>6} {r['available']:9} {r['roles']}"
        )
    if manager.registry.ollama_reachable is False:
        lines.append("  (Ollama server unreachable — local models show 'unknown'. "
                     "start Ollama / check OLLAMA_HOST_URL, then /models again.)")
    return "\n".join(lines)


def _fmt_loaded(manager: ModelManager) -> str:
    loaded = manager.loaded_models()
    if loaded is None:
        return "Ollama server unreachable (GET /api/ps failed)."
    if not loaded:
        return "no models currently resident."
    out = ["resident models (Ollama /api/ps):"]
    for m in loaded:
        name = m.get("name") or m.get("model") or "?"
        vram = m.get("size_vram") or m.get("size") or 0
        gb = f"{int(vram) / 1e9:.1f}GB" if vram else "?"
        expires = m.get("expires_at", "")
        out.append(f"  {name:24} {gb:>8}  expires={expires}")
    return "\n".join(out)


def handle_command(line: str, manager: ModelManager, router: Router) -> Optional[str]:
    parts = line.strip().split()
    if not parts:
        return None
    cmd = parts[0].lower()
    arg = parts[1] if len(parts) > 1 else None

    if cmd in ("/help", "/?", "/h"):
        return HELP
    if cmd in ("/models", "/ls"):
        return _fmt_models(manager)
    if cmd in ("/ps", "/loaded"):
        return _fmt_loaded(manager)

    if cmd == "/model":
        if not arg:
            return "usage: /model <tag>   (see /models)"
        res = manager.switch_to(arg)
        if res.ok:
            router.mode = RouterMode.MANUAL  # an explicit pick pins the model
        return res.message

    if cmd == "/route":
        if not arg:
            return (f"route mode: {router.mode.value} "
                    f"(autoswitch {'on' if router.autoswitch else 'off'})")
        try:
            router.mode = parse_router_mode(arg)
        except ValueError as e:
            return str(e)
        return f"route mode -> {router.mode.value}"

    if cmd == "/autoswitch":
        if arg not in ("on", "off"):
            return "usage: /autoswitch on|off"
        router.autoswitch = (arg == "on")
        return f"autoswitch {'on' if router.autoswitch else 'off'}"

    if cmd == "/warm":
        if not arg:
            return "usage: /warm <tag>"
        return f"warm {arg}: {'ok' if manager.warm(arg) else 'failed / not an ollama model'}"

    if cmd == "/unload":
        if not arg:
            return "usage: /unload <tag>"
        return f"unload {arg}: {'ok' if manager.unload(arg) else 'failed / not resident'}"

    return f"unknown command {cmd!r}; /help for the list"
