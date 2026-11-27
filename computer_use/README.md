# gemini-agent — Step 2: the Observe-Think-Act browser loop

This is the **beating heart** of the project: a standalone Gemini 2.5 Computer Use
loop that drives a real Chromium browser via Playwright. Run it, watch it work.
Later steps wrap this as the `use_computer` **tool** under a cheap Gemini 2.0 Flash
"brain" (which also gets `run_shell`, `ssh_exec`, `read_file`/`edit_file`), plus a
web dashboard with a Plan / Approve-sensitive / Full-bypass mode switch.

> **Model status:** `gemini-2.5-computer-use-preview-10-2025` is Preview and now
> tagged "legacy." It works and is fully confirmed, but Google steers new projects
> to **Gemini 3.x built-in computer use + the Interactions API**. Migration path is
> noted at the bottom. We're learning the loop on 2.5 first.

## Setup

```powershell
# 1. venv
python -m venv .venv
# 2. activate  (PowerShell)
.venv\Scripts\Activate.ps1        # Git Bash: source .venv/Scripts/activate
# 3. deps
pip install -r requirements.txt
# 4. Chromium binary
python -m playwright install chromium
# 5. API key — env only, NEVER hardcoded  (get one at aistudio.google.com/apikey)
$env:GOOGLE_API_KEY="<your-key>"  # Git Bash: export GOOGLE_API_KEY=<your-key>
# 6. edit GOAL / INITIAL_URL / DOMAIN_ALLOWLIST at the top of agent_loop.py, then:
python agent_loop.py
```

A Chromium window opens (`headless=False` so you can watch), the model reasons over
each screenshot, and every step prints `[model]`, `[action]`, `[exec]` to the console.

## The loop, in one breath

```
observe            think                         act                    feedback
Playwright   →  Gemini 2.5 Computer Use   →   parse function_call    →   screenshot
screenshot      returns a UI action           gate: safety + allowlist   + page.url
                (click_at, type_text_at…)      execute via Playwright     → back to model
                                                                          ↺ until final text / MAX_STEPS
```

## Guardrails already wired in (line 1, not bolted on later)

- **Domain allowlist** — `DOMAIN_ALLOWLIST` is deny-by-default. Navigation *and*
  page actions are blocked unless the host matches (exact or subdomain). Scheme is
  forced to http/https.
- **Safety gate** — if the model tags an action `safety_decision: blocked` it never
  runs; `require_confirmation` stops for a console y/N and only sends
  `safety_acknowledgement:"true"` after a real yes. Fails safe if the signal is absent.
- **`MAX_STEPS`** cap + **stall detection** (identical action repeated N× → stop) so
  it can't spin forever or burn your token budget.
- **Crash-proof** — every Playwright/lookup error becomes a string fed back to the
  model, not a traceback that kills the run.
- **Secrets from env only.** No keys in code.

## Coordinate model (the thing that silently breaks agents)

Model returns coords on a **0–999 grid**, args named `y` and `x`. We denormalize to
pixels against the Playwright **viewport**, and the script **asserts viewport ==
mapping basis at startup** so a mismatch fails loud instead of mis-clicking. Keep
`device_scale_factor` at 1 (default) or revisit `denormalize()`.

## Open questions to confirm before you trust it in anger

These are things the reviewers flagged as SDK/version-sensitive — verify against
your installed `google-genai` and the live docs:

1. `scroll_at` **magnitude** — we denormalize it to px like the reference repo; if
   it's actually already a pixel/notch value, drop the `mag_px` scaling.
2. Whether the live 2.5 docs still show the `generate_content` + `types.ComputerUse`
   path (confirmed by the official repo) or have moved 2.5 examples to `interactions`.
3. Exact min `google-genai` version exposing `types.ComputerUse` /
   `types.Environment.ENVIRONMENT_BROWSER` / `AutomaticFunctionCallingConfig`.
4. `safety_acknowledgement` value — string `"true"` (reference repo) vs boolean, and
   the exact field the model uses to surface the safety signal.
5. Screenshot-in-function-response shape — `Part.from_bytes` alongside
   `Part.from_function_response` (used here) vs the repo's `FunctionResponseBlob`.

## Sandbox note (Windows 11 **Home**)

Windows Sandbox and Hyper-V are **not available on Home edition**. For real
isolation use **Docker Desktop (WSL2 backend) + the official Playwright image**, or a
VM. This headed script is fine on the bare host for dev, but the host is **not** a
security boundary for autonomous runs — that's Step 3.

## Migration path (when you outgrow 2.5)

Move the "think" call to `client.interactions.create(model="gemini-3.x…", …,
tools=[{"type":"computer_use","environment":"browser",
"enable_prompt_injection_detection": True}])`. Response actions come back in
`interaction.steps`, use **x,y** ordering + an `intent` field, and add built-in
prompt-injection detection. Everything else (Playwright execution, guardrails) stays.
