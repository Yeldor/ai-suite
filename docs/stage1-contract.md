# Implementation contract — compute nodes + Visual Builder local edition

Read first: `<app folder>\docs\compute-nodes.md` (the design).
Project dir (abbrev. APP): `<app folder>` (NOT a git repo — edit carefully).
Confirmed code-review findings to fix are in
`<scratchpad>\review_findings.txt`
(numbered #1..#25; each part below says which ones it owns).

## Stage-1 changes vs. older wording below (these WIN)
This job is STAGE 1 of the design doc, built so stages 2–3 slot in: the agent's command functions must be
importable and callable in-process (each returns a dict; `run(argv) -> dict` does the dispatch; only
`if __name__ == "__main__"` prints/exits), because the stage-2 LAN host server will import it.
- Host home is `~/ai-host` (PC: `%USERPROFILE%\ai-host`), not ~/visual-builder. On first run, if
  `~/visual-builder/hf_cache.json` exists and the new home has none, copy it (saves Hugging Face calls). Remote
  hosts get the agent code in `~/ai-host/node/`. Leave the Mac's old `~/visual-builder` alone.
- `engine-start [--kind comfy] [--device ID] [--port N]`: `--kind` defaults to comfy (other kinds → error
  "not supported yet"); without --device use the host's default image device (first usable id in node.json
  assign.image). engines.json keys include the kind: {"ports": {"comfy|<device>": port}, "running": {...}}.
- Host config: `config` → node.json merged with defaults; `config-set KEY JSON` (KEY in assign, base_port,
  listen, extra_args, comfy_root, comfy_python, name). Default `assign`: {"image": [all usable GPU ids, biggest
  VRAM first], "llm": []}. `gpus` marks each device with `assigned: ["image", ...]`.
