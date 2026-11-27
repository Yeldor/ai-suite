# Pluggable-Brain Agentic Tool-Calling Engine

A small, provider-agnostic agent engine. A **pluggable brain** (Gemini 2.0 Flash
in the cloud, or Ollama on a Mac Studio locally) drives a manual tool-calling
loop over a fixed set of tools, under Claude-Code-style **permission modes**.

The core types, the loop, and the tools **never import a provider SDK**. Each
brain translates the neutral types to/from its vendor format.

## Layout

```
config.py              models, sandbox root, SSH hosts, denylist, defaults (secrets via env)
run.py                 CLI entrypoint
core/
  types.py             Message, ToolSpec, ToolCall, ToolResult, AssistantTurn (pure stdlib)
  brain.py             Brain ABC: step(messages, tools) -> AssistantTurn
  permissions.py       Mode (plan/approve/bypass) + the gate()
  safety.py            hard denylist + allowlist-based shell/ssh sensitivity classifiers
  agent.py             the loop: system prompt -> brain.step -> gate -> execute -> repeat
brains/
  gemini_brain.py      google-genai, gemini-2.0-flash, manual function calling
  ollama_brain.py      openai client -> Ollama /v1 (V2, Mac Studio ready)
tools/
  base.py              Tool ABC (spec + classify + execute)
  shell.py             run_shell
  ssh_tool.py          ssh_exec (verified host keys + SFTP backup)
  files.py             read_file / list_dir / edit_file (sandboxed)
  registry.py          default tool set + name->tool
```

## Setup

```bash
cd agentic-engine
python -m venv .venv
# Windows PowerShell: .venv\Scripts\Activate.ps1   |  bash: source .venv/bin/activate
pip install -r requirements.txt
```

Set the API key for the cloud brain (env only — never hardcode):

```bash
export GOOGLE_API_KEY=...        # or GEMINI_API_KEY
```

> Free-tier note: Google's unpaid tier **uses your prompts/outputs to improve
> its products**, and human reviewers may read them. Do **not** send secrets to
> the free tier. (Rate limits for `gemini-2.0-flash` are roughly 15 RPM / 1M TPM
> / ~1,500 RPD — verify the live number on the rate-limits page.)

## Permission modes

Enforced in the loop **before** any tool runs. Each tool call is classified
`safe` / `sensitive` / `forbidden`:

- **plan** — never executes. Prints the intended tool calls (with their
  classification) and stops for a human.
- **approve** (`APPROVE_SENSITIVE`) — auto-runs `safe` calls; prompts `y/N` for
  `sensitive` calls.
- **bypass** — runs everything **except** `forbidden` calls.

