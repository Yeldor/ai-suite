# Stage 2 contract — Host edition + LAN + Local/Host switcher

Design: `<app folder>\docs\compute-nodes.md` (read the user's target first).
Stage 1 code (read it): node/agent.py (host agent: `run(argv) -> dict`), node/gpus.py, node/vb_common.py,
compute_nodes.py (client transports/nodes/engines), visual_builder.py, suite.py, vb_ui/index.html.
APP = `<app folder>` (not a git repo; keep .bak of files you rewrite).

## User rules
- Host edition: downloads LLMs + image models, decides which GPU each service uses. Clients connect and make
  requests, can SEE the host's configuration, and the client edition switches between "This computer" and a host.
- LAN only for now (internet later). Never expose anything beyond private networks.
- On the Windows PC nothing runs unless the user opened it (the PC host server runs only while the AI Host window /
  Suite is open). The Mac may run its host server persistently.
- Non-expert user: plain English, no tracebacks in UI.

## PART D — host server: `APP\node\host.py`, `APP\node\host_ui\admin.html` (+ small assets inline)
Stdlib only, Python 3.9–3.13, macOS/Windows/Linux. Imports `agent` (same folder) in-process.
CLI: `python host.py [--home DIR] [--port 47800] [--listen 0.0.0.0] [--name NAME] [--print-admin-token]`.
- State in `<home>` (default ~/ai-host): `host.json` {host_id (uuid4, stable), name (default hostname), port,
  pid, started}, `clients.json` [{id, name, role: user|admin, token_sha256, created, last_seen, last_ip}],
  `admin_token` file (0600 on POSIX) holding the raw admin token created on first start (role admin client
  "this host"). `--print-admin-token` prints it as JSON and exits (used by ssh bootstrap and the local launcher).
- Network guard: reject (403) any peer not in 127/8, ::1, 10/8, 172.16/12, 192.168/16, 169.254/16, fc00::/7,
  fe80::/10 (handle IPv4-mapped IPv6).
- Auth: `Authorization: Bearer <token>` or cookie `aihost_token`; tokens compared by sha256 with
  hmac.compare_digest; update last_seen/last_ip (throttled writes).
- Endpoints (JSON unless stated):
  * `GET /v1/hello` (no auth) → {app: "ai-host", version, host_id, name, os, port}
  * `POST /v1/pairing-code` (admin) → {code (6 digits), expires_in: 600}; single active code; single use.
  * `POST /v1/pair` {code, client_name} (no auth; ≤5 bad tries per IP per 10 min) → {token, role: "user",
    host_id, name}
  * `GET /v1/clients` (admin), `DELETE /v1/clients/<id>` (admin; cannot delete the host's own admin entry)
  * `POST /v1/agent` {args: [...]} → agent.run(args). Role user may run: info, gpus, config, engines, catalog,
    status, models, jobs, job, disk, engine-start, engine-stop (only `--device`/`--port`, not `--all`), and —
    when host config `allow_client_downloads` (default true) — install, add, cancel. Admin: everything incl.
    config-set and delete. engine-start through the host additionally starts an ENGINE PROXY (below) and adds
    `proxy_port` to the answer; engine-stop closes it.
  * `GET /v1/store/<name>` / `PUT /v1/store/<name>` (text/plain body ≤ 64 KB; name in axioms, dogmas, prefs,
    theme) → stored in `<home>/store/<name>.txt`; GET of a missing name → 404 {"error": "not set"}.
  * `/ollama/<path>` → reverse proxy to the host's Ollama (`http://127.0.0.1:11434` or host config
    `ollama_url`), streaming the response body chunk by chunk (NDJSON chat streams must arrive live). Role user:
    GET api/tags, api/ps, api/version, POST api/chat, api/generate, api/show, api/embed(dings). Admin also:
    api/pull, api/delete, api/copy, api/create.
  * `GET /admin` (serves host_ui/admin.html; the page itself authenticates with a token kept in
    sessionStorage, passed as `?token=` on first load → stripped from the URL by the page).
- Engine proxy: for each running engine started via the host, a TCP listener on `<listen>:<engine port + 1000>`
  (config `proxy_offset`): first request on a connection must carry a valid token (cookie or bearer), except
  `GET /__aihost_auth?token=T&next=/` which validates T, answers 302 to `next` with
  `Set-Cookie: aihost_token=T; HttpOnly; SameSite=Lax; Path=/`. Authorized connections are piped raw both ways to
  127.0.0.1:<engine port> (so WebSockets and keep-alive work). Unauthorized → 401 small HTML page.
- Discovery: UDP socket on port 47801 answering datagram `AIHOST-DISCOVER 1` with the hello JSON (+ port).
- Graceful stop on SIGTERM / Ctrl+C / Windows close: stop engine proxies (engines themselves are stopped by
  agent engine-stop when the host is told to; on shutdown stop engines that this host process started).
- admin.html (vanilla HTML/CSS/JS, light/dark aware, matches the AI Suite's plain style): tabs
  GPUs (each device: name, memory, state, why; toggles "Image generation" / "Chat (LLM)" writing
  config-set assign; "In use: X GB" from gpus refresh), Engines (running engines, stop buttons),
  Chat models (Ollama: list with sizes, pull by name with live progress from the streamed /ollama/api/pull,
  delete with two-step confirm), Image models (agent models + delete; downloads happen from Visual Builder),
  Clients (generate pairing code with countdown, list, revoke), Settings (host name, allow_client_downloads).
Test PART D locally: start it on 127.0.0.1 with a temp --home, hit every endpoint with urllib (pairing flow,
roles, store, agent info/gpus, /ollama/api/version if an Ollama is on 11434 — it is OK if not), the network
guard (simulate via a unit test of the IP check), and the engine proxy auth handshake against a dummy local HTTP
server. Do NOT start real ComfyUI engines or pull models.

## PART E — client: `APP\compute_nodes.py`, `APP\suite.py`, `APP\visual_builder.py`, `APP\vb_ui\index.html` (+ new `APP\hosts_ui.py` if useful)
- `HttpTransport(url, token)` in compute_nodes: run(args) → POST /v1/agent; engine url → after engine-start,
  `http://<host>:<proxy_port>/__aihost_auth?token=<token>&next=/` for the first page load and
  `http://<host>:<proxy_port>` as the origin; no tunnels.
- nodes.json: nodes of kind "http" {id, label, url, token, host_id}; top-level `"selected": <node id>` = the
  switcher's choice, shared with Bootleg Claude (stage 3). "This computer" = the local node (kind local).
- `discover(timeout=1.5) -> [{name, url, host_id, os}]` (UDP broadcast to 255.255.255.255 + each local IPv4
  subnet broadcast), `pair(url, code, client_name) -> Node` (saves to nodes.json), `forget(node_id)`.
- Hub: replace the two Visual Builder cards by ONE Visual Builder card + a switcher at the top of the hub:
  "Using: This computer ▾" listing This computer, each paired/ssh host, "Add a host on my network…" (dialog:
  discovered hosts list + 6-digit code box, or type an address). Under the switcher, a one-line summary of the
  chosen target's configuration from `gpus`/`config` (e.g. "RTX 4050 → images · RTX 5070 Ti → not shared").
  ComfyUI and Visual Builder cards act on the selected target. "Host settings" button: for This computer and
  ssh hosts (admin), opens the host admin page in a window (local: start `node/host.py` on demand — PC host
  server lives only while the Suite runs — listening on 0.0.0.0 only if the user ticked "Share this computer on
  my network" (persisted, default off), else 127.0.0.1; ssh hosts: start host.py on the Mac via ssh if
  `hello` doesn't answer (nohup, survives), read the admin token with `--print-admin-token`).
- Visual Builder page header shows the host label and its configured cards (already from node_info), and
  "Download" buttons honour `allow_client_downloads` (node_info adds `can_download`).
Test PART E without GUI windows: unit-test HttpTransport against a host.py started on 127.0.0.1 with a temp
home (pair, run info/gpus/catalog), discovery against that host, nodes.json round trip.