- Client side: the Mac node's agent_dir is `~/ai-host/node`; both default nodes start with device null (= host
  default). The client's per-node `device` is only a preference among the host's assigned image devices.
  VBApi.node_info() returns `gpus` = the host's assigned+usable image devices (for the picker) and `all_gpus` =
  everything detected with its assignment (so the client SEES the host's configured cards).
- Hub wording: the PC card is "Visual Builder · This computer" (the client edition's local mode); the Mac card
  is "Visual Builder · Mac Studio". Stage 2 replaces these with a Local/Host switcher.

## Hard rules (the user's)
- Everything is on demand. Nothing may keep running on the PC after the Suite closes, no background polling of
  GPUs (one-shot nvidia-smi queries when the user opens/refreshes something are fine).
- Never kill a process that isn't a ComfyUI engine we started or a ComfyUI `main.py` we verified by command line
  (the user may be running games on the RTX 5070 Ti).
- Nothing that needs a sign-in or payment is offered (keep the existing gated/openSource filtering).
- Model files must land in the models folder of the HOST that will use them, never the PC's Downloads folder.
- The user is not an expert: plain-English messages, no tracebacks in the UI.

## Machines today
- Mac Studio host: ssh `<user>@<mac name>.local`, key `~/.ssh/<key file>` (see suite.py `_mac()`), ComfyUI at
  `~/ComfyUI`, python `~/ComfyUI/.venv/bin/python` (3.12), agent dir `~/visual-builder` (already has jobs/,
  hf_cache.json, catalog.json, appspecs.json, old vb.py). Device `mps` (Apple M1 Ultra, 128 GB unified).
  ComfyUI there has been started by `~/comfy-setup/start.sh` (port 8188, pid in ~/comfy-setup/comfyui.pid).
- This PC (Windows 11) host: ComfyUI portable at `D:\ComfyUI_windows_portable` (ComfyUI dir `...\ComfyUI`,
  python `...\python_embeded\python.exe` 3.13, torch 2.14.1+cu130, templates 0.11.105 same as Mac). Models in
  `D:\ComfyUI_windows_portable\ComfyUI\models`. GPUs: NVIDIA RTX 5070 Ti 16 GB (USB4 eGPU, uuid
  GPU-aaaaaaaa-…, PCI 08:00.0), NVIDIA RTX 4050 Laptop 6 GB (uuid
  GPU-bbbbbbbb-…, PCI 01:00.0), AMD Radeon 780M iGPU (shared memory; not usable by
  this NVIDIA build), plus a virtual display adapter from a remote-desktop app (virtual — ignore). curl.exe is in System32.
  Agent home on the PC: `%USERPROFILE%\visual-builder`.

## Shared module — `APP\node\vb_common.py` (owned by PART A; PART B imports it)
Stdlib only, Python ≥3.9. Exactly these names:
- `MODEL_EXTS` tuple (".safetensors", ".ckpt", ".pt", ".pth", ".bin", ".gguf", ".onnx", ".sft")
- `FOLDERS` list: checkpoints, diffusion_models, loras, vae, text_encoders, upscale_models, controlnet,
  clip_vision, embeddings, model_patches, audio_encoders, latent_upscale_models
- `HF_RE` = re for `https://huggingface.co/<owner>/<repo>/(resolve|blob)/<rev>/<path>` (path stops at ?/#)
- `guess_folder(path: str, size: int|None = None, repo_is_lora: bool = False, pipeline_tag: str|None = None) -> str`
  fixing review #12 and #24: name rules first (lora, vae only when stem starts/ends with vae or `^ae\.`,
  controlnet/control_, upscale/esrgan/`^\d+x[-_]`, clip_vision, t5/umt5/clip_l/clip_g/text_encoder,
  embedding), then extension (.pth/.pt < 200 MB not in a LoRA repo → upscale_models, .gguf → diffusion_models),
  then repo_is_lora or pipeline_tag lora → loras, then size: < 1 GB unknown → loras, path containing
  unet/transformer/diffusion → diffusion_models, 1.5–8 GB top-level .safetensors/.ckpt → checkpoints, else
  diffusion_models.
- `target_name(repo: str, path: str) -> str`: file name to save a HF file under. basename normally;
  `<repo-name>__<basename>` when the basename stem is generic (lora, model, pytorch_lora_weights,
  diffusion_pytorch_model, adapter_model, model_fp16, unet, vae, …) or the path has sub-folders
  (fixes #4/#10/#18). Only `[A-Za-z0-9._-]` survive (others → `_`).
- `is_model_url(url: str) -> bool`: true for huggingface `/resolve/` URLs, civitai `/api/download/`, and any URL
  whose path ends in a MODEL_EXTS extension.

## PART A — host agent: `APP\node\agent.py`, `APP\node\gpus.py`, `APP\node\vb_common.py`, `APP\node\appspecs.json`
Start from `APP\mac\vb.py` (the current Mac-only helper; read it fully). Copy `APP\mac\appspecs.json` to
`APP\node\appspecs.json` (do not edit or delete anything under `APP\mac\`). Do not touch any other file.
Stdlib only; Python 3.9–3.13; must run on macOS (zsh/bash ssh), Windows (embedded python, no console), Linux.
CLI: `python agent.py [--home DIR] <command> [args]`; exactly ONE JSON object printed as the LAST stdout line;
every exception → `{"error": "<plain message>"}` + traceback appended to `<home>/agent.log`; exit code 0.
`AGENT_VERSION = 2`.
Config `<home>/node.json` (all optional): comfy_root, comfy_python, base_port (8188), listen ("127.0.0.1"),
extra_args ([]). Discovery when absent: env VB_COMFY_ROOT; if sys.executable is under `<X>\python_embeded\` →
`<X>\ComfyUI`; if under `<root>/.venv/` → root; else `~/ComfyUI`. comfy_python default sys.executable.
Templates dir: importlib.util.find_spec("comfyui_workflow_templates_json") → `<pkg>/templates`; fallback globs
(`<root>/.venv/lib/python3*/site-packages/...` and `<root>/../python_embeded/Lib/site-packages/...`).
APPSPECS = `appspecs.json` beside agent.py. MODELS = `<comfy_root>/models`. Disk checks use MODELS' drive.
Commands (all from the design doc table):
- `info` → {agent_version, host, os, python, comfy_root, comfy_version (from comfyui_version.py), templates_version,
  models_dir, disk_free}
- `gpus [--refresh]` (implemented in gpus.py, called by agent): {"gpus":[...], "torch":{...}}. Device record:
  {id, name, vendor (nvidia|amd|intel|apple|cpu), backend (cuda|rocm|directml|xpu|mps|cpu), vram_bytes,
  shared (bool), usable (bool), why (str, why not usable / note), state (ok|disabled|error|missing),
  memory_used_bytes (int|null), bind: {env:{...}, args:[...]}}. Ids: `nvidia:GPU-<uuid>`, `amd:<n>`,
  `intel:<n>`, `mps`, `cpu`. Windows: nvidia-smi (`--query-gpu=index,uuid,name,memory.total,memory.used,pci.bus_id`)
  + PowerShell `Get-CimInstance Win32_VideoController` (ConfigManagerErrorCode 22 → disabled, 45 → missing,
  other non-zero → error; skip ROOT\ virtual adapters) + registry `HardwareInformation.qwMemorySize` for non-NVIDIA
  VRAM. macOS: system_profiler SPDisplaysDataType -json + sysctl hw.memsize (shared). Linux: nvidia-smi, rocm-smi
  if present. CPU always listed (usable if torch imports; why "very slow"). Torch capability probe: run
  comfy_python with a small -c script (env CUDA_DEVICE_ORDER=PCI_BUS_ID, timeout 120 s), cache in
  `<home>/torch_probe.json` keyed by python path + torch dist-info mtime; NVIDIA usable iff cuda available and the
  device's sm arch (or a lower compute_XX PTX) is in torch.cuda.get_arch_list(). Cache the whole gpus answer
  in `<home>/gpus.json` for 10 min unless --refresh. Device binding table: see design doc.
- `engine-start --device ID [--port N]`, `engine-stop (--device ID|--port N|--all)`, `engines` — exactly as the
  design doc. engines.json in home: {"ports": {device_id: port}, "running": {"<port>": {pid, device, started}}}.
  Launch: `[comfy_python, "-s", "<root>/main.py", "--listen", listen, "--port", P, "--disable-auto-launch",
  *bind.args, *extra_args]` (+ `--database-url sqlite:///<home>/engine-<P>.db` when P != base_port), cwd=root,
  env = os.environ + bind.env, stdout/err → `<home>/engine-<P>.log`. Detached: POSIX start_new_session=True;
  Windows creationflags DETACHED_PROCESS|CREATE_NEW_PROCESS_GROUP|CREATE_NO_WINDOW (try adding
  CREATE_BREAKAWAY_FROM_JOB first, fall back without). Wait ≤150 s for GET /system_stats; if the process exits
  first → error with the last 20 log lines. Return device_name = system_stats devices[0].name.
  Adoption: if a ComfyUI already answers on the device's port: if engines.json says it is this device → already;
  on macOS with device mps and port base_port, adopt the legacy start.sh instance (find pid by port). Otherwise
  choose another free port. Stop = process TREE (Windows `taskkill /PID p /T /F`; POSIX killpg SIGTERM, 10 s,
  SIGKILL); port-listener fallback must verify the command line contains `main.py` (Windows: PowerShell
  Get-CimInstance Win32_Process; POSIX: `ps -o command= -p`). NEVER `os.kill(pid, 0)` on Windows (signal 0 is
  CTRL_C_EVENT there) — use ctypes OpenProcess/GetExitCodeProcess (STILL_ACTIVE 259).
- `catalog [--refresh]`, `status`, `install NAME..`, `add URL FOLDER|auto [FILE]`, `jobs`, `job ID`, `cancel ID`,
  `models`, `delete REL`, `disk`: as in vb.py, but fix review #1–#7, #16, #23 (agent side), plus:
  * catalog validates each appspec against THIS host's template JSON (top-level node ids exist, widget slot not
    linked); drop bad inputs; app=None if none remain; rebuild also when appspecs/index/agent version change or
    when hf_cache has errored repos and the catalog is >10 min old (#5).
  * a model counted as available only because it is installed (its repo needs a login) is flagged
    `needs_login: true` in the template's models; install() refuses such files when missing with a plain
    message (#5 second half).
  * `add URL auto` picks the folder from the catalog (a template model with that file name) else guess_folder;
    default FILE = vb_common.target_name(repo, path); dest exists with the same size as HEAD → "already
    installed", different size → error "a different file with that name is already in <folder>".
  * jobs record pid at spawn (parent writes Popen.pid); per-file lock `<dest>.lock` via O_CREAT|O_EXCL with pid
    (stale if pid dead) so two jobs never write one .part (#1/#16); install()/add() skip files a live job is
    fetching (return that job id if nothing new); disk reservation counts what live jobs still owe (#2) and the
    worker fails cleanly when free space < 10 GB; curl loop (≤6 attempts, `-C -`, `--speed-limit 10000
    --speed-time 120`, `--retry 3`) (#6); .part bigger than expected size deleted before resume, size must
    match after (#3); models() lists `*.part` rows with `partial: true`, delete() may remove a .part no live job
    holds (#7); cancel kills the worker tree incl. curl, tolerates dead pids, never overwrites `done` (#23).
  * all "Mac" wording in messages becomes host-neutral ("this computer"/"the host").
Test PART A on the PC yourself: `D:\ComfyUI_windows_portable\python_embeded\python.exe APP\node\agent.py info`,
`gpus`, `gpus --refresh`, `catalog`, `status`, `models`, `disk`, `engines`. Do NOT run engine-start, install,
or add (they start GPU processes / big downloads — the lead tests those). Do not ssh to the Mac.

## PART B — client: `APP\compute_nodes.py` (new), `APP\visual_builder.py`, `APP\suite.py`
Read suite.py, visual_builder.py, ssh_tunnel.py, vb_ui/index.html (to know what the page calls) fully first.
Do not touch other files. `import vb_common` via `sys.path.insert(0, os.path.join(APP_DIR, "node"))`.
- `compute_nodes.py`: `NODES_FILE = APP/nodes.json`, created with defaults on first load: node `mac`
  (label "Mac Studio", kind ssh, host/user/key from the same config suite._mac() uses, python
  `~/ComfyUI/.venv/bin/python`, agent_dir `~/visual-builder`, device "mps", tunnel_base 18188) and node `pc`
  (label "This PC", kind local, python = first existing of `D:\ComfyUI_windows_portable\python_embeded\python.exe`
  / other common portable/venv locations, agent_dir = APP/node, home default, device = the RTX 5070 Ti id if
  present else first usable GPU). Classes:
  * `LocalTransport.run(args, timeout)` → subprocess [python, agent.py, *args], CREATE_NO_WINDOW,
    PYTHONIOENCODING=utf-8, parse last stdout line as JSON, never raise (return {"error": ...}).
  * `SshTransport.run(...)` → ssh with BatchMode, ConnectTimeout, shell-quoted args (reuse/upgrade
    visual_builder._shq); `ensure_agent()` once per process: sha256 of node/agent.py, gpus.py, vb_common.py,
    appspecs.json vs `<agent_dir>/.agent_hash` → scp (mkdir -p first) + write hash. `tunnel(remote_port)` →
    local port tunnel_base + (remote_port - 8188) via ssh_tunnel.TunnelManager(health_path="/system_stats"),
    reusing an existing healthy one; `close_tunnels()`.
  * `Node`: id, label, kind, transport; `run(*args, timeout=60)`; `device` (persisted to nodes.json) and
    `set_device(id)`; `gpus(refresh=False)`; `engine(device=None) -> Engine` (one Engine object per device,
    cached); `engines()`.
  * `Engine`: `ensure(timeout=180) -> (ok, message)` — thread-safe; a second caller WAITS for an in-flight start
    instead of failing busy (#13); runs agent `engine-start --device`; for ssh opens the tunnel; `url`
    (http://127.0.0.1:<local port>); `stop()` (agent engine-stop --device, close tunnel); `device_name`.
  * `load_nodes() -> dict[id, Node]`.
- `visual_builder.py`: `VBApi(suite, node)`; every Mac/ssh call goes through `node.run`. Keep existing methods
  (theme_js, theme, catalog, status, install, jobs, job, cancel, models, delete, folders, add_url, hf_search,
  hf_files, open_app) with the same names, plus `node_info()` → {id, label, kind, device: <device record or null>,
  gpus: [device records], can_pick: bool (more than one usable device)} and `set_device(id)` → {ok, device} .
  `hf_files(repo, kind)` returns files with {path, size, folder (vb_common.guess_folder with repo_is_lora /
  pipeline tag), name (vb_common.target_name), url}. `add_url(url, folder, file)` accepts folder "auto".
  `open_app(name, title, outputs, app)` → suite._open_template_app(node, ...) and returns {ok} or
  {ok:false, message}. Remove the local guess_folder/FOLDERS copies in favour of vb_common.
- `suite.py`:
  * Hub: 4 cards (Bootleg Claude, ComfyUI [Mac], Visual Builder [Mac], Visual Builder · This PC). The local card
    has a GPU `<select>` filled from `SuiteApi.node_gpus("pc")` (label like "RTX 5070 Ti · 16 GB",
    "+ · 9 GB in use" when memory_used is high, unusable ones disabled with `why` as title) and calls
    `set_node_device("pc", id)`. Cards: `open_builder(node_id)`. Window ~1240 wide.
  * One Visual Builder window per node (`_builder_windows[node_id]`); re-opening a window whose catalog failed
    calls `evaluate_js("if(!window.CAT) load()")` (#14).
  * ComfyUI windows keyed by (node id, device, kind) — the ComfyUI tile = Mac node's full UI; Visual Builder
    apps open on `node.engine(node.device)`. When the last window of an engine closes, stop that engine (in a
    thread). Window title includes node label + device name for local GPUs (e.g. "· This PC · RTX 4050").
  * `_on_closing`: set `_closing`; destroy windows; stop every engine started this session (local ones
    synchronously before exit, #11); `_ensure`/engine start that completes after `_closing` stops it again.
    At startup, call the pc node's `engine-stop --all` in a background thread (orphans from a crash).
  * Downloads (#8, #15): before webview.start, patch `webview.platforms.edgechromium.EdgeChrome`
    `on_new_window_request` and `on_download_starting` (guard with try/except; read
    `.venv\Lib\site-packages\webview\platforms\edgechromium.py`): if the URL/target is a model
    (vb_common.is_model_url or model extension) and the window belongs to a node → cancel it and start
    `node.run("add", url, "auto")` in a thread, then show a short toast in that window via evaluate_js
    ("Downloading <file> to <node label> — see Visual Builder › Models"). Other new-window links keep the default
    behaviour. Set `webview.settings['ALLOW_DOWNLOADS'] = True` so generated images/videos can be saved.
  * Keep everything else (Bootleg Claude launch, Mac status, theme, mutex) working. Replace start.sh/stop.sh use
    with the node engine API.
Test PART B without opening GUI windows: `python -c` imports, `load_nodes()`, pc node `run("info")`,
`gpus()`; ssh node `run("info")` will fail until the agent is deployed — that is fine, but do not deploy it
yourself and do not start engines.

## PART C — page: `APP\vb_ui\index.html`, `APP\vb_app.js`
Read both fully plus visual_builder.py (current API). Do not touch other files. The page talks to
`window.pywebview.api` = VBApi (PART B) with these methods: theme_js(), theme(), node_info(), set_device(id),
catalog(), status(), install(name), jobs(), job(id), cancel(id), models(), delete(rel), folders(),
add_url(url, folder, file), hf_search(q), hf_files(repo, kind), open_app(name, title, outputs, app).
- Header: "Running on <label>" + device name; when node_info().can_pick, a device picker (usable devices only;
  unusable shown disabled with why) calling set_device; refresh node_info after. Device memory shown
  ("16 GB" / "shared memory").
- Fit hint per template card + sheet: biggest model file size vs device vram_bytes (non-shared): > 0.9×vram →
  "Tight on <short gpu name> — slower"; video/3D keep "Slow" hint generalized (not "Slow on Mac").
- Replace every "Mac" in UI text with the node label ("Download to <label>", "free on <label>").
- Fix review #13, #17, #19, #20, #21, #22, #23 (UI side), #25, #14 (Retry button that calls load(); expose
  `window.CAT` = the loaded catalog or null), #24 (paste-a-link folder select defaults to "auto" = "Let it
  decide"), #18 (HF Get passes file.name as the third add_url argument). Files rows with `partial: true` show as
  "Unfinished download" and can be deleted.
- `vb_app.js` #9: waitReady must also wait for ComfyUI's startup workflow restore (activeWorkflow set + graph
  stable ~600 ms, max ~60 s total); after loading the app, verify the active workflow is the `<title>.app` one and
  re-apply once if not. Keep `window.VB` API and the MaskPreview output fix.
Test PART C with a static check only (node --check if available on the JS, or parse with Python); the lead tests
it live.