Classification is **allowlist-based**, not denylist-based: a command is only
`safe` (auto-run in approve mode) when its leading verb is on a strict read-only
allowlist (`cat`, `ls`, `grep`, `stat`, ...) **and** it contains no shell
metacharacters (`'`, `"`, `` ` ``, `$`, `|`, `;`, `&`, `>`, `<`, `\`, `()`).
Anything unrecognized — quoting, indirection, command substitution, an unknown
verb — defaults to `sensitive`, so a destructive command can never slip through
the `safe` auto-run bucket (e.g. `r''m -rf /`, `$(echo rm) -rf /` are never
auto-run).

`forbidden` (hard denylist: `rm -rf` and any recursive+force `rm` regardless of
flag order/quoting, `mkfs`, `dd of=`, `shutdown`, fork bombs, disk formatting,
`curl | sh`, any pipe-to-shell, `base64 -d | sh`, ...) is **never executed in
any mode**; the denylist is matched against both the raw and a dequoted form,
and each tool re-checks it as defense-in-depth.

> **Not a security boundary.** A regex denylist over shell strings is
> fundamentally bypassable and the classifier is a heuristic speed bump. The
> real boundary is OS-level isolation: run the agent as a **least-privilege
> user in a disposable/containerized environment** (read-only mounts, no
> credentials, network egress controls). Do not rely on `bypass` mode as
> containment.

## Run

```bash
# Cloud brain, ask before sensitive actions
python run.py --brain gemini --mode approve \
  --goal "List the workspace, read README.md if present, and summarize it."

# Dry run: see the plan, execute nothing
python run.py --brain gemini --mode plan \
  --goal "Create notes.txt in the workspace with a haiku."

# Trust the agent (still blocks forbidden commands)
python run.py --brain gemini --mode bypass \
  --goal "Run 'python --version' and report it."
```

The step log prints `[brain]` (model text), `[tool]` (a call), `[gate]`
(sensitive/refused), `[result]` (tool output), and a final answer.

### Tools

- `run_shell(command)` — local subprocess with timeout + output capture.
- `ssh_exec(host_alias, command, backup_remote_path?)` — remote command on a
  configured host with verified host keys; optional SFTP backup of a remote file
  (if the backup fails, the command is aborted, not run).
- `read_file(path)` / `list_dir(path)` / `edit_file(path, content)` — confined to
  `ALLOWED_FS_ROOT`; `edit_file` writes a `.bak` first.

Configure SSH hosts via env (see `config.py`), e.g.:

```bash
export PROD_SSH_HOST=prod.example.com
export PROD_SSH_USER=deploy
export PROD_SSH_KEY=~/.ssh/id_ed25519
export PROD_KNOWN_HOSTS=~/.ssh/known_hosts
export SSH_KEY_PASSPHRASE=...        # optional; ssh-agent is preferred
```

Pin the host key **out of band** before first use (verify the fingerprint
through a trusted channel):

```bash
ssh-keyscan -H prod.example.com >> ~/.ssh/known_hosts
```

The tool uses paramiko's secure default `RejectPolicy` — an unknown or
mismatched host key raises instead of being silently trusted (no `AutoAddPolicy`).

## V2: swap in Ollama on the Mac Studio

The Ollama brain uses the **official `openai` client** against Ollama's
OpenAI-compatible endpoint, so the exact same tool-calling loop runs unchanged.

### 1. Confirm the model supports tools

On the Mac Studio:

```bash
ollama show llama3.1          # look for "tools" under Capabilities
# or browse https://ollama.com/search?c=tools
ollama pull llama3.1          # pull a tools-capable model (llama3.1/3.2/3.3, qwen2.5, mistral-small)
```

If a model isn't tools-capable it will reply in plain text instead of emitting
tool calls. (`mistral-nemo` is unreliable for tools in practice; prefer
`mistral-small`.)

### 2a. Option A — LAN bind (simplest, UNAUTHENTICATED port)

On the Mac Studio, make Ollama listen on the LAN:

```bash
launchctl setenv OLLAMA_HOST 0.0.0.0    # then restart Ollama (quit + reopen)
# verify from Windows: curl http://mac-studio.local:11434/api/tags
```

On the Windows box:

```bash
export OLLAMA_HOST_URL=http://mac-studio.local:11434/v1
python run.py --brain ollama --ollama-model llama3.1 --mode approve --goal "..."
```

> Ollama has **no built-in auth**. `0.0.0.0` exposes management endpoints
> (including model delete/pull) to everything on the LAN. Keep it behind a
> firewall, never expose port 11434 to the internet, or use Option B.

### 2b. Option B — SSH tunnel (recommended; Ollama stays private)

Keep Ollama bound to localhost on the Mac (no `OLLAMA_HOST` change). From
Windows, forward the port over SSH:

```bash
ssh -L 11434:localhost:11434 you@mac-studio.local
# leave that session open; then in another shell:
export OLLAMA_HOST_URL=http://localhost:11434/v1
python run.py --brain ollama --ollama-model llama3.1 --mode approve --goal "..."
```

Traffic is encrypted, no LAN port is opened, and no router/firewall changes are
needed. `OLLAMA_HOST_URL` defaults to `http://localhost:11434/v1`, so with the
tunnel up you can omit it entirely.

The `api_key` the OpenAI client requires is a dummy string ("ollama") — Ollama
ignores it.
