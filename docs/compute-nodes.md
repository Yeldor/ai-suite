# Compute nodes — host / client split for the AI Suite

## The user's target (2026-11-13, in their words, condensed)
- A **host node** has the models and the GPUs. The **host edition** downloads LLMs and image models and
  configures which video card is used for what (e.g. the RTX 4050 for AI while the RTX 5070 Ti stays free for
  games — "maximize the diversity").
- **Clients** connect to a host and make requests — for BOTH Bootleg Claude (chat) and image generation.
  Bootleg Claude's axioms, dogmas etc. are stored on the host. A client can SEE the host's configuration
  (which card does what, what models it has).
- The **client edition** can do everything either LOCALLY (this computer's own GPU) or ON A HOST, with a
  switcher. Implementation: every install carries the host core; "This computer" is just a built-in local host,
  so local and remote go through the same interface.
- Clients reach hosts over the same LAN. Internet access comes later (needs a server).
- Everything is abstract enough that other people can run their own host on their own hardware.

## Stages
1. Host core (this doc's agent protocol): GPU detection + binding, ComfyUI engines per device, downloads,
   Visual Builder on top — local edition on this PC's GPUs. Transports: local + ssh.
2. Host edition + LAN: `node/host.py` LAN server (pairing token, private-network only, agent API, engine proxy
   incl. WebSocket, Ollama proxy, settings store), host app UI (GPU assignment per service, LLM + image model
   downloads, connected clients), client HTTP transport + LAN discovery + the Local/Host switcher.
3. Bootleg Claude as a client: chat through the selected host's LLM engine, axioms/dogmas/prefs on that host,
   LLM engines bound to a GPU (Ollama per device).

Status: Visual Builder runs on it (2026-11-13). Bootleg Claude (Ollama) is the next
thing to move onto it. Goal: anything the Suite does with AI runs on a **host** you
choose — the Mac Studio, this PC on a GPU you pick, later any machine on the LAN —
and the Suite itself is just a **client**.

```
 CLIENT (AI Suite on the PC)                       HOSTS
 ──────────────────────────────                    ───────────────────────────────────────────
 suite.py hub ── compute_nodes.Node ──transport──▶ node/agent.py  (one per machine, stdlib only)
 visual_builder.VBApi(node)          local: subprocess    ├─ gpus     what devices exist, which work
 vb_ui/index.html                    ssh:   ssh + tunnel  ├─ engine-* ComfyUI processes, one per device
 ComfyUI/App windows (pywebview)     http:  (future, LAN) ├─ catalog/status/models  template library
                                                          └─ install/add/jobs       downloads ON THE HOST
```

## Words

- **Host** — a machine that runs `node/agent.py` with ComfyUI's own Python. It owns
  one ComfyUI install, one models folder, the download jobs, and the engines. Host
  state lives in `~/ai-host/` on that host (jobs, caches, engines.json, engine logs,
  node.json = the host's own settings incl. which GPUs each service may use); the
  agent code is deployed to `~/ai-host/node/` on remote hosts.
- **Device** — one GPU (or the CPU) on a host, with a stable id:
  `nvidia:GPU-<uuid>`, `amd:<pnp-or-bus id>`, `intel:<...>`, `mps`, `cpu`.
- **Engine** — one ComfyUI process on a host bound to exactly one device, on its own
  port. A host can run several engines at once (e.g. RTX 4050 for AI while the RTX
  5070 Ti stays free for games, or both). Engines share the host's models folder.
- **Node** (client side) — the client's handle on a host: label, transport, the
  device the user picked for it.

## Binding a device (what "latch onto a GPU" means)

`node/gpus.py` finds devices with OS tools (no torch needed), then checks which
backends the host's ComfyUI Python can actually drive (one cached torch probe).
Each backend binds differently; the engine is started with ONLY its device visible:

| vendor | backend  | binding (env / ComfyUI args)                                        | needs in ComfyUI's Python |
|--------|----------|---------------------------------------------------------------------|---------------------------|
| NVIDIA | cuda     | `CUDA_DEVICE_ORDER=PCI_BUS_ID`, `CUDA_VISIBLE_DEVICES=GPU-<uuid>`   | torch +cu (arch in `get_arch_list`) |
| AMD    | rocm     | `HIP_VISIBLE_DEVICES=<index>`                                        | torch with `torch.version.hip` |
| AMD/Intel (Windows) | directml | `--directml <adapter index>`                        | `torch_directml` |
| Intel  | xpu      | `--oneapi-device-selector level_zero:<index>`                        | torch with `torch.xpu` |
| Apple  | mps      | (none)                                                               | torch MPS |
| any    | cpu      | `--cpu`                                                              | torch |

A device whose backend the install can't drive is still listed, marked not usable,
with the reason (e.g. "AMD Radeon 780M — this ComfyUI has the NVIDIA build; needs
torch-directml"). Installing other backends is a later step (`agent.py setup`).

## Agent protocol (`python node/agent.py <command> [args]`)

Every command prints exactly ONE JSON object on the last stdout line. Failures are
`{"error": "plain-English message"}` (never a traceback on stdout). Stdlib only.
Global option (before the command): `--home DIR` (default `~/visual-builder`).

| command | answer |
|---|---|
| `info` | `{agent_version, host, os, python, comfy_root, comfy_version, templates_version, models_dir, disk_free}` |
| `gpus [--refresh]` | `{gpus:[{id, name, vendor, backend, vram_bytes, shared, usable, why, state, memory_used_bytes}], torch:{version, ...}}` — `state`: ok \| disabled \| error \| missing; `memory_used_bytes` only when cheap (nvidia-smi one-shot, never polled) |
| `config` / `config-set KEY JSON` | the host's node.json (`assign: {image: [device ids], llm: [device ids]}`, base_port, …). The HOST decides which GPUs each service may use; clients see it and only choose among those |
| `engine-start [--kind comfy] [--device ID] [--port N]` | starts (or adopts) the ComfyUI engine for that device, waits until `/system_stats` answers (≤150 s). `{ok, port, pid, device_name, already}`; error includes the log tail |
| `engine-stop (--device ID \| --port N \| --all)` | stops engines this agent started, or the ComfyUI listening on that port (only if its command line is ComfyUI's main.py — never anything else). `{ok, stopped:[ports]}` |
| `engines` | `{engines:[{device, port, pid, alive, answering}]}` |
| `catalog [--refresh]`, `status`, `install NAME..`, `add URL FOLDER\|auto [FILE]`, `jobs`, `job ID`, `cancel ID`, `models`, `delete REL`, `disk` | as before (Visual Builder), now cross-platform |

Ports: each device gets a stable port (persisted in `engines.json`, first free from
`node.json` `base_port`, default 8188). Engines after the first use their own
`--database-url sqlite:///<home>/engine-<port>.db` so two ComfyUIs never share one
SQLite file.

## Client side

- `nodes.json` (next to suite.py) lists hosts: `{id, label, kind: local|ssh, python,
  agent, device, ...transport fields}`. Created with defaults on first run.
- `compute_nodes.py`: `LocalTransport` (subprocess, no console window),
  `SshTransport` (ssh; pushes `node/*` to the host when its hash changed; one
  tunnel per remote engine port), `Node`, `Engine.ensure()/stop()/url`.
- The Suite stops an engine when the last window using it closes, stops all local
  engines when it exits, and cleans up orphaned local engines at start-up — the PC
  never keeps an AI process running on its own.
- Model downloads requested inside ComfyUI windows go to that window's HOST (never the
  PC's browser download folder unless the host IS the PC's models folder);
  generated images/videos can be saved to the PC.

## Future: LAN hosts (not built yet)

`agent.py serve --listen 0.0.0.0 --token <secret>` would expose the same commands
over HTTP, plus engines listening on the LAN, and an `HttpTransport` on the client.
ComfyUI has no authentication of its own, so LAN engines must sit behind the
agent's token-checking proxy rather than listening openly.
