# Stage 3 contract — Bootleg Claude as a client (+ the stage-2 client pieces it needs)

Read first: `docs/compute-nodes.md` (the user's target), `docs/stage1-contract.md`, `docs/stage2-contract.md`.
APP = `<app folder>` (not a git repo; CRLF files; keep .bak copies; edit with the
Edit tool, never bash heredocs — they mangle backslashes).

## Decisions (made for the user; keep them)
- One target choice for the whole Suite: `nodes.json` top-level `"selected": <node id>` ("This computer" = the local
  node `pc`, the Mac = `mac` over ssh, LAN hosts = kind `http`). The AI Suite hub switcher and Bootleg Claude's own
  switcher read and write the same value.
- Chat (LLM) per target kind:
  * `ssh` (Mac): unchanged — the existing tunnel PC:11435 → Mac:11434 (Ollama app). The agent ADOPTS the Mac's
    Ollama app as engine kind `ollama`, device `mps`, port 11434, `adopted: true` — never stopped by us.
  * `http` (LAN host): `http://<host>:<port>/ollama` with `Authorization: Bearer <token>`; no tunnel.
  * `local` (this PC): a private `ollama serve` started by the agent (`engine-start --kind ollama [--device ID]`),
    bound to ONE GPU (`CUDA_VISIBLE_DEVICES=GPU-<uuid>`, `CUDA_DEVICE_ORDER=PCI_BUS_ID`), `OLLAMA_HOST=127.0.0.1:<port>`
    (ports from 11500 up, persisted per device like ComfyUI's), default models dir (shared with the Ollama tray app).
    Started when Bootleg Claude needs it, stopped when Bootleg Claude closes (the PC never keeps it running).
- Which GPU does chat: the HOST decides (`assign.llm` in node.json; default = usable GPUs, biggest VRAM first; the
  host admin page lets the owner pick, e.g. the RTX 4050 for chat so the RTX 5070 Ti stays free for games).
- Axioms / dogmas (and `prefs` text) live on the HOST: `<home>/store/<name>.txt` (the same files host.py's
  `/v1/store/<name>` serves). First use of a host with no stored axioms/dogmas seeds it from the PC's current
  `axioms.txt` / `agent_dogmas.txt` (copy, never overwrite). Conversations stay on the client.
- Learned model speeds/load times are per host: `model_speeds.<node>.json`, `model_loads.<node>.json` (migrate the
  existing files to the `mac` node).
- Model downloads (Settings → Updates / Discover) act on the selected host's Ollama. For a LAN host they need the owner
  role; a paired user sees them read-only with "Only the host's owner can download models".

## PART F — host agent (`node/agent.py`, `node/gpus.py`)
- `engine-start --kind ollama [--device ID] [--port N]` → `{ok, kind:"ollama", port, pid, device, name, adopted,
  already, version}`. Binary: node.json `ollama_bin`, else auto-detect (`%LOCALAPPDATA%\Programs\Ollama\ollama.exe`,
  `/usr/local/bin/ollama`, `/opt/homebrew/bin/ollama`, `/Applications/Ollama.app/Contents/Resources/ollama`, PATH).
  Wait ≤60 s for `GET /api/version`. macOS: if an Ollama already answers on 127.0.0.1:11434 adopt it (device mps)
  instead of starting another. Windows/Linux: never adopt the tray app's 11434 — start a private one per device.
  Missing binary → plain error "Ollama isn't installed on <host> — get it from ollama.com". Version older than the
  host's models need is not checked here; report `version`.
- `engine-stop --kind ollama --device ID | --port N | --all` (never stops an adopted engine), `engines` lists both kinds.
- `store-get NAME` → `{name, text}` or `{name, text: null}`; `store-set NAME --b64 BASE64` → `{ok, name, bytes}`
  (NAME in axioms, dogmas, prefs, theme; ≤64 KB; atomic write) — used by the ssh transport. Same files as host.py.
- `config-set assign {"image":[...],"llm":[...]}` already exists; make `llm` default to usable GPUs biggest-VRAM-first
  and mark `assigned` accordingly in `gpus`.

## PART E additions (client `compute_nodes.py`) — on top of docs/stage2-contract.md PART E
- `get_selected() -> Node`, `set_selected(node_id)`.
- `Node.store_get(name) -> str|None`, `Node.store_set(name, text) -> (ok, msg)`: local → direct file in the host home;
  ssh → agent store-get / store-set --b64; http → /v1/store.
- `Node.llm(device=None) -> Engine(kind="ollama")` with `ensure()` → (ok, msg) and `base_url` (the URL Bootleg Claude's
  Ollama code should use: local → http://127.0.0.1:<port>, ssh → the existing tunnel URL http://127.0.0.1:11435,
  http → `<url>/ollama`) and `headers` ({} or the bearer header). `stop()` stops a local private ollama.
- `Node.role` ("owner" for local + ssh, the paired role for http) and `Node.can_download`.

## PART G — Bootleg Claude (`config.py`, `model_registry.py`, `brains/ollama_brain.py`, `model_manager.py`,
## `model_updates.py`, `diagnose.py`, `dogmas.py`, `gui.py`, new `host_link.py`)
- `host_link.py`: the one place that knows the current target: `current()` (Node), `ollama_base()`,
  `ollama_headers()`, `ensure_llm()` (starts the local private ollama when the target is local), `switch(node_id)`,
  `store_get/store_set` with an in-memory cache, `speeds_path()/loads_path()`.
- Every Ollama HTTP call uses `host_link.ollama_base()` + `ollama_headers()` (native_base_url, _http_json, the brain's
  requests.Session headers, model_updates pulls/aborts, diagnose's reply test, hf_discover's hf.co pulls).
- dogmas.get/set_axioms/dogmas go through host_link's store (cached; write-through; the files in APP stay as the
  seed + offline fallback).
- gui.py: a "Running on: <label> ▾" switcher in the top bar (targets from nodes.json; shows the host's chat card, e.g.
  "Chat on RTX 4050"); switching re-points the brain, re-reconciles the model list, keeps the open conversation; the
  auto SSH tunnel starts only when the target is the Mac (ssh); the local private ollama starts lazily (on the first
  model load — keep the lazy-loading behaviour added 2026-11-13: browsing never loads) and stops on close.
- diagnose.py: steps per target kind (local: Ollama installed → engine starts → models → test reply; ssh: the existing
  10 steps; http: host answers hello → key accepted → /ollama/api/version → models → test reply).
- Updates / Discover tabs: act on the selected host; read-only for a paired LAN user.
