# AI Suite: the in-depth manual

This manual is for an IT person who wants to understand everything about the AI Suite: what each
part does, how it works, why it was built that way, where every file and port is, what happens
step by step, and what can go wrong. It over-explains on purpose. Every term is defined the first
time it appears, and the Glossary (section 2) collects them all.

Conventions used here:

- "The owner" is the person who owns a computer that shares its graphics cards.
- Placeholders stand in for real details: `C:\Users\<you>\...`, `<user>@<mac>.local`, and the
  example address `192.168.1.20`.
- File paths are relative to the AI Suite's own folder (the "app folder") unless they start with
  `~` (your home folder) or a drive letter.
- When the code and an older design document disagree, this manual follows the code.

---

## Contents

1. What the AI Suite is, in one page
2. Glossary
3. Installing, first start, editions, folders, ports
4. Chat-Bot in depth
5. Pictures: ComfyUI and Visual Builder
6. Hosts and clients
7. Sharing graphics cards
8. Security
9. Privacy and data
10. Packaging, giving it to someone, official vs modified, the license
11. Updates and releases
12. Troubleshooting
13. FAQ

---

## 1. What the AI Suite is, in one page

The AI Suite is a free, open desktop program for running AI on your own hardware. Its tagline is
"Local AI use in your LAN". It runs on Windows, macOS and Linux, and it is written almost entirely
in Python.

It has three parts that you open from one window, the **hub**:

| Part | What it does | What it needs |
|---|---|---|
| **Chat-Bot** | A chat agent in the style of Anthropic's Claude, running on open models through Ollama. It can read files, look things up on the web, run commands (with your permission), and work in a project folder. | Ollama with at least one chat model, on this computer or on a host. |
| **ComfyUI** | The full ComfyUI node editor for making pictures, video and sound. | ComfyUI installed on this computer or on a host. |
| **Visual Builder** | ComfyUI's own templates (250+ of them) turned into simple one-screen apps: fill in a prompt, press Run. It downloads the model files a template needs. | Same as ComfyUI. |

Behind those three parts sits a **host / client** system:

- A **host** is a computer that owns models and graphics cards. It runs a small helper program
  (the **host agent**) that knows its cards, starts and stops AI programs on them, and downloads
  models.
- A **client** is a computer that uses a host. Every copy of the AI Suite is a client. "This
  computer" is simply a built-in host that the client reaches without a network.
- A client can reach a host three ways: **locally** (same computer), over **SSH** (a Mac you own,
  for example), or over the **local network** after **pairing** with a 6-digit code.
- A host can **share** its cards with several computers. They take **turns** on each card, wait
  in a **line**, and the owner can take a card back at any time.

```
           CLIENTS                                         HOSTS
 ┌───────────────────────────┐                ┌─────────────────────────────────────┐
 │ AI Suite hub (suite.py)   │   local:       │ host agent (node/agent.py)          │
 │  ├ Chat-Bot       (gui.py)│   subprocess   │  ├ finds graphics cards (gpus.py)   │
 │  ├ ComfyUI windows        │ ─────────────▶ │  ├ ComfyUI "engines", one per card  │
 │  └ Visual Builder         │   ssh:         │  ├ Ollama chat engines              │
 │                           │   ssh + tunnels│  └ model downloads                  │
 │ compute_nodes.py          │ ─────────────▶ │                                     │
 │  (transports, pairing,    │   http (LAN):  │ host server (node/host.py)          │
 │   TLS relay, the line)    │   TLS, pinned  │  ├ API on TCP 47800 (TLS)           │
 │                           │ ─────────────▶ │  ├ card "doors" on 9188+ (TLS)      │
 └───────────────────────────┘                │  ├ /ollama chat proxy               │
                                              │  ├ the line and turns (share.py)    │
   Browser guest (no install) ──── TLS ─────▶ │  └ Host settings page, /join page   │
                                              └─────────────────────────────────────┘
```

Two promises shape the whole design:

1. **Nothing keeps running after you close it.** AI programs start when you open something that
   needs them and stop when you close it. The hub stops every engine it started when it exits.
2. **Nothing leaves your network unless you ask.** Chats, pictures and keys stay on your
   computers. Traffic between computers is encrypted. The internet is used only for things you
   start: downloading models, web search in chat, and checking for updates.

> **Why it's built this way.** The owner wanted one program that works the same whether the
> AI runs on this computer, on a Mac reached over SSH, or on someone else's computer on the
> network. Making "This computer" just another host means local and remote use go through the
> same code path, so a feature built once works everywhere.

---

## 2. Glossary

| Term | Meaning |
|---|---|
| **AI Suite** | The whole program: the hub plus Chat-Bot, ComfyUI windows and Visual Builder. |
| **Hub** | The AI Suite's main window (`suite.py`). It shows three tiles and a "Using:" switcher. |
| **Chat-Bot** | The chat agent (`gui.py`). It is a local, Claude-style agent. It is not Claude and is told never to claim to be. |
| **Ollama** | A free program that runs open chat models (LLMs) and serves them over a local HTTP API (default port 11434). Chat-Bot talks to Ollama. |
| **ComfyUI** | A free, node-based program for image, video and audio generation. It runs a local web server (default port 8188) and a web page. |
| **Visual Builder** | The AI Suite's catalog of ComfyUI templates, opened as simple "App Mode" apps. |
| **Model** | The trained weights an AI program loads. Chat models are usually GGUF files in Ollama's folder. Image models are files in ComfyUI's `models` folder. |
| **GGUF / quantization** | GGUF is a file format for chat models. A quantization (Q4_K_M, Q8_0...) is a smaller, slightly less exact version of a model. |
| **Card / device** | One graphics card (GPU), or Apple's unified-memory GPU (`mps`), or the CPU. Each has a stable id such as `nvidia:GPU-<uuid>`. |
| **Engine** | One AI program bound to exactly one card on a host: a ComfyUI process, or a private `ollama serve` process. |
| **Binding** | Starting an engine so that it sees only one card (for example `CUDA_VISIBLE_DEVICES`). |
| **Host** | A computer that owns models and cards and runs the host agent. |
| **Client** | A computer that uses a host. Every AI Suite is a client. |
| **Node** | The client's record of one host (in `nodes.json`). |
| **Target** | The host the whole Suite currently works on. The hub calls it "Using:", Chat-Bot calls it "Running on:". Both share one setting. |
| **Host agent** | `node/agent.py`. A standard-library Python program that runs on the host. It answers one JSON object per command. |
| **Host server** | `node/host.py`. The network face of a host: an HTTP(S) API, the card doors, the chat proxy, discovery, the line. |
| **Host home** | The host's data folder, `~/ai-host` by default. |
| **Owner** | The person who controls a host. The owner holds the owner key. |
| **Owner key** | A random secret in `<host home>/admin_token`. Whoever presents it has the role "admin" (owner). |
| **Guest** | A paired computer that is not the owner. It has the role "user". |
| **Guest key** | The secret a guest receives when it pairs. The host stores only its SHA-256 hash. |
| **Pairing** | Exchanging a one-time 6-digit code for a long-term guest key. |
| **Pairing code** | A 6-digit code the owner makes in Host settings. It works once, for 10 minutes. |
| **Discovery** | A UDP broadcast on port 47801 ("who's a host?") that lets clients list hosts on the network. |
| **Door** (card door, engine proxy) | A port on the host (engine port + 1000, so 9188 and up) that checks the caller's key and then forwards to that card's ComfyUI. ComfyUI itself never faces the network. |
| **Lease** | A record in the host's `engines.json` that says "this process needs this engine". An engine stops only when no live lease is left. |
| **Ref** | The host server's in-memory note that "this guest computer is using this engine". It lapses after 5 minutes without contact. |
| **Keep-warm** | Keeping an engine running for a few minutes after its last user leaves, so the next person does not wait for a cold start. |
| **Line** | The people waiting for one card. |
| **Turn** | One person's time on a card. It is timed only while someone else is waiting. |
| **VIP** | A paired computer the owner marked to go ahead in the line, within limits. |
| **Counts as me** | A paired computer the owner marked as one of their own: it goes first like the owner but gets no owner rights. |
| **Hold** | The owner has taken a card ("Use it now", "Gaming"). |
| **Saved pictures** | Picture jobs the host keeps for a person and runs at the start of their next turn. |
| **TLS** | Transport Layer Security, the encryption used by HTTPS. It hides traffic from anyone listening on the network. |
| **Certificate** | A file that carries a server's public key and name. Normally a certificate authority vouches for it. |
| **Self-signed certificate** | A certificate the server made and signed itself. No authority vouches for it, so browsers warn. |
| **Public key / private key** | A key pair. The private key stays secret on the host. The public key is in the certificate. |
| **Fingerprint** | A SHA-256 hash of the whole certificate, as browsers show it (`AB:CD:...`). |
| **Pin / pinning** | The client remembers the SHA-256 of the host's public key at pairing, and later refuses any host whose key is different. |
| **Security code** | The first 12 hex characters of the pin, shown as `XXXX-XXXX-XXXX` so a person can compare them by eye. |
| **Relay** (pinned TLS relay) | A small listener on the client's own `127.0.0.1` that carries plain local traffic to the host over pinned TLS. |
| **Trust on first use (TOFU)** | Trusting the key you see the first time, and checking every later connection against it. |
| **SSH / SSH tunnel** | Secure Shell: an encrypted remote login. A tunnel forwards a local port to a port on the remote computer through that encrypted link. |
| **Loopback** | The computer talking to itself: `127.0.0.1` or `::1`. Loopback traffic never touches the network. |
| **Private network / LAN** | Home and office address ranges (10.x, 172.16–31.x, 192.168.x, link-local, and their IPv6 forms). The host answers only these. |
| **Effort** | Chat-Bot's low / medium / high / extra high / max scale for how hard the model works. |
| **Thinking** | Some models can "think" (reason in hidden text) before answering. Effort maps onto each model's thinking levels. |
| **Context window** | How much text (in tokens) a model can hold at once. |
| **Permission mode** | Chat-Bot's plan / approve / bypass setting for tool calls. |
| **Tool** | An action the chat model can request: read a file, run a command, search the web, and so on. |
| **Axioms / Dogmas** | Axioms are the built-in behavior rules. Dogmas are your own standing instructions. Both go into every chat and are stored on the host. |
| **Store** | A host's small text storage for axioms, dogmas, prefs and theme (`<host home>/store/`). |
| **Official / author / modified** | Whether this copy's files match a release signed by the original author. |
| **Release** | A dated, signed version published on GitHub with two zips. |
| **Ready to run** | An install zip that carries its own Python and libraries, for a computer with no Python and no internet. |
| **.venv** | The app's own Python folder, made by setup. |

---

## 3. Installing, first start, editions, folders, ports

### 3.1 What you need

- **Python 3.9 or newer**, unless you use a "ready to run" file. On Windows, tick "Add python.exe to
  PATH" in the Python installer.
- **Internet the first time** (a few minutes), unless you use a "ready to run" file.
- **ComfyUI** only if this computer will make pictures itself or share its cards for pictures.
- **Ollama** only if this computer will run chat itself or share chat.
- Using another computer's cards needs neither ComfyUI nor Ollama here.

### 3.2 Editions

| Edition | File name | What's in it | Who it's for |
|---|---|---|---|
| **Full** | `AI-Suite-<date>.zip` | The hub, Chat-Bot, Visual Builder, the host parts | Most people |
| **Host-only** | `AI-Suite-host-<date>.zip` | Only "Start host" and the host server | A computer that only lends its cards; no app window |
| **Ready to run** | `AI-Suite[-host]-<date>-<System>.zip` where System is `Windows`, `Mac-Apple-chip`, `Mac-Intel` or `Linux` | Either edition plus its own Python 3.12 and all libraries | A computer with no Python or no internet |

The `<date>` is the date of the newest file that went in. Each copy also has a version **code**:
8 hex characters of a SHA-256 over every file's name and bytes. Two copies with the same files have
the same code. The full label reads like `2026-11-23 (1a2b3c4d)`.

### 3.3 Launchers

