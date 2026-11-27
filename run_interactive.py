"""Interactive REPL for the model-switching agent.

  python run_interactive.py                         # REPL, default route=manual
  python run_interactive.py --route auto            # auto-route models per step
  python run_interactive.py --model gpt-oss:120b    # start pinned to a model (=> manual)
  python run_interactive.py --mode approve --goal "..."   # one-shot, then exit

In the REPL:
  - type a goal to run it (each goal starts a fresh task; the model choice,
    warm state, and route/permission modes persist across goals);
  - type /help for the slash commands (/model, /route, /autoswitch, /mode, ...).

The active model can change on the fly — manually (/model) or automatically
(--route auto). History is owned by the ModelManager, so a switch never loses it.
"""
from __future__ import annotations

import argparse
import sys

import config
from commands import handle_command
from core.permissions import Mode, parse_mode
from model_manager import ModelManager
from model_registry import build_model_registry
from router import Router, RouterMode, parse_router_mode
from switching_agent import SwitchingAgent
from tools.registry import build_registry


def _run_goal(goal, manager, router, tools, mode, max_steps):
    agent = SwitchingAgent(manager, router, tools, mode, max_steps=max_steps)
    final = agent.run(goal)
    print("\n===== FINAL ANSWER =====")
    print(final or "(no final text)")


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="Interactive model-switching agent.")
    p.add_argument("--route", default="manual",
                   help="manual | auto | auto_llm (default manual)")
    p.add_argument("--model", default=None,
                   help="Initial active model tag (implies --route manual).")
    p.add_argument("--mode", default=config.DEFAULT_MODE,
                   help="Permission mode: plan | approve | bypass.")
    p.add_argument("--goal", default=None, help="Run one goal and exit (no REPL).")
    p.add_argument("--no-reconcile", action="store_true",
                   help="Skip probing the Ollama server for installed models.")
    p.add_argument("--max-steps", type=int, default=None)
    args = p.parse_args(argv)

    try:
        mode = parse_mode(args.mode)
        route_mode = parse_router_mode(args.route)
    except ValueError as e:
        p.error(str(e))

    registry = build_model_registry(reconcile=not args.no_reconcile)
    manager = ModelManager(registry=registry)
    # An explicit --model means the human is pinning it: force manual routing.
    if args.model:
        route_mode = RouterMode.MANUAL
    router = Router(manager, mode=route_mode)

    if registry.ollama_reachable is False:
        print("[warn] Ollama server unreachable — local models are 'unknown'. "
              "Start Ollama (or set OLLAMA_HOST_URL / open your SSH tunnel), "
              "then /models. Gemini still works if GOOGLE_API_KEY is set.")

    if args.model:
        print(manager.switch_to(args.model).message)

    tools = build_registry()

    if args.goal:
        _run_goal(args.goal, manager, router, tools, mode, args.max_steps)
        return 0

    print(f"== model-switching agent ==  active={manager.active_model}  "
          f"route={router.mode.value}  mode={mode.value}")
    print("type a goal, or /help for commands, /quit to exit.")

    while True:
        try:
            line = input(f"[{manager.active_model} · {router.mode.value}/{mode.value}]> ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            break
        if not line:
            continue
        if line.lower() in ("/quit", "/exit", ":q"):
            break
        if line.startswith("/"):
            # /mode is handled here because it mutates REPL-local permission state.
            parts = line.split()
            if parts[0].lower() == "/mode":
                if len(parts) < 2:
                    print(f"permission mode: {mode.value}  (plan|approve|bypass)")
                    continue
                try:
                    mode = parse_mode(parts[1])
                    print(f"permission mode -> {mode.value}")
                except ValueError as e:
                    print(e)
                continue
            out = handle_command(line, manager, router)
            if out is not None:
                print(out)
            continue
        # Otherwise: a goal.
        try:
            _run_goal(line, manager, router, tools, mode, args.max_steps)
        except KeyboardInterrupt:
            print("\n[interrupted]")

    print("bye.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
