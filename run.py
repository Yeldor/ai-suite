"""CLI entrypoint for the pluggable-brain agent engine.

  python run.py --brain gemini --mode approve --goal "list the workspace and read README"
  python run.py --brain ollama --mode plan   --goal "..."   --ollama-model llama3.1

The brain module is imported lazily so you only need the SDK for the brain you
actually use.
"""
from __future__ import annotations

import argparse
import os
import sys

import config
from core.agent import Agent
from core.permissions import parse_mode
from tools.registry import build_registry


def make_brain(name: str, ollama_model: str | None):
    name = name.lower()
    if name == "gemini":
        from brains.gemini_brain import GeminiBrain
        return GeminiBrain()
    if name == "ollama":
        from brains.ollama_brain import OllamaBrain
        return OllamaBrain(model=ollama_model)
    raise SystemExit(f"unknown brain {name!r}; choose gemini|ollama")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Pluggable-brain agentic tool-calling engine.")
    parser.add_argument("--brain", choices=["gemini", "ollama"], default="gemini")
    parser.add_argument("--mode", default=config.DEFAULT_MODE,
                        help="plan | approve | bypass (default from DEFAULT_MODE)")
    parser.add_argument("--goal", required=True, help="What the agent should accomplish.")
    parser.add_argument("--ollama-model", default=None,
                        help="Override the Ollama model id (must support tools).")
    parser.add_argument("--max-steps", type=int, default=None)
    args = parser.parse_args(argv)

    try:
        mode = parse_mode(args.mode)
    except ValueError as e:
        parser.error(str(e))

    # Ensure the sandbox root exists so file tools have somewhere to work.
    os.makedirs(config.ALLOWED_FS_ROOT, exist_ok=True)

    registry = build_registry()
    try:
        brain = make_brain(args.brain, args.ollama_model)
    except Exception as e:  # noqa: BLE001
        print(f"ERROR creating brain: {e}", file=sys.stderr)
        return 2

    print(f"== agent: brain={args.brain} mode={mode.value} ==")
    print(f"== sandbox root: {config.ALLOWED_FS_ROOT} ==")
    agent = Agent(brain=brain, registry=registry, mode=mode, max_steps=args.max_steps)
    final = agent.run(args.goal)
    print("\n===== FINAL ANSWER =====")
    print(final or "(no final text)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