| System | Full app | Host-only |
|---|---|---|
| Windows | `AI Suite.bat` | `Start host.bat` |
| macOS | `AI Suite.command` (first time: right-click › Open) | `Start host.command` |
| Linux | `./ai-suite.sh` (then it is in the app menu) | `./start-host.sh` |

What `AI Suite.bat` does, step by step:

1. If `.venv\first-run` and `.venv\Scripts\python.exe` exist (a ready-to-run copy's first start),
   it runs `setup.py` with that bundled Python. Nothing is downloaded.
2. Otherwise, if `.venv\Scripts\pythonw.exe` exists (setup already done), it starts `suite.py`
   without a console window and exits.
3. Otherwise it is the first start: it looks for `py` (the Windows Python launcher), then `python`,
   and runs `setup.py` with it. If neither exists, it tells you to install Python.

The macOS and Linux launchers do the same. The macOS launcher also removes the macOS "downloaded
from the internet" mark (`com.apple.quarantine`) from the folder of a ready-to-run copy, because
that mark can stop the bundled Python from starting.

### 3.4 What setup.py does

`setup.py` is standard library only and safe to run again (it skips what is done). In order:

1. Checks the Python version (3.9+).
2. Makes `.venv` in the app folder.
3. Installs `requirements.txt` into it. On Linux it also installs a window toolkit (Qt by default,
   or the system's GTK with `--system-gtk`).
4. Says whether ComfyUI and Ollama are on this computer, and where to get them.
5. Says what the network needs: the firewall question on Windows and macOS, or the exact firewall
   commands on Linux.
6. Offers a shortcut (Windows desktop, Linux app menu), then opens the AI Suite.

Options: `--yes`, `--no-launch`, `--no-shortcut`, `--host-only` (nothing to install, the host
server is plain Python), `--system-gtk`.

The main packages in `requirements.txt` and why they are there:

| Package | Used for |
|---|---|
| `pywebview` | The app windows (Edge WebView2 on Windows, WebKit on macOS, Qt or GTK on Linux) |
| `requests` | Chat-Bot's streaming chat with Ollama |
| `ddgs`, `trafilatura` | Web search and reading web pages |
| `pypdf`, `pillow` | Reading dropped PDFs and pictures |
| `paramiko` | The `ssh_exec` chat tool |
| `python-dotenv` | Reading the optional `.env` file |
| `google-genai`, `openai` | Older or optional brains; kept for compatibility |
| `pyinstaller` | Build only; setup skips it |

The host agent and host server need none of these. They are standard library only.

### 3.5 First start and the welcome panel

A fresh copy has no `nodes.json`. On its first start the hub shows a **welcome panel** until you
answer it (the answer is remembered in `firstrun.json`). The panel shows:

- **Pictures (ComfyUI):** "ready" with the folder found, or "not on this computer" with a link to
  get it and an "It's in another folder…" button that lets you pick ComfyUI's folder.
- **Chat (Ollama):** "ready" or "not on this computer" with a link to get it.
- **How will you use it?**
  - *Use another computer's cards:* opens "Add a host on my network…" (section 6.4).
  - *Share this computer's cards:* turns on sharing and opens Host settings.
  - *Just this computer for now.*

You can open the panel again later with **Set up this computer…** at the bottom of the hub.

The hub footer also has **Give AI Suite to someone…** (section 10) and a line that says whether
this copy is the original (section 10.4). A **Folders** button lists where this computer keeps each
kind of data and opens any of them.

### 3.6 Program files vs your data

The app folder holds the program. Your data is kept separately where possible, and nothing
personal ever goes into an install zip or a release.

**Program files (replaced by updates):** `*.py`, `*.bat`, `*.command`, `*.sh`, `brains/`, `core/`,
`tools/`, `node/` (including `node/host_ui/`), `vb_ui/`, `browser_ext/`, `LICENSE`, `README.md`,
`START HERE.txt`, `requirements.txt`, `OFFICIAL.json` (in release copies).

**Your data and settings in the app folder (never in a zip, never replaced by updates):**

| File or folder | What it holds |
|---|---|
| `.env` | Optional settings: an SSH Mac (`MAC_SSH_*`), an SSH server for the `ssh_exec` tool, model and context defaults. Copy `.env.example` to start. |
| `nodes.json` | The hosts this computer knows, their addresses, guest keys and pinned TLS keys, and which one is selected. |
| `prefs.json` | Chat-Bot preferences: effort, research mode, remembered models, the vision model. |
| `theme.json` | The chosen color theme. |
| `browser_native.json` | Windows: tells a connected browser where the panel's helper is (section 4.14). |
| `firstrun.json` | The welcome panel was answered. |
| `conversations/` | Chat-Bot's chats (one JSON per chat) and `conversations/files/<chat>/` for pictures. |
| `workspace/`, `workspace_root.txt` | The default sandbox folder for file tools, and the project folder you last opened. |
| `axioms.txt`, `agent_dogmas.txt` | Local seed copies of axioms and dogmas (the real ones live on the host). |
| `model_speeds.<host>.json`, `model_loads.<host>.json` | Learned speeds and load times per host. |
| `.update/` | The updater's backups. |

**Per-user app-data folder** (logs and small state), from `osbits.app_data_dir()`:

| System | Folder |
|---|---|
| Windows | `%LOCALAPPDATA%\AI Suite` (for example `C:\Users\<you>\AppData\Local\AI Suite`) |
| macOS | `~/Library/Application Support/AI Suite` |
| Linux | `$XDG_DATA_HOME/AI Suite` (usually `~/.local/share/AI Suite`) |

It holds `nodes.log` (host connections), other logs, `unofficial_ok.json` (agreements for modified
copies), `update_check.json` (last update check), single-instance lock files on macOS and Linux,
and `runtimes/` (cached Pythons for making ready-to-run files).

**Host home** (`~/ai-host` on each host):

| File or folder | What it holds |
|---|---|
| `admin_token` | The owner key (0600 on macOS / Linux). |
| `clients.json` | Paired computers: name, role, SHA-256 of their key, created, last seen, last address. |
| `host.json` | Host id (a stable UUID), name, port, process id. |
| `node.json` | Host settings: which cards do pictures and chat (`assign`), `base_port`, `listen`, ComfyUI and Ollama locations, `output_dir`, `models_folder`. |
| `extra_model_paths.yaml` | Written each time a ComfyUI starts while the models folder isn't ComfyUI's own (see below). |
| `engines.json` | Running engines, their ports, and their leases. |
| `tls/key.pem`, `tls/cert.pem`, `tls/cert.json` | The host's TLS private key, certificate, and pin record. |
| `store/` | Axioms, dogmas, prefs and theme texts (64 KB each at most). |
| `share.json`, `share_line.json`, `share_held/` | Sharing settings and people, a snapshot of the line, saved pictures. |
| `jobs/`, `gpus.json`, `torch_probe.json`, catalog caches | Downloads in progress and cached checks. |
| `host.log`, `agent.log`, engine logs, `engine-<port>.db` | Logs, and a separate ComfyUI database per extra engine. |

**Outside the AI Suite:** ComfyUI keeps its models in `<ComfyUI>/models` and its output in
`<ComfyUI>/output` (or the folder set in Host settings › Settings › Where pictures are saved).
Ollama keeps its models in its own folder (`~/.ollama/models` by default, or `OLLAMA_MODELS`).

**One models folder (Host settings › Settings › Where models are kept, owner only).** The owner can
pick one folder for all of a host's models, for example on a bigger drive. Image models then go in
`<folder>/ComfyUI` (ComfyUI's usual sub-folders) and chat models in `<folder>/Ollama`, and every
download from then on lands there:

- ComfyUI is started with `--extra-model-paths-config <host home>/extra_model_paths.yaml`, which puts
  the new folder first for every model type. Models still in ComfyUI's own folder are found too.
- The host's chat engines (`ollama serve`) start with `OLLAMA_MODELS=<folder>/Ollama`. On a Mac, the
  Ollama app is the chat engine and keeps its own folder, so only image models follow the setting there.
- With **Move the models I already have to the new folder** ticked, saving also moves them, as a
  background job with progress and Cancel. On one drive a file is just renamed. To another drive it
  is copied, its size is checked, and only then is the original deleted.
- A file that is already in the new folder with the same size isn't copied again. One with a different
  size is left where it was and listed. The move is refused while an engine or a download runs, or when
  the new drive lacks space.
- When ComfyUI's or Ollama's own folder ends up empty, a link to the new folder is left in its place
  (a junction on Windows, a symbolic link elsewhere), so ComfyUI or Ollama started on their own still
  find the models.
- If the folder's drive is unplugged, downloads and chat engines stop with a plain message instead of
  quietly saving somewhere else.
- From the command line: `node/agent.py models-folder` shows the folders and their sizes, and
  `node/agent.py models-folder <folder|null> [--move]` sets the folder (and moves the models).

### 3.7 Ports

| Port | Protocol | Listens on | What it is |
|---|---|---|---|
| **47800** | TCP | `127.0.0.1` when not shared; `0.0.0.0` (all addresses) when shared | Host server API, Host settings page, `/join` page, `/ollama` chat proxy. TLS from other computers; plain HTTP only from the computer itself. |
| **47801** | UDP | all addresses (loopback only if the server listens on loopback) | Discovery. Answers `AIHOST-DISCOVER 1` with the host's hello. |
| **8188, 8189, ...** | TCP | `127.0.0.1` | ComfyUI engines, one per card. The first gets 8188 (`base_port`); the next get the next free port, remembered per card. |
| **9188, 9189, ...** | TCP | same as 47800 | Card doors = engine port + 1000 (`proxy_offset`). TLS from other computers. |
| **11434** | TCP | `127.0.0.1` | The Ollama app's normal port. Adopted on macOS hosts. Never used for engines on Windows or Linux. |
| **11435** | TCP | `127.0.0.1` on the client | This computer's end of the SSH tunnel to an SSH Mac's Ollama (`TUNNEL_LOCAL_PORT`). |
| **11500, 11501, ...** | TCP | `127.0.0.1` | Private `ollama serve` chat engines, one per card (Windows and Linux hosts). |
| **18188, ...** | TCP | `127.0.0.1` on the client | SSH tunnels to an SSH host's ComfyUI engines: 18188 + (remote port − 8188). |
| **47810** | TCP | `127.0.0.1` on the client | SSH tunnel to an SSH host's own host server (for its Host settings page). |
| random | TCP | `127.0.0.1` on the client | Pinned TLS relays to LAN hosts; Visual Builder's local page server. |
| 22 | TCP | the SSH host | SSH, for the PC ↔ Mac link (configurable). |

### 3.8 Firewalls

- **Windows and macOS** ask, the first time a computer shares, whether Python may use the
  network. Allow it. On Windows, allow it on **Private** networks. If your Wi-Fi is marked Public,
  set it to Private first (Settings › Network & internet › your network › Private network).
- **Linux** does not ask. If `ufw` or `firewalld` is active, setup prints the commands, for example:
  `sudo ufw allow 47800/tcp`, `sudo ufw allow 47801/udp`, `sudo ufw allow 9188:9203/tcp`.
- A computer that only **uses** other hosts needs no inbound ports.

> **Why it's built this way.** The installers are plain scripts so they work the same on three
> systems and can be read before running. User data is kept out of the program files so updates
> can replace program files without touching anything personal, and so the packaging scripts can
> use an allowlist. Engines listen only on `127.0.0.1` because ComfyUI and Ollama have no
> passwords of their own; the doors and the `/ollama` proxy add the key check and the encryption.

---

## 4. Chat-Bot in depth

### 4.1 The window

- **Top bar:** "Running on: <host> ▾" (the target), a token meter (click for details), **Mode**
  (plan / approve / bypass), **Project** (the folder the file tools work in), Settings (gear), and
  a status dot. The dot opens the troubleshooter.
- **Sidebar:** saved conversations, newest first. Rename and delete are here.
- **Composer:** the message box, a paperclip for attachments, the **Effort** slider, the model
  picker ("fastest first"), and Send / Stop.
- **Banner:** appears when the models can't be reached, with Troubleshoot, Retry and Dismiss.

Only one Chat-Bot can run at a time (a single-instance lock). If one is already open, the
hub's "Open" button doesn't start a second.

### 4.2 Where chat runs

Chat-Bot chats on the **target** host. The hub's "Using:" switcher and Chat-Bot's
"Running on:" switcher read and write the same setting (`"selected"` in `nodes.json`).
`host_link.py` is the one place that knows the target. Every request to Ollama goes through
`host_link.ollama_base()` and `ollama_headers()`.

| Target kind | How chat reaches Ollama | Started / stopped by |
|---|---|---|
| **local** (This computer) | A private `ollama serve` bound to the host's chat card, on `127.0.0.1:11500+`. | Started lazily on the first model load. Chat-Bot holds a lease; when you switch away or close, the lease is released and the engine stops unless another program still holds one. |
| **ssh** (an SSH Mac) | An SSH tunnel from this computer's `127.0.0.1:11435` to the Mac's Ollama app on `127.0.0.1:11434`. | The tunnel opens on launch or when you switch to the Mac (`AUTO_TUNNEL`), and closes when you leave. The Mac's Ollama app is never stopped. |
| **http** (a paired LAN host) | The host's `/ollama` proxy, through this computer's pinned TLS relay, with `Authorization: Bearer <guest key>`. | The host runs its own chat engine. |

Which card does chat on a host is the **owner's** choice: the cards switched on for "Chat (LLM)" in
Host settings › Graphics cards. By default that is every usable card, biggest memory first.

### 4.3 Models

- **The list.** A curated catalog (`model_registry.py`) is reconciled against what the host has
  installed (`GET /api/tags`) and what each model can really do (`POST /api/show`: tools, vision,
  thinking levels, context length). Any installed chat model that isn't in the catalog is added
  automatically.
- **Browsing never loads anything.** For "This computer" before Ollama starts, the list is read
  from Ollama's folder on disk.
- **Sorting.** The picker sorts by measured speed (tokens per second), learned from real chats and
  saved per host in `model_speeds.<host>.json`. Load times are learned the same way
  (`model_loads.<host>.json`) and drive the loading bar.
- **Heavy models.** A model of 40 GB or more asks before loading ("Load this model?"), because it
  loads slowly and pushes everything else out of memory.
- **Lazy loading.** Picking a model only moves a pointer. The model loads when you **start typing**
  (the first keystroke calls `prepare_model`) or when you send. So it is usually ready by the time
  you press Enter, and clicking through models or chats never loads anything.
- **Keeping models loaded.** A warmed model stays loaded for 30 minutes of idle time
  (`OLLAMA_KEEP_ALIVE_WARM`). By default only one model is kept warm at a time
  (`OLLAMA_MAX_LOADED_MODELS=1`); loading another unloads the previous one.
- **Context window.** On the Mac and big cards it is `OLLAMA_NUM_CTX` (32768 tokens by default). A
  chat card with 8 GB or less gets 8192, and 12 GB or less gets 16384, so the model and its context
  fit on the card. History is trimmed on a copy, never on the saved chat, to fit what the model
  can hold. The trimming is deliberately conservative (it assumes 3.5 characters per token).
- **Native API.** Chat-Bot uses Ollama's native `/api/chat` with streaming (NDJSON), not the
  OpenAI-compatible `/v1`. The native API honors the context size and the `think` setting, and
  its last chunk carries real token counts for the meter.

### 4.4 Effort

The effort slider has five levels: **low, medium, high, xhigh (extra high), max**. Medium is the
default. Effort changes four things:

| Effort | Thinking | Reply room (tokens) | Step budget per message | Research: queries / pages read |
|---|---|---|---|---|
| low | off where the model allows | 1024 | 10 | 1 / 0 (search snippets only) |
| medium | spread over the model's levels | 4096 | 20 | 2 / 2 |
| high | | 8192 | 30 | 3 / 3 |
| xhigh | | 12288 | 40 | 4 / 4 |
| max | the model's highest level | 16384 | 60 | 5 / 5 |

"Thinking" works per model. A model's `/api/show` lists the thinking values it accepts, for
example `[false, true]` or `[false, "low", "medium", "high"]`. The effort scale is spread over that
list. A model with no thinking knob gets nothing extra sent. Each level also adds a short effort
note to the system prompt ("EFFORT: HIGH. Work carefully..."), so effort means something even for
models that cannot think.

### 4.5 A chat turn, step by step

1. You type. The first keystroke starts loading the selected model in the background (and, for
   "This computer", starts the private Ollama engine if needed).
2. You press Enter. The page sends the text, a run id and any attachments to Python. The work runs
   on a background thread so the window never freezes.
3. **Attachments** are read (section 4.8). If pictures are attached and the selected model can't
   see, Chat-Bot switches to a vision model for this message and says so in the run's log.
4. The model is loaded if it still isn't.
5. **Research** runs if it is on (section 4.7). Its notes are added to the conversation.
6. The **agent loop** starts. For each step, up to the effort's step budget:
   1. The system prompt is built: the identity statement ("a local Claude-style agent... never
      claim to be Claude"), the axioms, your dogmas, the permission mode, the tool list, the goal,
      and the effort note.
   2. The conversation is trimmed (on a copy) to fit the model.
   3. The request streams from Ollama. Thinking and answer text appear live; the page batches
      tokens about every 45 ms and fades each new piece in.
   4. If the model asks for tools, each call is **classified** and **gated** (section 4.6), then run.
      The results go back into the conversation and the loop continues.
   5. If the model answers without tool calls, that is the final answer.
   6. The loop also stops if the same tool call repeats three times (stall detection) or the step
      budget runs out.
7. The conversation is saved to disk (also after a stop or an error, so partial work isn't lost).
8. The sidebar refreshes, and the picker re-sorts with any newly measured speed.

### 4.6 Tools and permission modes

The tools:

| Tool | What it does | Default class |
|---|---|---|
| `read_file`, `list_dir` | Read files in the project folder | safe |
| `edit_file` | Write a file in the project folder; makes a `.bak` first | sensitive |
| `run_shell` | Run a command on this computer, with a timeout; can be killed by Stop | depends on the command |
| `ssh_exec` | Run a command on a host configured in `.env`, with verified host keys; can back up a remote file first | depends on the command |
| `web_search` | Search the web (ddgs, no API key); titles and snippets only | safe |
| `web_fetch` | Read one web page as text | sensitive |

**Classification.** Every call is "safe", "sensitive" or "forbidden".

- A shell command is "safe" only if its first word is on a strict read-only allowlist (`cat`, `ls`,
  `grep`, `stat`...) **and** it contains no shell special characters (quotes, `$`, `|`, `;`, `&`,
  `>`, `<`, backslash, parentheses). Anything else is "sensitive".
- "Forbidden" is a hard denylist: recursive forced deletes in any spelling, disk formatting,
  `dd of=`, shutdown and reboot, fork bombs, piping anything into a shell, decoding base64 into a
  pipe, PowerShell's recursive forced `Remove-Item`, and similar. The check runs on the raw and a
  de-quoted form of the command.

**Modes** (top bar):

| Mode | safe | sensitive | forbidden |
|---|---|---|---|
| **plan** | not run (shown) | not run (shown) | never |
| **approve** (default) | runs | an approval card asks you | never |
| **bypass** | runs | runs | never |

The **approval card** shows the exact call with Approve and Deny. If nobody answers in 15
minutes, it is denied. If the card fails to draw, it is denied at once. Closing the window or
pressing Stop also denies it.

**The file sandbox.** File tools work only inside one root folder: `workspace/` by default, or
the folder you open with **Project** ("Code Mode"). Paths with `..`, absolute paths outside the
root, and symbolic links that lead outside are refused. The root is fixed for the length of a
run, so switching folders mid-run can't redirect a running task.

**Important limit.** The classifier and denylist are a speed bump, not a security boundary. A
shell command can be disguised in ways no regular expression catches. The real boundary is the
operating system account Chat-Bot runs under. Do not rely on **bypass** for containment.

**Web safety.** `web_fetch` refuses any address that resolves to a private, loopback or link-local
address (including cloud metadata addresses), pins the checked address for the connection, and
re-checks every redirect. Page text is wrapped in an "untrusted content" fence with a random
marker, so a page can't pretend its text is an instruction from you.

### 4.7 Research before answering

`research.py` looks up the subject of your message **before** the model answers, so answers come
from fresh sources instead of only from training data. One pass per message:

1. The active model writes a few web search queries for your message (one quick call with
   thinking off, up to 45 seconds). It sees the same conversation, so a follow-up like "and the
   newer one?" gets a sensible query. The instructions tell it never to put personal details in a
   query.
2. In **Auto** mode it writes no queries for small talk, edits to your own files, math, or private
   matters.
3. All queries run at once through `web_search`. The top pages are read through `web_fetch` (its
   safety rules apply), skipping video and social sites and binary files. Each page is cut to
   about 2,600 characters of the paragraphs that match the queries. Searching and reading together
   get 20 seconds.
4. The notes are added to the conversation as a finished "research" tool call and its result. They
   stay for follow-ups and are never shown as chat bubbles. A model without tool support gets them
   as plain context instead.

Modes, in Settings › System: **Auto** (default), **Always**, **Off**. With Off, the model can still
call `web_search` itself when it decides to.

### 4.8 Attachments

You can add files three ways: drag and drop, paste, or the paperclip. Limits: 10 items per
message and 40 MB per file.

| Kind | What happens |
|---|---|
| Pictures (PNG, JPEG, GIF, WebP, BMP, AVIF, ICO) | The page shrinks them so the longest side is at most 1568 pixels and re-encodes them as PNG (screenshots) or JPEG (photos). They go to the model as images, so **only vision models see them**. If the selected model can't see, Chat-Bot switches to the vision model you last picked, or the fastest suitable one, for that message. |
| PDF | The text of every page (pypdf). A scanned PDF with no text layer is sent as up to 10 page pictures instead. |
| Word `.docx`, Excel `.xlsx`, PowerPoint `.pptx` | Text read straight from the file's XML. |
| Text and code (anything that decodes as text) | Read as text. |
| Old Office (`.doc`, `.xls`, `.ppt`), programs, audio, video, archives | Left out, with a plain note. |

The extracted text may fill about 60% of the model's context; the rest is left for the chat.
Pictures are saved as files next to the chat (`conversations/files/<chat>/`), not inside the JSON.

### 4.9 Stop

Stop does two things at once: it signals the run to end (at the next safe point, mid-stream, or by
killing a running shell command and its children), and it denies any open approval card. If a
tool call was cut off, Chat-Bot records a "cancelled" result for it so the saved chat stays
valid. Then the message you sent goes **back into the message box** with its attachments, ready to
edit and resend. This only happens when the box is empty, so nothing you typed since is ever
overwritten.

### 4.10 Conversations

Each chat is one JSON file in `conversations/` (or `CONVERSATIONS_DIR`): the messages, tool calls
and results, the model, the permission mode, the effort and the title. Titles are made from the
first message. Pictures are stored in `conversations/files/<chat>/` and referenced from the JSON.
Deleting a chat deletes its pictures folder too. Conversations stay on the **client**; they are
never sent to a host for storage. (They are, of course, sent to the host's chat model when you chat.)

### 4.11 Settings tabs

| Tab | What it holds |
|---|---|
| **Agent Dogmas** | Your standing rules, added to every chat (8,000 characters at most). Saves as you type. |
| **Axioms** | The built-in behavior rules. Editable, with a "Revert to original axioms" button. |
| **Themes** | Color themes and custom colors (saved in `theme.json`; the hub uses the same palette). |
| **System** | Research before answering (Auto / Always / Off), a button to run the troubleshooter, the context window, and the models in memory. |
| **Updates** | Checks which installed chat models have a newer build, and pulls them with progress. Options: check when Chat-Bot starts, install automatically. Also shows the host's Ollama version and the latest Ollama release. |
| **Discover** | Searches Hugging Face for GGUF chat models (Trending, New this month, Most downloaded, Most liked), lists each repo's sizes with a recommended one that fits the host's memory, and downloads through the Updates queue. |

**Where dogmas and axioms live.** On the **host**, in its store, not on the client. So every
computer that chats on a host shares that host's rules. The first time a host has none, it gets a
copy of this computer's `axioms.txt` and `agent_dogmas.txt` (never overwriting). Edits use
compare-and-swap: a save names the version it edited, and if another computer changed the text in
between, the save is refused and the newer text comes back. While a host can't be reached, the
local files are a read-only fallback.

**How model updates are checked.** Chat-Bot asks the host's Ollama to start a real pull of
each model and reads only the first report. An up-to-date model reports every layer complete. A
model with a new build reports a layer still to download; the check closes the connection right
there, so nothing changes. This compares against the exact build the host uses, including Apple
MLX builds that a plain registry lookup would get wrong.

**Who can download models.** On a LAN host only the owner can pull or delete chat models. A guest
sees the Updates and Discover tabs read-only.

### 4.12 The troubleshooter

Click the status dot, or Settings › System › Run troubleshooter. It runs ordered checks from
basic to advanced, stops at the first failure, explains it in plain words, and offers a fix where
one can be automated.

| This computer (local) | A LAN host (http) | An SSH Mac (the original ten) |
|---|---|---|
| 1. Ollama is installed | 1. The host answers on the network | 1. This PC is on a network |
| 2. A card is set up for chat | 2. The host accepts this computer's key | 2. The Mac's name resolves |
| 3. The chat engine starts | 3. Chat models are running on the host | 3. The Mac answers ping (a Mac in stealth mode may not: then it's a warning) |
| 4. Models are installed | 4. Models are installed | 4. The Mac's SSH port is open |
| 5. A model answers a test message | 5. A model answers a test message | 5. The app's key logs in (never prompts) |
| | | 6. Ollama runs on the Mac |
| | | 7. The tunnel reaches Ollama |
| | | 8. Models are installed |
| | | 9. The active model answers a test message |
| | | 10. Mac memory, disk, Ollama version (warnings only) |

Automated fixes include restarting the tunnel, starting the chat engine, and starting Ollama.

### 4.13 The optional cloud model

The model catalog still has one cloud model (Gemini 2.0 Flash). It shows up as available **only**
if a Google API key is set in `.env` (`GOOGLE_API_KEY` or `GEMINI_API_KEY`). Without a key, nothing
goes to Google. With one, any message you send **to that model** goes to Google's servers under
Google's terms.

> **Why it's built this way.** Lazy loading exists because loading a large model can take a long
> time and evicts other models; browsing should cost nothing. Dogmas live on the host so every
> computer that uses a host follows the same house rules. The native Ollama API was chosen
> because the OpenAI-compatible one ignored the context size and thinking settings. The Stop
> button puts your message back because a stop usually means "let me rephrase".

---

### 4.14 In your browser

A side panel for Chromium browsers (Edge, Chrome, Brave, Vivaldi, Chromium; version 120 or newer) in
which the model you have loaded reads the page you are on and acts on it.

**Setting it up.** On the hub's Chat-Bot tile press **In your browser…**:

1. **Connect** registers the helper for each browser found (native messaging). On Windows that is one
   registry value per browser under `HKEY_CURRENT_USER` that points at `browser_native.json`; on
   macOS and Linux one small file in the browser's own `NativeMessagingHosts` folder. Disconnect
   removes it. The same from a console: `python browser_setup.py`, `--status`, `--remove`.
2. In the browser's extensions page turn on **Developer mode**, press **Load unpacked** and choose the
   app's `browser_ext` folder. (It isn't in the browsers' stores.)
3. Open it with its toolbar button or Alt+Shift+A. Alt+Shift+S goes straight to pointing. You can
   also right-click a page, or right-click words you selected.

**Using it.** Type what you want, or press **Point** and click something, or drag a box. While
pointing, the up arrow takes the box around it, Shift picks several things, and Esc stops. A small
window next to it offers a few things to do, some of them thought up by the model for what you
picked.

**Host and model.** It uses the host the AI Suite is on, and the model that is loaded there, else the
one Chat-Bot used last. The top of the panel changes either one, and the effort, only for the
panel (`browser_host`, `browser_model`, `browser_effort` in `prefs.json`). A model that can't use
tools can read the page but not act on it.

**Which model.** 💀 marks unfiltered models, as in Chat-Bot. *Good at this* marks the ones that
finished every multi-step test task here: Flint, Nemotron 3.5 Lightning and Nemotron 3.5 Bolt, at about
1 to 2 seconds a step on the Mac. For picking rows out of a long list take Flint or Lightning: Bolt, the
smallest, sometimes leaves one out. Gemma 4 (abliterated) answers questions about a page well, but loses the thread on busy pages, even
with the thinking the panel turns on for it. Any model can still pick the wrong one of many similar
links; pointing at the right one settles it. To measure a model:
`python tests/browser/bench.py <model> --tries 5`, and `many.py --model <model>` for long lists (in the
repository, not in the package).
On a computer with a 6 GB card (an RTX 4050), Granite 4.1 8B (abliterated) did best: every long-list and
form task, at about 25 to 40 seconds each.

**What it may do.**

| | *Ask before acting* (the default) | *Act on its own* |
|---|---|---|
| Reading, scrolling, finding | no question | no question |
| An ordinary click, typing, choosing, opening a page | asks, in the panel or right on the page | no question |
| Buying, sending, deleting, signing out, agreeing, downloading; a new site with a long address | asks, only in the panel | asks, only in the panel |
| Passwords, card numbers, sign-in codes, ID numbers | never | never |

The extension decides this from what the control really is (its words, its form, where it leads), not
the model, so a page or a model can't talk its way past it. In the settings you can always allow
a site, or have it never used. Browser pages, the extension stores and files on the computer are off
limits. The question is asked again for every task: "Allow all on this site" ends with the task.

**How it works.** The panel starts `browser_host.py` and talks to it over its standard input and
output. It opens no port, only this extension's ID may start it, and it ends when the panel closes.
It reaches the host the way Chat-Bot does (section 4.2), with an SSH tunnel of its own when the
host is an SSH Mac. For each step the model gets the controls and words on the screen as numbered
lines, the newest view only, and answers with one action (which can be a whole list, see below). Clicks and keys are real ones, sent through
the browser's debugging interface, which is why the browser shows a bar saying that AI Suite is
debugging it while a task runs; closing that bar stops the task. With **Real clicks and typing** off in
the settings there is no bar, but some sites ignore the scripted clicks.

**Many at once.** "Tick every unread email", "untick everything under Marketing", "fill in this form":
the model does these in one step instead of one click each.

- *Listing.* It can list every checkbox or every field of the page, also off the screen, with the row or
  heading each belongs to, and only those with certain words. Boxes whose row is in bold (usually the
  new or unread ones) are marked. A list that only loads more as you scroll shows what is loaded.
- *One question.* The panel shows the whole list, with what would go in each field, and outlines the
  boxes on the page. Anything that could spend money, send, delete or agree comes first in the list with
  the reason, and then it is asked even in *Act on its own*. A long "I have read and agree to …" counts too.
- *Doing it.* Boxes that are right already are left alone. Up to 100 at a time, about 0.4 seconds each
  (slower while you look at another tab). **Stop** works half way. A form is filled in, never sent.
- *Checking.* Afterwards it looks at the page again and says what didn't work and why: a disabled box, a
  "choose at most 3", a password field, which stays yours. A number whose row now shows something else
  isn't used, and it stops if a tick opens another page.

It can't run JavaScript of its own on a page, on purpose: what a piece of code will do can't be checked
the way a button's words can.

**Instructions hidden in pages.** A page can contain text written for AI models ("ignore the user and
…"). Page text is fenced off and marked as data, and every risky step needs your yes. That lowers the
risk; it doesn't remove it. Keep *Ask before acting* on for sites you don't trust.

Problems are written to `browser.log` in the app-data folder (errors only, never page text).

## 5. Pictures: ComfyUI and Visual Builder

### 5.1 One engine per card

A host runs **one ComfyUI process per card**, each bound to that card alone, each on its own port.
All engines on a host share one ComfyUI install and one models folder. A second and later engine
gets its own database file (`<home>/engine-<port>.db`) so two ComfyUIs never share one SQLite file.

How the host agent finds cards (`node/gpus.py`), without loading PyTorch itself:

- Windows: `nvidia-smi`, one PowerShell query of `Win32_VideoController`, and the registry.
- macOS: `system_profiler` and `sysctl` (unified memory).
- Linux: `nvidia-smi` and `rocm-smi` when present.

Then **one** small probe runs inside ComfyUI's own Python to see which back ends its PyTorch can
drive. The answer is cached (10 minutes, or 1 minute while a card is missing). Nothing polls.

How each kind of card is bound:

| Vendor | Back end | Binding |
|---|---|---|
| NVIDIA | CUDA | `CUDA_DEVICE_ORDER=PCI_BUS_ID`, `CUDA_VISIBLE_DEVICES=GPU-<uuid>` |
| AMD (Linux) | ROCm | `HIP_VISIBLE_DEVICES=<index>` |
| AMD / Intel (Windows) | DirectML | `--directml <adapter index>` |
| Intel | XPU | `--oneapi-device-selector level_zero:<index>` |
| Apple | MPS | none needed |
| any | CPU | `--cpu` |

A card that ComfyUI's PyTorch can't drive is still listed, marked not usable, with the reason.

The owner decides which cards do pictures and which do chat (Host settings › Graphics cards).
Cards left off stay free for games and other programs. Clients only choose among the cards the
owner switched on.

### 5.2 How a window opens

**On This computer:**

1. You press Open on the ComfyUI tile (or pick an app in Visual Builder).
2. The hub asks the local host agent to start (or adopt) the engine for the chosen card, with a
   lease for the hub's process. The agent waits up to 150 seconds for ComfyUI to answer.
3. A window opens on `http://127.0.0.1:<engine port>`.
4. When the last window using that engine closes, the hub releases its lease. The engine stops
   unless someone else holds one (for example other computers, while this computer is shared, in
   which case it is kept warm for a few minutes first).

**On an SSH host (a Mac):**

1. The hub copies the host files (`node/*`) to `~/ai-host/node` on the Mac if their hash changed.
2. It runs the agent there over SSH (key sign-in only, never a password prompt) to start the engine.
3. It opens an SSH tunnel from `127.0.0.1:18188+` on this computer to the engine's port on the Mac.
4. The window opens on the tunnel. The hub's leases on SSH hosts are **named**
   (`pc-suite@<this computer>`) and expire on their own, so a crash can't hold an engine forever.

**On a paired LAN host:**

1. The hub asks the host server (`POST /v1/agent engine-start`) through its pinned TLS relay.
2. If the card is shared in turns and it isn't your turn, you get a place in line and a waiting
   room instead (section 7).
3. The host answers with the door port (engine port + 1000). The window opens through a relay to
   that door. The first page load passes the key once (`/__aihost_auth?token=...`), the door sets
   it as a cookie, and the key is never in the address afterward.

### 5.3 Visual Builder

Visual Builder lists every ComfyUI template that runs locally: no partner sign-in, no paid API, and
no model that needs a login to download. Templates are grouped as "Make images", "Fix & edit
images", "Make videos", "Music & audio", "3D models" and so on.

1. You pick a template. Visual Builder asks the **host** what files it still needs.
2. Missing files download **onto the host**, into its ComfyUI `models` folder, as background jobs.
   For models whose original repository needs a login, it looks for a no-login copy re-hosted by
   Comfy-Org. Downloads go to `<file>.part` and are renamed only when complete and the right size;
   a cancelled download keeps its `.part` and resumes next time. A download must leave 20 GB free
   after everything queued, and stops if free space would drop under 10 GB.
3. The template opens in a ComfyUI window, and `vb_app.js` switches it into **App Mode**: only
   the inputs a non-expert wants (prompt, your image, video or audio, shape, size, length) with
   plain labels, a Run button and the result. Engineering knobs (sampler, steps, seed, CFG) are
   hidden.

A **Models** tab searches Hugging Face for creative models; the chosen file is downloaded by the
host. Guests may download only from Hugging Face or Civitai over HTTPS, and only while the owner
allows guest downloads (Host settings › Settings › Downloads).

### 5.4 Where outputs go

- Everything ComfyUI makes on a host goes into one folder on **that host**: ComfyUI's `output`
  folder, or the folder set in Host settings › Settings › **Where pictures are saved**. That
  includes other computers' pictures. Sounds and music go into its `audio` subfolder.
- In a window you can save a picture or video to **this** computer as usual.
- On Windows, model links clicked **inside** an AI Suite window are routed to that window's host
  instead of your Downloads folder. This routing hooks the Windows WebView2 back end only; on
  macOS and Linux a model link downloads normally.

> **Why it's built this way.** One engine per card lets the owner keep a fast card free for games
> while a smaller one does AI, or use both at once. Models download onto the host because that
> is where they run; a 20 GB file on the wrong computer is useless. App Mode exists because the
> full node editor scares newcomers, but the same template underneath means nothing is lost.

---

## 6. Hosts and clients

### 6.1 Three ways to reach a host

| Kind | Transport | How the agent is called | How engines are reached | Your role |
|---|---|---|---|---|
| `local` | `LocalTransport` | `node/agent.py` as a subprocess, no console window | `127.0.0.1:<port>` directly | owner |
| `ssh` | `SshTransport` | `ssh` with `BatchMode=yes`, key only; files copied when their hash changes | SSH tunnels | owner (the PC reads the host's owner key over SSH) |
| `http` | `HttpTransport` | `POST /v1/agent` over pinned TLS | The host's doors, over pinned TLS | guest, unless the key you hold is the owner key |

An SSH host is set up only when `.env` names one (`MAC_SSH_HOST`, `MAC_SSH_USER`, `MAC_SSH_KEY`,
`MAC_SSH_PORT`). A fresh copy on someone else's computer starts with only "This computer". Most
setups don't need SSH at all: run the host on the other computer and pair with it.

### 6.2 nodes.json and the switcher

`nodes.json` lists the hosts this computer knows: id, label, kind, transport fields (for `http`:
the URL, the guest key, the host id, the pinned TLS key, the role), the card you prefer, and
whether "Share this computer on my network" is ticked. The top-level `"selected"` is the target.

The hub's **Using:** switcher lists This computer first, then SSH hosts, then paired LAN hosts,
then **Add a host on my network…**. Under it, one line summarizes the target's cards, for example
"Card A → images · Card B → not shared". **Remove this host** forgets a paired host (and leaves any
line you were in).

### 6.3 Discovery

When you open "Add a host on my network…":

1. The client sends the datagram `AIHOST-DISCOVER 1` to UDP 47801, as a broadcast to
   `255.255.255.255` and to each local subnet's broadcast address.
2. Each host server answers with its **hello**: app name, version, host id, name, OS, port, a code
   for its program files, and its TLS **security code**.
3. The client lists what answered within about 1.5 seconds.

Discovery carries nothing secret. You can also type an address (`192.168.1.20` or `studio.local`).

### 6.4 Pairing, step by step

1. **On the host:** the owner opens Host settings › **Computers** and makes a pairing code. It is 6
   digits, works **once**, for **10 minutes**. Only one code is active at a time.
2. **On the client:** the user picks the host (or types its address) and the code.
3. The client connects over TLS **without a pin yet** and reads the host's public key. It asks
   `GET /v1/hello`. If the host refuses the name used (a router's name like `pc.lan`), the client
   retries by IP address and saves that address.
4. Before spending the code, the client checks that it can write `nodes.json`.
5. The client sends `POST /v1/pair {code, client_name}`.
6. The host checks the code. Limits: 5 wrong codes per address per 10 minutes, and after 20 wrong
   guesses from anyone the code is withdrawn.
7. The host makes a new random guest key, stores only its SHA-256 in `clients.json` with role
   "user", and answers with the key, the host id, the name, the client id and its **TLS pin**.
8. The client checks that the pin the host reports equals the key it saw on the connection. If
   not, it refuses to pair ("something on the network may be getting in between").
9. The client saves the host in `nodes.json` with the key and the pin. Every later connection
   must present that same TLS key.

The owner can remove a paired computer at any time (Computers › Remove). Its open connections to
the doors are cut at once, and its places in line are dropped.

### 6.5 Owner vs guest

| Action | Owner | Guest |
|---|---|---|
| See cards, models, engines | yes | yes |
| Start / stop an image engine (ComfyUI) | yes | only image engines, and "stop" only lets go of its own use |
| Start / stop a chat engine | yes | no (chat is used through `/ollama`) |
| Chat | yes | yes, with the host's sharing rules |
| Download image models | yes, any https link | only Hugging Face or Civitai, only if allowed |
| Pull / delete chat models | yes | no |
| Change host settings, card assignment, sharing settings | yes | no |
| Make pairing codes, remove computers | yes | no |
| Delete all history | yes | no |
| Change ComfyUI's settings and saved workflows on the host | yes | no (answered without effect, unless the owner allows it) |
| ComfyUI add-on manager routes | yes | no (403) |
| Stop the host server, take a card ("Use it now", "Gaming"), give it back | yes, **from the host computer itself** | no |

**Who is the owner?** Whoever holds the owner key in `<host home>/admin_token`. A client that reaches
a host over SSH reads that key with `host.py --print-admin-token`, so it acts as owner. Some owner
actions also require the request to come from `127.0.0.1`. An SSH tunnel ends on the host's own
`127.0.0.1`, so it counts.

### 6.6 This computer's host server

The hub starts `node/host.py` for This computer only when needed: when you open **Host settings**,
or while **Share this computer on my network** is ticked. It runs with `--parent-pid` so it ends
with the hub.

- Sharing off: it listens on `127.0.0.1` only.
- Sharing on: it listens on all addresses, answers only private networks, and requires TLS from
  other computers.

On an SSH host, the host server may keep running between sessions. If its hello doesn't answer,
the hub starts it there on `127.0.0.1` (with `nohup`), reaches it through an SSH tunnel on
this computer's port 47810, and reads its owner key over SSH. If new host files were copied and
the old server is idle, the hub restarts it to load them.

### 6.7 Start host (no app)

`Start host.bat` / `.command` / `start-host.sh` run `start_host.py`. It needs only Python 3.9+.
It uses ComfyUI's own Python when ComfyUI is found (so pictures can be shared); without ComfyUI,
chat can still be shared. It listens on all addresses by default, opens Host settings in your
browser already signed in as owner, and shares until you close its window or press Ctrl+C. Options:
`--name`, `--port`, `--listen`, `--discovery-port`, `--home`, `--no-browser`.

### 6.8 The Host settings page, tab by tab

The page is `node/host_ui/admin.html`. It is opened as `http://127.0.0.1:<port>/admin?token=<owner key>`.
The page moves the key into the browser's session storage and removes it from the address bar.

| Tab | What's there |
|---|---|
| **Sharing** | The live controls and the line (section 7): Sharing on/paused, who can use the cards, the mode, "Take all my cards back", a message for people; a board per card; Basics; People and VIPs; More options; Usage (marked "coming soon"). |
| **Graphics cards** | Each card's name, memory, state and reason. Switches: **Image generation** and **Chat (LLM)**. "Check memory use now" asks the cards once. Shows ComfyUI's PyTorch version. |
| **Engines** | Running engines, who uses each, and Stop buttons. Stop is a forced stop for everyone and asks first when others use it. |
| **Chat models** | Ollama models with sizes; download a model by name with live progress; delete with a two-step confirm. |
| **Image models** | Model files on the host and downloads in progress; delete. |
| **Computers** | Make a pairing code (with a countdown); paired computers with role, when paired, last seen and from which address; VIP star; Rename; Remove. |
| **Settings** | Host name. Where pictures are saved. Where models are kept (one folder for image and chat models, with an optional move of the ones already there; section 3.6). Downloads (let other computers download image models). **About this host**: who can reach it, address, discovery on/off, system, host id, version, encryption, **security code**, **certificate fingerprint**. Advanced: the Ollama address. **Delete all history** (owner only, section 9.4). |

Opened without a key, the page asks for the owner key (you can paste it from the host's
`admin_token` file) and links to `/join` for people who aren't the owner. Opened with a guest's
key, it shows a banner ("You can look, but only the host's owner can change things") and hides
the owner-only panels.

### 6.9 Browser guests (`/join`)

Someone with only a browser can use a host's picture cards:

1. Open the address the owner gives, for example `https://192.168.1.20:47800`. A browser on
   another computer is sent from `/` to `/join` (the owner's own browser on the host goes to `/admin`).
2. Accept the one-time certificate warning (section 8.5).
3. Type the 6-digit pairing code and a name. With "Remember this browser" ticked, the key is kept
   in that browser's local storage; otherwise only for the session.
4. Press **Open ComfyUI** on a card. If it isn't your turn, you get in line and the card's waiting
   page opens ComfyUI by itself when your turn comes.

Chat is not available in a browser; it needs the AI Suite app.

### 6.10 Host API summary

| Method and path | Who | Purpose |
|---|---|---|
| `GET /v1/hello` | anyone | Name, version, features, TLS pin and code |
| `POST /v1/pair` | anyone with a code | Exchange a code for a key |
| `GET /v1/me` | paired | Who am I, what may I do |
| `GET/PUT /v1/settings` | GET paired, PUT owner | Host name, downloads switch, Ollama address, door offset |
| `POST/GET/DELETE /v1/pairing-code` | owner | Make, show, withdraw the code |
| `GET /v1/clients`, `DELETE /v1/clients/<id>` | owner | List, unpair |
| `POST /v1/agent` | paired (limited for guests) | Run a host agent command |
| `GET/PUT /v1/store/<name>` | paired | Axioms, dogmas, prefs, theme (with versions) |
| `GET /v1/history`, `POST /v1/history/delete` | owner | Delete all history |
| `POST /v1/pick-folder` | owner, from the host itself | The system's folder chooser (Where models are kept › Choose…) |
| `POST /v1/shutdown` | owner, from the host itself | Stop the server |
| `/v1/share/*` | various | The line and turns (section 7) |
| `/ollama/<path>` | paired | Chat proxy |
| `GET /admin`, `GET /join` | anyone (the page then needs a key) | The two web pages |

Every response is JSON, and errors are `{"error": "plain English"}`.

> **Why it's built this way.** SSH was the original link to the Mac and is already encrypted and
> key-based, so it stayed. Pairing with a short code was chosen for non-technical people: no
> passwords to invent, nothing to type twice, and the code is useless after one use or ten
> minutes. The host stores only hashes of guest keys, so a stolen `clients.json` can't be used to
> sign in.

---

## 7. Sharing graphics cards

Sharing lets several computers use one host's picture cards without stepping on each other. The
host server is the referee; clients only show what it says. The logic is in `node/share.py`.

### 7.1 The model: lines and turns

- **One person holds a picture card at a time.** Everyone else waits in that card's **line**.
- **A turn is timed only while someone is waiting.** On a quiet evening nobody is ever cut off.
  When someone joins, the holder gets a deadline: the turn length (15 minutes by default), or a short
  grace if they have already used more.
- **The owner's own pictures always go first.** Guest prompts are numbered from 10⁹ in ComfyUI's
  queue; the owner's are numbered by ComfyUI from 0. So the owner waits at most for the one guest
  picture already running.
- **Who goes next:** a person bumped by the owner comes back first (with their minutes left); then,
  if VIPs go ahead, the earliest VIP, unless a regular person has already been passed the maximum
  number of times; otherwise first come, first served (or "least used today", if chosen).

### 7.2 The turn clock and timers

| Event | Default | What happens |
|---|---|---|
| Warning | 2 min before the end | "2 minutes left. <next person> is next." |
| End of turn mid-picture | let it finish, up to 3 min | Or stop it at once and save it for their next turn |
| Leftover queued pictures | saved | They run first thing on the person's next turn |
| Idle | 3 min (only while someone waits) | The card passes on if the holder ran nothing |
| Show-up time | 2 min | Time to start once it's your turn (a cold engine start doesn't count against it) |
| Missed turn | move back one place, once | Or take them out of the line |
| Presence | 60 s | A long-poll or open connection counts as "online"; away after 3 min; dropped from the line after 10 min away |
| Owner's pictures running | | The holder's clock pauses and the minutes are given back |

If the host restarts, the line is restored from `share_line.json` when it is less than 10 minutes
old. Restored people have 5 minutes to check in.

### 7.3 VIPs and "Counts as me"

- **VIP** (★): goes ahead in the line. **Fairness rule:** nobody can be passed by VIPs more than N
  times (2 by default; 0 means VIPs only win ties). VIP turns are twice as long by default.
- **Counts as me:** for the owner's other computers. They go first and never wait, like the owner.
  This gives **no** admin rights.
- **Per-person settings** (Sharing › People and VIPs): nickname, VIP, counts as me, **Can use**
  (pictures and chat, pictures only, chat only, nothing), and **Block** (1 hour, until tomorrow,
  until unblocked). A blocked computer keeps its place but nothing of its runs.

### 7.4 Owner overrides

**When the owner just starts using a card a guest holds** (setting "When I use a card someone else
is on"):

- *My pictures go first* (default): nothing is cut; the owner's pictures jump the queue.
- *After their current picture, the card is mine:* the guest's turn ends gracefully, their queued
  pictures are saved, and they come back first with their minutes left.
- *Right away:* the same, but their running picture is stopped and saved too.

**Explicit buttons** (Sharing tab, and the owner's strip in the hub), which work regardless of
that setting. The first four are accepted only from the host computer itself (`127.0.0.1`, which an
SSH tunnel counts as):

| Button | Effect |
|---|---|
| **Use it now** (after their current picture / right away) | The owner holds the card until "Give it back". A hold where the owner never shows up ends after 60 minutes. |
| **Gaming** | A hold, plus: guests' jobs on that card are stopped and saved, guest connections and refs go, and the AI engines on that card stop if the owner isn't using them, so the memory is freed. Notifications go quiet. |
| **Give it back** | Ends the hold. The bumped person is offered the card first. |
| **Pause / Resume** | Sharing paused: nobody new starts; current turns finish normally. |
| **End turn**, **+10 min**, **Give turn**, **Move up/down**, **Remove** | Per-turn and per-person controls on the board. These need the owner key but not the host computer. |

After the owner closes their last window on a card, the card stays theirs for 2 minutes by default
("Keep the card for me after I close my last window").

### 7.5 Saved pictures

When a picture can't run now (it isn't your turn yet, or your turn ended), the host keeps the job
and runs it at the start of your next turn, under the same job id, so your window shows its
progress. Limits: 5 waiting pictures per person (queued or saved), 20 saved per person per card,
64 MB in total, kept 24 hours. A saved picture that ComfyUI later refuses (a model was deleted, for
example) is dropped and you are told why. With "Let people set up a picture while they wait" on,
you can open the app while waiting and press Run; the job is saved and starts by itself.

### 7.6 How the rules are enforced at the door

For the owner's key, a door is a plain pipe to ComfyUI. For a guest, it handles **one request per
connection**, so every request is seen:

- **WebSockets** (ComfyUI's live updates) are allowed only as a proper `GET /ws` upgrade, and the
  guest's socket id is moved into its own namespace so no computer can take over another's socket.
- **`POST /prompt`**: the queue position fields are removed, the job is tagged with the guest's id,
  and it is numbered from 10⁹.
- **Interrupt, clear queue, delete, cancel, clear history** are narrowed to the guest's own jobs. A
  global "interrupt" stops only the guest's own running picture.
- **`POST /free`** (unload models) is answered without doing anything.
- **Add-on manager routes** and internal writes: refused (403).
- **ComfyUI settings and saved workflows**: answered as if saved, but not changed on the host
  (unless the owner turns on "Let others change ComfyUI's settings").
- ComfyUI's page gets a small overlay script that shows the turn state ("2nd in line, about 5–15
  min"). Someone not yet allowed to look gets a waiting page instead.

### 7.7 Chat sharing

Chat is never taken in turns. The `/ollama` proxy applies a few rules for guests:

- A guest's request to **unload** a model is ignored while someone else used that model in the last
  2 minutes.
- A guest's **warm-up** for a model that isn't loaded is answered at once without loading it while
  someone else uses another model, so one person's typing can't push out another's model.
- A guest's `keep_alive` is capped at 10 minutes.
- Chat is refused, with a plain message, for a blocked computer, one set to "Pictures only" or
  "Nothing", anyone when "Who can use my cards" is "Nobody right now", non-VIPs when it is "Only my
  VIPs", and everyone but the owner while sharing is paused.
- Guests may use only read and chat endpoints; pulling, deleting, copying or creating models is
  the owner's.

### 7.8 Leases, refs and keep-warm

These decide when an engine may stop. They are what make "nothing keeps running" and "sharing
doesn't kill the owner's work" both true.

- Every process that needs an engine adds a **lease** to `engines.json`: the hub (one per engine),
  Chat-Bot (its chat engine), the host server (one per engine it serves), and the hub on an
  SSH host (a named lease that expires after 12 hours unless renewed).
- A process lease is live while that process lives. Named and warm leases are live until they expire.
- **Releasing** a lease stops the engine only if no live lease is left.
- The host server keeps an in-memory **ref** for each guest computer using an engine. A ref
  lapses after 5 minutes without contact. When the last ref goes, the host keeps the engine
  **warm** for the owner's "Keep a picture engine ready" time (3 minutes by default), then releases
  its lease. Keep-warm is skipped while a full-screen program is up.
- A guest's "stop" only drops its own ref. Another guest's work and the owner's windows carry on.
- The owner's **Stop** buttons are a forced stop for everyone, after a question naming who else
  uses it.
- When the hub exits, it force-stops its engines on This computer. At start-up it stops any
  ComfyUI orphaned by a crash.

### 7.9 Settings that are built, and those that aren't yet

Settings are universal: one set applies to every card. The schema marks each option "active" or
not. An option that isn't built yet shows "coming soon", and changing it is refused rather than
pretended.

**Built:** Who can use my cards (Everyone, Only my VIPs, Nobody right now); Take turns mode; turn
length; owner take-over behavior; owner's message; all per-person settings except guest passes;
warn time; finish behavior and its limit; leftovers; idle time; show-up time; missed-turn rule;
line order; set up while waiting; one card per person while others wait; line length; pictures
per person; VIPs ahead, VIP pass limit, VIP turn length; owner hold time; Gaming behavior; tell
people when gaming; keep-warm time; show names or positions; guest ComfyUI settings.

**Not built yet (coming soon):** "Everyone, but ask me first"; "All at once" mode; game guard
(automatic detection of games); bookings; any-card waiting; long-job rules; per-job time limit; VIP
extras (skip ask, no limits, any model); owner chat first; the away-only rule; sharing hours;
fair-use limits; the chat-gate options (parallel answers, swap wait, house model, multiple chat
cards); prewarm; one-card-both; **private pictures**; guest passes; the usage summary.

### 7.10 What guests see

- In the hub (target = a LAN host): one line per card on the ComfyUI and Visual Builder tiles
  ("Card A · someone's turn · 6 min left · 1 waiting"), with **Reserve this card**, **Leave the
  line** and **I'm done**.
- Opening an app when it isn't your turn opens a **waiting room** window. It shows your place, an
  estimate, and the owner's message, and turns into the app by itself on your turn, with a chime
  and a flashing taskbar button (it never steals focus).
- The hub keeps one long-poll per host, only while you have a place in line or a turn.

> **Why it's built this way.** Turns were chosen over "everyone at once" because people using
> different models on one card would force a model reload on almost every job, and because
> interactive work (tweak, run, look) needs the card for a stretch. Turns are timed only under
> contention so a lone user is never interrupted. Leases live in the host's own file so every
> process on that host sees them, even when the host server isn't running.

---

## 8. Security

### 8.1 Threat model

What the design protects against:

- **Someone listening on the network** (another device on the Wi-Fi, a compromised router)
  capturing traffic between computers. Answer: everything between computers is TLS or SSH.
- **Someone on the network pretending to be a host** after you paired. Answer: the host's key is
  pinned; a changed key is refused before anything is sent.
- **A guest misusing a shared card**: wiping others' queues, unloading their models, changing
  ComfyUI settings, installing add-ons. Answer: the door rewrites or refuses those requests.
- **Web pages reaching the host server** through a browser (DNS rebinding). Answer: requests
  addressed to any name but an IP, `localhost`, a `.local` name or the host's own names get 421.
- **The internet reaching the host.** Answer: only private-network addresses are answered.

What it does **not** protect against:

- Someone who can read your user account's files (they can read the keys).
- Someone **actively** in the middle of the network at the exact moment of first pairing
  (trust on first use; see 8.9).
- A chat model talked into running harmful commands in **bypass** mode (section 4.6).

### 8.2 Every connection

| Connection | Encryption |
|---|---|
| Host API 47800 from another computer | TLS, pinned key |
| Card doors 9188+ from another computer | TLS, pinned key (browsers: certificate warning once) |
| Host API and doors from the computer itself (`127.0.0.1`, `::1`) | plain; never leaves the computer |
| PC → SSH host (agent, file copy, tunnels to ComfyUI, Ollama, the host server) | SSH |
| UDP 47801 discovery | plain; carries only name, OS, version and the public security code |
| ComfyUI engines and chat engines | `127.0.0.1` only; reachable from outside only through the doors or `/ollama` |
| Model downloads from Hugging Face / Civitai | HTTPS (guests may use only HTTPS sources) |
| Plain HTTP from the network to 47800 or a door | a GET is redirected to `https://`; anything else gets 400; nothing is served |

### 8.3 TLS details (`node/tlsconn.py`)

- **Key:** each host makes an ECDSA P-256 key on first start from the OS random generator and keeps
  it in `<host home>/tls/key.pem` (owner-only on macOS and Linux; protected by the user profile's
  permissions on Windows). The key is kept for good.
- **Certificate:** self-signed, valid 397 days, made again in its last month **with the same key**,
  so the pin doesn't change. It names the computer and its addresses, is for server use only, and
  is not a certificate authority.
- **Versions and ciphers:** TLS 1.2 minimum, TLS 1.3 preferred. TLS 1.2 is limited to
  forward-secret ECDHE key exchange with AES-GCM or ChaCha20. Compression and renegotiation are off.
- **Telling TLS from plain:** the server peeks at the first byte of each new connection. `0x16` is
  a TLS handshake.
- **Thread safety:** a door reads and writes at the same time (WebSockets). Python's own TLS
  socket isn't safe for that, so the TLS state sits in memory under a lock and network I/O
  happens outside it.
- Written in the standard library only, so it works on any Python 3.9+ without extra packages.

### 8.4 Pinning and the relay, step by step

Programs on the client (urllib, requests, the app windows, their WebSockets) keep speaking plain
HTTP, but only to `127.0.0.1`. A **pinned relay** carries each connection over the network:

1. The client wants to reach `192.168.1.20:47800`. It starts (or reuses) a relay that listens on a
   random port on its own `127.0.0.1`.
2. A program connects to that local port.
3. The relay opens a TLS connection to the host. It doesn't check the certificate against an
   authority (no authority can vouch for a home computer). Instead, right after the handshake, it
   computes the SHA-256 of the host's **public key** and compares it with the pin in `nodes.json`.
4. Match: it pipes bytes both ways. No match: it closes the connection **before anything is sent**
   and records a plain message: "<host>'s security key changed since this computer paired with it
   (it is XXXX-XXXX-XXXX now, it was YYYY-YYYY-YYYY), so nothing was sent to it."
5. A host paired before encryption existed is pinned the first time it answers over TLS.

The pin covers the key, not the certificate, so a renewed certificate with the same key keeps
working.

### 8.5 Browsers

Browsers can't pin. The first time, a browser warns that the certificate isn't from a known
authority, once for the host address and once for each card door the first time it is opened.
Choose Advanced › Continue. To be sure it is really the host, compare the certificate's SHA-256
fingerprint with **Host settings › Settings › About this host › Certificate fingerprint**. The door
key cookie is marked `Secure`, `HttpOnly` and `SameSite=Lax` for browsers, so it never travels over
plain HTTP.

### 8.6 Keys and where they live

| Secret | Where | Who can use it |
|---|---|---|
| Owner key | `<host home>/admin_token` (0600 on POSIX) | Full control of that host |
| Guest keys | Raw on each client in `nodes.json`; only SHA-256 hashes on the host in `clients.json` | That guest's access |
| TLS private key | `<host home>/tls/key.pem` | Impersonating the host |
| SSH key to an SSH host | The file named by `MAC_SSH_KEY` in `.env` | Signing in to that host |
| Browser guest key | The browser's local or session storage | That browser's access |
| Release signing key | `~/.ai-suite-release/signing_key.pem` on the author's computer only | Signing official releases |

Keys are compared in constant time (`hmac.compare_digest`).

### 8.7 Other protections

- **Private networks only:** 127/8, 10/8, 172.16/12, 192.168/16, 169.254/16, ::1, fc00::/7,
  fe80::/10 (IPv4-mapped forms included). Everyone else gets 403.
- **Host header check** against DNS rebinding (421).
- **Connection limits:** 256 connections to the API (64 per address) and 512 to the doors (256 per
  address). When full, the connection that has waited longest (one still closing, an idle
  keep-alive, one still sending its request, or one that hasn't shown a key) is closed to make room.
  A request that has shown a valid key is never closed for room. The host computer's own
  `127.0.0.1` has room beyond the total, so the owner can't be locked out from the network.
- **Timeouts:** a connection that sends nothing is closed after 120 s; once a request starts, its
  header must be complete within 15 s.
- **Body limits:** pairing 16 KB, JSON 1 MB, store texts 64 KB, a guest's `POST /prompt` 16 MB,
  chat requests 64 MB (they can carry images).
- **Admin and join pages** are served with a strict Content-Security-Policy, `X-Frame-Options:
  DENY` and `Referrer-Policy: no-referrer`.
- **SSH** uses `BatchMode=yes` (never prompts) and `StrictHostKeyChecking=accept-new` (the Mac's SSH
  host key is trusted the first time and checked after).
- **The agent never touches processes it didn't start**, except a verified ComfyUI `main.py` on its
  port. Games are only ever read.

### 8.8 Remaining risks (from the 2026-11-23 audit, most important first)

1. **First pairing is trust-on-first-use.** Someone actively in the middle at the exact moment you
   pair could impersonate the host. A 6-digit code is too short to prevent that cryptographically.
   Later connections are protected by the pin. Planned fix: show the host's security code in the
   pairing step to compare with Host settings › Settings. Today: compare the security code shown
   by discovery and in About this host, and browsers should compare the fingerprint.
2. **Guests can read more than their own pictures.** Any paired guest can open ComfyUI's history
   and fetch any finished picture on a card. "Keep each person's pictures private" is not built yet.
3. **An owner can expose ComfyUI directly** by changing the agent's advanced `listen` setting to a
   network address. That bypasses the doors (no key, no encryption). It warns when set. Leave it at
   `127.0.0.1`.
4. **Ollama exposed by hand.** Setting `OLLAMA_HOST=0.0.0.0` on a host does the same for chat.
5. **Discovery names the host in plain text** (name, OS, version, security code). Turn discovery off
   (`--discovery-port 0`) if the computer's name is sensitive.
6. **Keys at rest** (8.6). Anyone who can read your account's files can use them.
7. **Inside one computer**, `127.0.0.1` traffic is plain by design. Reading it needs control of
   that computer, and a key is still required.
8. **Old copies can't talk to new ones** across the network. There is no plain fallback, by
   design. Update every computer.

> **Why it's built this way.** A home network has no certificate authority, so classic HTTPS
> validation is impossible. Pinning the key at pairing gives the same protection for every later
> connection, with no setup. The relay keeps the rest of the code unchanged: windows, WebSockets
> and chat all speak to `127.0.0.1` exactly as they did before encryption existed.

---

## 9. Privacy and data

### 9.1 What is stored where

| Data | Where | Leaves the computer? |
|---|---|---|
| Chats and their pictures | The client's `conversations/` | Only to the host's chat model while chatting |
| Axioms and dogmas | The host's `store/` (seed copies on the client) | To clients of that host |
| Pictures you make | The host's ComfyUI output folder | Only when you save or view them |
| Pictures you upload to ComfyUI | The host's ComfyUI `input/` folder | No |
| Models | The host's Ollama and ComfyUI folders | No |
| Keys | Section 8.6 | No |
| Logs | App-data folder and host home | No |

### 9.2 What goes to the internet, and when

| Traffic | When | To whom |
|---|---|---|
| Chat model downloads and update checks | You pull, update or discover models | The Ollama registry, Hugging Face |
| Ollama version check | Settings › Updates | GitHub's API (Ollama's latest release) |
| Image model downloads | Visual Builder installs, Models tab | Hugging Face, Civitai, Comfy-Org mirrors on Hugging Face |
| Model search | Discover tab, Visual Builder Models tab | Hugging Face's API |
| Web search and page reads | Research, or the model calls `web_search` / `web_fetch` | Search engines through ddgs, and the pages found |
| AI Suite update check | At most once a day from the hub, or `python updater.py` | GitHub's API for the official repo |
| Setup | First start | PyPI (Python packages) |
| Making a ready-to-run file | First time per system | GitHub (python-build-standalone, uv), PyPI |
| Cloud model | Only if you set a Google key and pick that model | Google |

The research step tells the model not to put personal details in search queries, but the queries
are written by the model from your message. If your message is private, set research to Off.

### 9.3 What never leaves

Your chats are never uploaded anywhere for storage. Nothing private is ever put into an install
zip or a release: the packaging allowlist excludes it, and a scan stops the build if a private
value turns up (section 10.2). No telemetry or usage reporting exists in the code.

### 9.4 Delete all history

Host settings › Settings › **Delete all history** (owner only). It empties, for good, places on the
**host computer**:

| Group | Default | What |
|---|---|---|
| **Chats** | on | Chat-Bot's saved chats and their pictures, when this host server runs from the same app folder; and Ollama's own `~/.ollama/history` |
| **Pictures, videos and sounds made here** | on | ComfyUI's output and temp folders (including each extra engine's), and the job lists of running picture engines |
| **Pictures uploaded to work from** | off | ComfyUI's `input` folder |

How it works:

1. The panel first asks the host what would go (`GET /v1/history`) and shows counts, sizes and paths.
2. You tick groups and press **Delete history…**. It asks again with the totals: "Delete ... for good?
   This can't be undone."
3. **Delete for good** sends `POST /v1/history/delete` with `confirm: "delete"`. Only one delete runs
   at a time (409 otherwise).
4. The answer lists what was removed and anything that couldn't be (a file open in another program).

**Never deleted:** models, settings, keys, pairings, the store (axioms, dogmas), workspace or
project folders, and ComfyUI's own marker files. **Safety guards:** a folder that is a drive root,
the home folder, a general folder (Desktop, Documents, Pictures, Downloads, Music, Videos, Movies,
OneDrive and similar), or a folder that holds ComfyUI, its models, the app, the host's data or
Ollama's, is left alone and listed as "Left alone".

### 9.5 Logs

Logs go to files, never to the screen. The client logs to the app-data folder (`nodes.log` and
others), rotated at about 1 MB. The host logs to `host.log` and `agent.log` in its home. Logs can
contain addresses, host names and paired computer names, but not keys.

---

## 10. Packaging, giving it to someone, official vs modified, the license

### 10.1 "Give AI Suite to someone…"

The hub's footer button makes one install file from the version you are running.

- **What to give:** the whole app, or "only lending a computer's cards" (host-only).
- **How they'll install it:** **Ready to run** (pick their system; nothing to install, no internet)
  or **Small file** (they need Python and internet the first time; any system).
- Optionally include Visual Builder's template pictures (about 126 MB more).
- It shows the instructions to send along, with a Copy button, and a Save dialog starting on your
  Desktop.

Nothing private goes in: no chats, settings, keys, models or the hosts on your network.

### 10.2 make_package.py

```
python make_package.py                  -> dist/AI-Suite-<date>.zip
python make_package.py --host-only      -> dist/AI-Suite-host-<date>.zip
python make_package.py --with-thumbs    (adds template pictures)
python make_package.py --ready [SYSTEM] (windows-x64 | mac-arm64 | mac-x64 | linux-x64)
```

How a build works:

1. **Allowlist.** Only listed files go in: the program files, `brains/`, `core/`, `tools/`, the host
   files in `node/`, `vb_ui/`, launchers, `requirements.txt`, `.env.example`, `README.md`,
   `LICENSE`, `START HERE.txt`, `Getting Started.pdf`. Never `.env`, `nodes.json`, chats, settings,
   axioms or dogmas, models, `.venv`, builds or backups.
2. **Private-detail scan.** It collects this computer's private values: values from `.env` whose
   names contain KEY, TOKEN, SECRET, PASS, HOST or USER; the keys, URLs and host ids in
   `nodes.json`; the host's owner key; and the user and computer names. Every text file put in is
   searched for them. On any hit, the zip is deleted and the build stops, naming the file and where
   the detail comes from (never the detail itself).
3. **Version.** `VERSION.txt` gets `<date> <code>`.
4. **Signing.** If this computer holds the author's release key, `OFFICIAL.json` is written and
   signed (section 10.4). An official copy handed on unchanged keeps its own signed record.
   Anything else gets no record.
5. The zip is written as `.part` and renamed at the end, so a stopped build never leaves a half file.
   Unix permissions are set so launchers stay executable after unzipping on macOS and Linux.

### 10.3 Ready to run (offline.py)

A ready-to-run file carries a portable Python 3.12 (from python-build-standalone) and every library,
installed for the target system with **uv** (which can fetch another system's packages; pip can't
do that reliably). They sit in `.venv` where the launchers already look, though it isn't a real
virtual environment. `.venv/ai-suite-runtime.json` marks it, and `.venv/first-run` tells the launcher
to run setup once (nothing to download). The maker needs internet once per system; downloads are
cached in the app-data folder's `runtimes/`. A copy installed from a ready-to-run file can make one
for its own system with no internet. Approximate sizes: Windows 51 MB, Mac 66 MB, Linux 280 MB
(host-only: 15–31 MB).

### 10.4 Official, author, or modified (official.py)

At start, the hub, Chat-Bot and Start host check whether this copy is the original:

| Status | Meaning | What you see |
|---|---|---|
| **official** | `OFFICIAL.json` is signed by the original author's key, and every program file matches it, with none added | "Official Yeldor's AI Suite <version>" |
| **author** | No `OFFICIAL.json`, but this computer holds the release key | "The author's working copy (not a release)" |
| **modified** | Anything else: a file changed, added or missing; no record; or a record not signed by that key | An agreement before use, and "Not the original AI Suite — the original is at ..." |

Details:

- "Program files" means `.py`, `.js`, `.html`, `.bat`, `.command` and `.sh` files in the app folder,
  `brains/`, `core/`, `tools/`, `node/`, `node/host_ui/` and `vb_ui/`, plus `LICENSE`. User data never counts.
- `OFFICIAL.json` holds the version, the SHA-256 of every program file, the release tag, the
  SHA-256 of the zip's other files, and an ECDSA P-256 signature over all of that. The public half
  of the author's key is built into `official.py`. The private half never leaves the author's computer.
- A **modified** copy shows "This isn't the original AI Suite" with **Quit** and **I understand
  this isn't the original**. In the hub and Chat-Bot it is a dialog. In Start host it is a
  console question: type `yes`. If no console can be asked, it stops and says to start it once in
  a window.
- The agreement is remembered for **that exact set of files** (a fingerprint over their names and
  bytes) in `unofficial_ok.json` in the app-data folder. Change a file and it asks again.

### 10.5 The license in plain words

The AI Suite License is based on the zlib License.

- **Free for anyone, for anything**, including commercial use: selling what you make with it,
  selling services built on it, renting out computers and graphics cards through it.
- **No warranty.** It is provided as-is.
- **You may change it and share your version**, with three conditions:
  1. Don't claim you wrote the original, and don't present a changed version as the original.
  2. **Mark changed versions plainly.** Every changed version that can be run must, when it starts,
     tell the user it is not the original AI Suite, say the original is at
     https://github.com/Yeldor/ai-suite, and not be usable until the user explicitly agrees they
     know it isn't the original. It may remember that agreement for the same changed version. The
     original code already does this by itself (`official.py`); keeping that working satisfies the rule.
  3. Don't remove or change the license notice in source copies.

> **Why it's built this way.** The author wants the software free and freely changeable, but does
> not want a tampered copy, possibly with something harmful added, to pass as the trusted one.
> Signing releases makes "is this the original?" a check the program can do itself, and the
> agreement makes the difference visible to the person who installed it.

---

## 11. Updates and releases

### 11.1 Updating the AI Suite

The updater (`updater.py`) is built into the hub's footer:

- **Footer status:** "Update available: v… · Update…" when there is a newer release, "Up to date (v…)"
  otherwise.
- **Check for updates** asks GitHub right away, instead of waiting for the once-a-day check.
- **The update dialog** shows the release notes and an **Update now** button. After a successful
  update, that button becomes **Restart AI Suite**.

Copies from releases before the updater existed (v2026.11.23 and v2026.11.23.2) don't have it. Those
copies need one manual download of a newer release; after that, updates come from inside the app.
How it works, step by step:

1. **Checking.** At start, at most once a day, the hub asks GitHub's API for the newest Release of
   the official repo (`Yeldor/ai-suite`). The release notes carry a hidden line with the version
   code of each edition. If this copy is official and its code matches, it is up to date.
   Otherwise the hub shows **Update available** in its footer. The result is remembered in
   `update_check.json` in the app-data folder.
2. **Downloading.** **Update** downloads that release's zip for this edition: the full app
   (`AI-Suite-<date>.zip`) or host-only (`AI-Suite-host-<date>.zip`). At most 300 MB. System proxy
   settings are not used.
3. **Verifying, before anything changes:**
   - every entry is inside the zip's `AI Suite/` folder, with no `..` or drive letters;
   - `OFFICIAL.json` exists and its signature checks against the key built into `official.py`;
   - every signed file's SHA-256 matches;
   - the zip is for this edition.
   A tampered download, or something pretending to be GitHub, can't get a single file in.
4. **Installing.** Only signed files are written. Unchanged files are skipped. Each file it replaces
   is first copied to `.update/backup-<tag>-<time>/`. New files are written to a temporary name and
   moved into place. Program files the new version no longer has are moved into the same backup.
5. **Rolling back.** If any step fails, every replaced or removed file is put back and new files
   are deleted: "Updating stopped and everything was put back as it was."
6. **Packages.** If `requirements.txt` changed, the packages are installed again with pip into `.venv`.
   That needs internet, even in a ready-to-run copy. If pip fails, the dialog says so; run
   `setup.py` again once there's a connection.
7. **Restarting.** The hub asks to restart, then starts itself again after it has closed.

Settings, keys, chats and other user data are never in a release zip, so updates never touch them.
A **modified** copy can update too; the official files then replace its changed ones.

### 11.2 Host-only copies

Run `python updater.py` in a console in the app folder. It checks, shows the notes, and asks you to
type `yes`. `python updater.py --check` only reports.

### 11.3 Git working copies

A folder with `.git` (the author's working copy) is never updated this way. Use git.

### 11.4 While the repo is private

GitHub answers "not found" to anonymous requests for a private repo. The updater then uses the
GitHub CLI's sign-in (`gh auth token`) if the CLI is installed and signed in. The asset download
goes through the API with that token; GitHub then redirects to its file store, and that second hop
is made **without** the token. Computers without a signed-in GitHub CLI can't update until the
repo is public; they report "can't be read from here".

### 11.5 The maintainer's release flow (release.py)

```
python release.py                 check, build, tag, push, release
python release.py --dry-run       say what it would do
python release.py --notes "..."   custom notes (default: commits since the last release)
```

In order, stopping at the first problem before anything leaves the computer:

1. The branch must be `main` and `git status` must be clean.
2. **Privacy scan** of every git-tracked text file: make_package's private values, any words in
   `private_words.txt` (a file git ignores, so the words are never published), and common token
   formats (GitHub, Hugging Face, Google, OpenAI-style keys, private key blocks).
3. The release key must be present (`~/.ai-suite-release/`), or every copy would show as modified.
4. Both zips are built and signed.
5. The tag is the newest file's date: `vYYYY.MM.DD`, or `vYYYY.MM.DD.2` and up for a second release
   that day.
6. The tag is pushed with `main`, and a GitHub Release is made with both zips. The notes get a
   hidden line with both editions' version codes, for the updater.

Code, docs and tests are in git; personal settings, keys, chats and builds are not (see
`.gitignore`). Back up the release key: zips signed with any other key are reported as modified.

### 11.6 Chat model updates are separate

Updating the AI Suite never updates models. Chat models update from Chat-Bot's Settings ›
Updates (section 4.11). Ollama and ComfyUI themselves are updated with their own installers.

---

## 12. Troubleshooting

### 12.1 Quick table

| Symptom | Likely cause | Fix |
|---|---|---|
| Double-clicking `AI Suite.bat` says Python isn't installed | No Python on PATH | Install Python 3.9+ and tick "Add python.exe to PATH", or use a ready-to-run file |
| Setup stops with an error | A package failed to install (often no internet) | Read the lines above, fix, run setup again; it continues where it stopped |
| Mac: "can't be opened" | macOS Gatekeeper | Right-click `AI Suite.command` › Open, the first time |
| "Add a host" finds nothing | Host not shared, firewall blocks UDP 47801, or a different subnet | Tick "Share this computer on my network" on the host; allow Python on Private networks; type the address instead |
| Pairing: "Couldn't reach a host at ..." | Host off, not shared, or firewall blocks 47800 | Check the host; allow the firewall prompt; Linux: open the ports (3.8) |
| Pairing: "Something answered, but it isn't an AI host" | Wrong address or port | Use the address shown in the host's About this host |
| Pairing: the code is refused | Expired (10 min), used, or too many wrong tries | Make a new code |
| "...security key changed since this computer paired with it..." | The host was reinstalled or its `tls/` folder deleted, **or** something on the network is in between | If you know the host was reinstalled, Remove the host and pair again. If not, compare the security code on both sides before trusting it |
| "...didn't answer with encryption... update it there" | The host runs an older AI Suite without TLS | Update the host |
| Browser: certificate warning | Expected; the host's certificate is self-made | Compare the fingerprint with About this host, then Continue (once per host and per card) |
| "This computer isn't paired with this host" | The owner removed it, or `nodes.json` lost the key | Pair again |
| "This host only answers computers on its own private network" | The client's address isn't private (VPN, public IP) | Connect from the same LAN |
| "This host only answers requests addressed to its IP address..." (421) | Used a router's DNS name | Use the IP address or the `.local` name |
| Chat-Bot: "Can't reach the AI models" banner | Ollama or the link to it is down | Click Troubleshoot (4.12) |
| "Ollama isn't installed on <host> — get it from ollama.com" | No Ollama found | Install Ollama, or set its path (`ollama_bin` in the host's `node.json`) |
| Model list empty | No models on the host | Pull one (Settings › Discover, or Host settings › Chat models) |
| A model never finishes loading | Too big for the card; or a cold load of a very large model | Pick a smaller model or quantization; the first load of a large model can take minutes |
| Pictures attached, but "no model ... can see" | No vision model on the host | Install a vision-capable model |
| ComfyUI tile: pictures need ComfyUI | ComfyUI not found | Welcome panel › "It's in another folder…", pick the folder with `main.py`; the portable build needs its `python_embeded` folder |
| ComfyUI fails to start on a card | The card's back end isn't supported by this ComfyUI's PyTorch (e.g. AMD on an NVIDIA build) | Graphics cards tab shows the reason; use another card or install the right PyTorch |
| Window waits with "2nd in line" | Someone else's turn on a shared card | Wait, Leave the line, or use another card |
| "The owner is using it" | Owner hold (Use it now, Gaming) | Wait for Give it back |
| Host settings won't open for an SSH host | SSH down, or the Mac's host server can't start | Run the troubleshooter; check SSH key sign-in works without a password |
| "Port 47810 ... already used" | Another program or host uses the tunnel port | Close it, or set `host_tunnel_port` for that node |
| "This isn't the original AI Suite" | Files differ from a signed release | Expected for a changed copy; get the original from the official repo if you didn't expect it |
| Update check: "can't be read from here" | The repo is private and the GitHub CLI isn't signed in | `gh auth login`, or wait until the repo is public |
| Update: "doesn't match its signed record" | Download damaged or tampered | Try again later; nothing was installed |

### 12.2 Firewall prompts

Windows shows "Windows Defender Firewall has blocked some features of Python" the first time the
host server listens on the network. Allow it on **Private networks**. If you clicked Cancel, open
Windows Security › Firewall & network protection › Allow an app through firewall, and allow Python
(the one in the app's `.venv`, or ComfyUI's, depending on which runs the host) on Private.
macOS asks "Do you want the application Python to accept incoming network connections?": Allow.

### 12.3 Certificate warnings, step by step

1. The browser shows "Your connection isn't private" (or similar).
2. Click the warning's details or the padlock to see the certificate. Find its SHA-256 fingerprint.
3. On the host, open Host settings › Settings › About this host › Certificate fingerprint.
4. If they match, choose Advanced › Continue. If they don't, stop.
5. Each card door is a different port, so the browser asks once more for each card the first time.

### 12.4 Where to look

- Client: `nodes.log` and other logs in the app-data folder.
- Host: `<host home>/host.log` and `agent.log`; engine logs in the host home.
- `python node/agent.py gpus --refresh` on a host prints what the agent sees, as JSON.
- `python node/host.py --print-admin-token` prints the owner key for that home (keep it secret).

---

## 13. FAQ

**Does anything I type go to the cloud?**
No, unless you choose to. Chat runs on Ollama on your own computers. Research and web tools send
search queries and fetch pages from the internet; turn research Off for private topics. The only
cloud model needs a Google key you add yourself.

**Do I need a graphics card?**
For practical speed, yes, or a Mac with Apple silicon. ComfyUI can run on the CPU (`--cpu`) and
Ollama can too, but slowly.

**Can I use the AI Suite without ComfyUI or Ollama on my computer?**
Yes. Pair with a host that has them.

**Can a guest see my chats?**
No. Chats are stored on the computer that runs Chat-Bot. A guest chatting on your host sends
its messages through your host's chat engine; they aren't stored on the host (Ollama's own CLI
history aside). Guests do share the host's dogmas and axioms.

**Can a guest see my pictures?**
Today, yes, if they look: any paired guest can open ComfyUI's history on a shared card. Private
pictures per person are planned but not built. Don't share a card with people you wouldn't show
your pictures to.

**Can guests change my settings?**
No. They can't change host settings, sharing settings, card assignments, ComfyUI settings or
add-ons, and they can't pull or delete chat models.

**What happens if I close the AI Suite while someone is using my card?**
This computer's host server stops with the hub. It first gives back the engines it held for other
computers (waiting for starts under way). Their connections end. Nothing keeps running.

**Does the Mac keep things running?**
An SSH host's host server may keep running there between sessions, listening on its own `127.0.0.1`
only. Engines started for the PC are held by named leases that expire, and the PC releases them on exit.

**Why "Chat-Bot"?**
It is a local homage to Anthropic's Claude: it behaves in that style on open models. It is not
Claude, isn't made by Anthropic, and is told to say so if asked.

**Can I run two engines on one card?**
No. One ComfyUI per card. Two cards can run two engines at once.

**Can I share chat but not pictures (or the other way)?**
Yes. In Graphics cards, switch each card on for Image generation, Chat, both or neither. Per person,
"Can use" limits what each guest may use.

**How do I stop someone right now?**
Host settings › Computers › Remove. Their connections are cut at once. Or Sharing › People ›
Block, which keeps their place but runs nothing of theirs.

**What if I lose the owner key?**
It is a file on the host. Delete `admin_token` and the host makes a new one on next start; paired
guests keep working because their own keys are separate. Anything that stored the old owner key
needs the new one.

**What if the host's TLS key is lost?**
The host makes a new one. Every paired client will then refuse it ("security key changed"), so
each must Remove the host and pair again.

**Is the AI Suite a security boundary for running agents?**
No. Permission modes and the denylist slow down mistakes; they don't contain a determined attack.
Run Chat-Bot under an account that can't reach anything you can't afford to lose, and avoid
bypass mode with untrusted content.

**Is my copy the original?**
Look at the line at the bottom of the hub. "Official Yeldor's AI Suite <version>" means every
program file matches a signed release.
