# On-the-fly model switching

The engine can change which LLM answers each step WITHOUT losing conversation history. History (a provider-agnostic `list[Message]`) lives in `ModelManager` and is the single source of truth; the active `(provider, model)` is a pointer the loop re-reads every step.

## Quick start

```
python run_interactive.py --mode approve --route auto        # heuristic auto-routing
python run_interactive.py --mode approve --route auto_llm     # small-LLM router (qwen3:8b)
python run_interactive.py --mode approve --model qwen3        # pinned, manual
```

The prompt shows the active model: `[qwen3]> `. Every step log shows `[model=<tag>]`, and auto-switches print `[route] <why>`.

## Commands

| command | effect |
|---|---|
| `/models` | registry: tag, provider, tools, ctx, availability (installed/MISSING/unknown), roles; `*` = active |
| `/model <tag>` | manual switch (history preserved); pins route mode to manual |
| `/route manual\|auto\|auto_llm` | set the policy |
| `/autoswitch on\|off` | freeze/allow auto switching (hard capability gates still apply) |
| `/warm <tag>` | preload an Ollama model into memory |
| `/unload <tag>` | unload now (free RAM) |
| `/ps` | what Ollama has resident (`/api/ps`) |
| `/help` | command list |

## Auto-route policy

Per step: **capability filter -> heuristic fast-path -> (auto_llm only) small-LLM router -> hysteresis -> context fit -> send.**

1. **Hard capability + context guard** (before any scoring). The tool-capability filter fires whenever the **run has tools available at all** — not only once a tool loop already exists. This closes the loop-INITIATION hole: on step 1 of a tool-dependent goal a non-tool model (e.g. Gemma with `tool_capable=False`) is excluded, so the router can't switch to it and have it answer in prose while the loop ends with the work undone. Models whose context can't hold the history are also dropped (relaxed only if none fit; the tool guard is never relaxed). Non-tool models remain selectable only for genuinely tool-free runs.
2. **Role classification.** In a tool loop -> `tool-specialist` (escalates to a big-context tool-capable model if the specialist's ~8k window can't hold the history). Otherwise keyword/size heuristics -> `big-context` / `coding` / `reasoning` / `light`.
3. **Pick** the fastest available model for the role (with a role fallback chain). `auto_llm` instead asks a small hot model to return strict JSON `{"model":...}`, constrained to the eligible set, falling back to the heuristic on any error. The router model (`qwen3:8b`) is a **distinct registry entry and a distinct pull** from the `qwen3` all-rounder; if it isn't independently installed, `auto_llm` warns once and falls back to the heuristic (it does NOT silently route via the heavy `qwen3`).
4. **Hysteresis (anti-thrash).** A voluntary switch requires the pick to differ from the current model AND a minimum dwell of N steps (default 2) since the last switch. Dwell is measured against the per-run step index and is **reset at the start of every goal** (`Router.reset()`), so a switch late in one goal can't freeze auto-routing for the next goal in the REPL. A hard gate (needs tools mid-loop / history won't fit) overrides hysteresis and switches immediately.
5. **Context fit.** Before the first call on the new model, a trimmed COPY of the history is produced to fit the target's `num_ctx`. **That same `num_ctx` is sent to the server on every inference call** (see below), so the runtime window and the trim budget agree — the server cannot silently front-truncate a history the trimmer thought fit. The canonical history is NEVER mutated; switching back to a big-context model restores full fidelity (up to the configured `OLLAMA_NUM_CTX`). Trims evict oldest turns, keep all system messages, insert a `[history trimmed…]` note, and repair tool-call/result boundaries.

### num_ctx: trim budget and runtime window MUST agree (was a silent-overflow bug)

Over Ollama's `/v1` OpenAI-compat endpoint, the runtime context window defaults to **4096** unless you send it explicitly — it does not follow the model's max or the trim budget. `OllamaBrain` is therefore constructed by `ModelManager` with a per-model `num_ctx = _num_ctx_for(rec)` (the exact value `context_budget_tokens()` derives its trim budget from) and forwards it on **every** call as `extra_body={"options": {"num_ctx": N}}`. Without this, a history the manager considers "fitting" its ~8k budget overflows the real 4096 window and Ollama front-truncates it — dropping the system prompt or splitting the very tool_call/tool_result pair the boundary-repair worked to keep. Raise `OLLAMA_NUM_CTX` to widen the window (costs RAM); the budget follows it automatically.

## keep_alive / RAM behavior (Ollama)

- **Inference** goes over the OpenAI-compatible `/v1` endpoint (switching a model = changing the `model` field per request), now carrying `options.num_ctx`.
- **Lifecycle** (`keep_alive`, preload, unload) goes over the NATIVE `/api/*` endpoints only — `keep_alive` over `/v1` is unreliable.
- **Auto-switches unload the outgoing model and do NOT block-warm the incoming one.** `Router.maybe_route` calls `switch_to(target, warm=False, unload_previous=True)`:
  - `unload_previous=True` keeps at most one heavy model resident, honoring the no-thrash recipe **in code** (independent of the server's `OLLAMA_MAX_LOADED_MODELS`), so routing among e.g. `gpt-oss:120b` (~65 GB) + `llama3.3` (~42 GB) can't pile up ~100 GB waiting on Ollama's LRU.
  - `warm=False` avoids a synchronous up-to-120 s `/api/generate` block inside the step loop (which read as a hang); the incoming model pays cold-start on its first `/v1` call instead — same wall-clock, no freeze.
- **Residency caps (enforced in `ModelManager`).** `OLLAMA_MAX_LOADED_MODELS` (default **1**) caps how many models we keep warm at once; `warm()` evicts the oldest warmed model (LRU, never the incoming or active one) before loading. `OLLAMA_MAX_RESIDENT_GB` (default 0 = off) adds an optional summed-`approx_ram_gb` cap. `approx_ram_gb` is a prior — verify on the Mac Studio.
- `/warm <tag>` (manual) still pays the cold-start up front (`keep_alive=30m`, with a timeout) because the user asked for it. `/unload <tag>` sends `keep_alive:0`. `/ps` shows residency and `expires_at`.
- **In-use residency caveat:** a live `/v1` call resets the model's unload timer to the server default (`OLLAMA_KEEP_ALIVE`, default 5m), not the 30m warm value. Set `OLLAMA_KEEP_ALIVE` server-side if you want a specific in-use window; we explicitly unload the previous model on each auto-switch regardless.
- **No-thrash on the Mac Studio (belt and suspenders):** also set server env `OLLAMA_MAX_LOADED_MODELS=1`, `OLLAMA_NUM_PARALLEL=1`, `OLLAMA_KEEP_ALIVE=30m`.
- If a model isn't installed, a switch does NOT crash: it falls back to the current/default model and tells you `run: ollama pull <tag>`. If the Ollama server was **unreachable at reconcile** (availability unknown), a switch to an unverified model reports `could not verify '<tag>': Ollama server unreachable …` and stays put, rather than flipping the pointer to a model it never confirmed exists.

## Future dashboard

A thin view over `ModelManager`/`Router`: a **model dropdown** (from `/models`; MISSING entries greyed with a pull affordance), an **auto-route toggle** (mirrors `/route` + `/autoswitch`), an **active-model badge** (mirrors the prompt tag), and a transient **"loading <model>…" state** driven by the same `warm()` status callback the CLI uses.
