"""Minimal Observe-Think-Act loop for a Gemini 2.5 Computer Use browser agent.

observe: Playwright screenshot -> think: gemini-2.5-computer-use-preview-10-2025
-> act: parse function_call(s), gate on safety + domain allowlist, execute via
Playwright -> feedback: return screenshot + URL as function_response(s) -> repeat
until the model returns final text (no function_call) or MAX_STEPS.

Hardened per review:
  * every Playwright / malformed-action exception is captured and fed back to the
    model as an error string instead of crashing the loop;
  * identical-action stall detection short-circuits wasted steps;
  * coordinate mapping is validated against the actual viewport at startup;
  * navigate enforces scheme (http/https) as well as host allowlist;
  * scroll magnitude is denormalized to viewport pixels (see open question);
  * key modifiers normalize ctrl/cmd -> ControlOrMeta/Meta (cross-platform);
  * ALL function_call parts in a turn are executed, each gets its own
    function_response, and one fresh screenshot ends the turn.

Secrets read from env only (GOOGLE_API_KEY / GEMINI_API_KEY). Run in a sandbox.
Refs: ai.google.dev/gemini-api/docs/computer-use ; github.com/google-gemini/computer-use-preview
"""
import os
import sys
import json
from urllib.parse import urlparse

from google import genai
from google.genai import types
from playwright.sync_api import sync_playwright

# --- Config (edit these) ---------------------------------------------------
MODEL = "gemini-2.5-computer-use-preview-10-2025"  # 2.5 "legacy" action set
GOAL = "Go to example.com and report the page's main heading text."
INITIAL_URL = "https://example.com"
VIEWPORT_W, VIEWPORT_H = 1280, 800  # MUST match the screenshot so 0-999 coords map cleanly
MAX_STEPS = 25                      # hard cap so a runaway loop self-terminates
DOMAIN_ALLOWLIST = {"example.com", "www.example.com"}  # deny-all by default; empty = block all
MAX_TURNS_WITH_SCREENSHOTS = 3      # bound token use: older turns lose their screenshot bytes
STALL_REPEATS = 3                   # break if the same action signature repeats this many times


def make_client() -> genai.Client:
    """AI Studio client; key from env only. genai.Client() auto-reads GOOGLE_API_KEY/GEMINI_API_KEY."""
    if not (os.environ.get("GOOGLE_API_KEY") or os.environ.get("GEMINI_API_KEY")):
        sys.exit("ERROR: set GOOGLE_API_KEY (or GEMINI_API_KEY) in the environment.")
    # Vertex instead: genai.Client(vertexai=True, project=..., location=...)
    return genai.Client()


def denormalize(x_norm, y_norm):
    """Map model 0-999 grid coords to real pixels. Args are read by key, so (y,x) ordering is moot."""
    return int(x_norm / 1000 * VIEWPORT_W), int(y_norm / 1000 * VIEWPORT_H)


def _coord(args, xk="x", yk="y"):
    """Denormalize a coordinate pair, raising a clear (and caught) error if absent."""
    if xk not in args or yk not in args:
        raise KeyError(f"missing coordinate args {xk!r}/{yk!r} in {sorted(args)}")
    return denormalize(args[xk], args[yk])


def host_of(url):
    return (urlparse(url).hostname or "").lower()


def is_allowed(url):
    """True if host is in the allowlist (exact or subdomain match)."""
    h = host_of(url)
    return bool(h) and any(h == d or h.endswith("." + d) for d in DOMAIN_ALLOWLIST)


def screenshot(page):
    return page.screenshot(type="png", full_page=False)  # visible viewport only


def confirm(prompt):
    """Blocking console y/N gate for safety-flagged / irreversible actions."""
    return input(f"{prompt} [y/N]: ").strip().lower() in ("y", "yes")


# Actions that read/mutate the current page => require current URL in allowlist.
_PAGE_ACTIONS = {"click_at", "hover_at", "type_text_at", "scroll_at",
                 "scroll_document", "drag_and_drop", "key_combination"}

# Cross-platform key normalization (matches reference PLAYWRIGHT_KEY_MAP intent).
_KEY_MAP = {
    "ctrl": "ControlOrMeta", "control": "ControlOrMeta",
    "cmd": "Meta", "command": "Meta", "meta": "Meta", "super": "Meta",
    "win": "Meta", "windows": "Meta",
    "alt": "Alt", "option": "Alt", "opt": "Alt",
    "shift": "Shift",
    "enter": "Enter", "return": "Enter",
    "esc": "Escape", "escape": "Escape",
    "tab": "Tab", "space": " ", "spacebar": " ",
    "backspace": "Backspace", "bksp": "Backspace",
    "del": "Delete", "delete": "Delete",
    "home": "Home", "end": "End",
    "pageup": "PageUp", "pagedown": "PageDown",
    "up": "ArrowUp", "down": "ArrowDown", "left": "ArrowLeft", "right": "ArrowRight",
}


def execute_action(page, name, args):
    """Execute one action via Playwright. Returns None on success, else an error
    string that is fed back to the model. Callers wrap this in try/except so any
    Playwright/lookup exception also becomes recoverable feedback."""
    if not name:
        return "Empty/malformed action: no function name."

    # Domain-allowlist enforcement (host AND scheme), BEFORE navigation --------
    if name == "navigate":
        target = args.get("url", "")
        if "://" not in target:
            target = "https://" + target
        scheme = (urlparse(target).scheme or "").lower()
        if scheme not in ("http", "https"):
            return f"BLOCKED: unsupported scheme {scheme!r} in {target!r}."
        if not is_allowed(target):
            return f"BLOCKED by allowlist: navigation to {target!r} not permitted."
        page.goto(target); page.wait_for_load_state(); return None
    if name in _PAGE_ACTIONS and not is_allowed(page.url):
        return f"BLOCKED by allowlist: current page {page.url!r} not permitted."

    # Lifecycle ---------------------------------------------------------------
    if name == "open_web_browser":
        return None  # single-tab setup: nothing to open
    if name == "wait_5_seconds":
        page.wait_for_timeout(5000); return None
    if name == "go_back":
        page.go_back(); page.wait_for_load_state(); return None
    if name == "go_forward":
        page.go_forward(); page.wait_for_load_state(); return None
    if name == "search":
        if not is_allowed("https://www.google.com"):
            return "BLOCKED by allowlist: search homepage not permitted."
        page.goto("https://www.google.com"); page.wait_for_load_state(); return None

    # Pointer/keyboard (denormalize coords first) -----------------------------
    if name == "click_at":
        px, py = _coord(args)
        page.mouse.click(px, py); page.wait_for_load_state(); return None
    if name == "hover_at":
        px, py = _coord(args); page.mouse.move(px, py); return None
    if name == "type_text_at":
        px, py = _coord(args); page.mouse.click(px, py)
        if args.get("clear_before_typing", True):
            page.keyboard.press("ControlOrMeta+A"); page.keyboard.press("Delete")
        page.keyboard.type(args.get("text", ""))
        if args.get("press_enter", False):
            page.keyboard.press("Enter")
        page.wait_for_load_state(); return None
    if name == "scroll_at":
        px, py = _coord(args); page.mouse.move(px, py)
        d = args.get("direction", "down")
        # magnitude arrives on the same 0-999 grid as coords -> denormalize to px
        # (by height for vertical, width for horizontal). See open question.
        mag = int(args.get("magnitude", 100))
        span = VIEWPORT_H if d in ("up", "down") else VIEWPORT_W
        mag_px = int(mag / 1000 * span)
        dx = mag_px if d == "right" else -mag_px if d == "left" else 0
        dy = mag_px if d == "down" else -mag_px if d == "up" else 0
        page.mouse.wheel(dx, dy); return None
    if name == "scroll_document":
        d = args.get("direction", "down")
        key = {"up": "PageUp", "down": "PageDown"}.get(d)
        if key:
            page.keyboard.press(key)
        else:
            page.evaluate("([x]) => window.scrollBy(x, 0)", [400 if d == "right" else -400])
        return None
    if name == "drag_and_drop":
        sx, sy = _coord(args)
        ex, ey = _coord(args, "destination_x", "destination_y")
        page.mouse.move(sx, sy); page.mouse.down(); page.mouse.move(ex, ey); page.mouse.up()
        page.wait_for_load_state(); return None
    if name == "key_combination":
        parts = [_KEY_MAP.get(p.strip().lower(), p.strip())
                 for p in args.get("keys", "").split("+") if p.strip()]
        if parts:
            page.keyboard.press("+".join(parts))
        return None
    return f"Unsupported action: {name!r}"


def _prune_old_screenshots(contents):
    """Drop image bytes from user turns older than the most recent N."""
    idx = [i for i, c in enumerate(contents) if c.role == "user"]
    for i in idx[:-MAX_TURNS_WITH_SCREENSHOTS]:
        contents[i].parts = [p for p in (contents[i].parts or []) if not getattr(p, "inline_data", None)]


def run():
    client = make_client()
    config = types.GenerateContentConfig(
        # Manual function calling: WE inject a fresh screenshot each turn.
        automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
        tools=[types.Tool(computer_use=types.ComputerUse(
            environment=types.Environment.ENVIRONMENT_BROWSER,
            # excluded_predefined_functions=["drag_and_drop"],  # prune if desired
        ))],
    )

    with sync_playwright() as p:
        # Chromium's own sandbox stays ON; run this process inside a disposable
        # outer sandbox (Docker/VM) rather than passing --no-sandbox.
        browser = p.chromium.launch(headless=False)
        context = browser.new_context(viewport={"width": VIEWPORT_W, "height": VIEWPORT_H})
        page = context.new_page()

        # Validate the coordinate-mapping basis matches the ACTUAL viewport.
        vp = page.viewport_size
        if vp and (vp["width"] != VIEWPORT_W or vp["height"] != VIEWPORT_H):
            sys.exit(f"Viewport mismatch {vp} vs mapping basis ({VIEWPORT_W}x{VIEWPORT_H}); coords would be wrong.")

        if not is_allowed(INITIAL_URL):
            sys.exit(f"INITIAL_URL {INITIAL_URL!r} not in allowlist.")
        page.goto(INITIAL_URL); page.wait_for_load_state()

        # Seed: user goal + first screenshot.
        contents = [types.Content(role="user", parts=[
            types.Part.from_text(text=GOAL),
            types.Part.from_bytes(data=screenshot(page), mime_type="image/png"),
        ])]

        recent = []  # per-turn action signatures for stall detection

        for step in range(1, MAX_STEPS + 1):
            print(f"\n--- step {step}/{MAX_STEPS} ---")
            # THINK
            response = client.models.generate_content(model=MODEL, contents=contents, config=config)
            model_content = response.candidates[0].content
            contents.append(model_content)  # keep model turn in history

            # Collect ALL function_call parts (usually one for 2.5, but be safe:
            # the API expects exactly one function_response per function_call).
            function_calls = []
            for part in (model_content.parts or []):
                if getattr(part, "text", None):
                    print(f"[model] {part.text}")
                if getattr(part, "function_call", None):
                    function_calls.append(part.function_call)

            if not function_calls:  # only text => final answer, done
                print("\nAgent finished (no further action.)"); break

            # STALL DETECTION: same action(s) repeated -> stop wasting steps.
            turn_sig = json.dumps(
                [(fc.name, dict(fc.args or {})) for fc in function_calls],
                sort_keys=True, default=str)
            recent.append(turn_sig)
            if len(recent) >= STALL_REPEATS and all(s == turn_sig for s in recent[-STALL_REPEATS:]):
                print(f"[stall] identical action repeated {STALL_REPEATS}x; stopping."); break

            response_parts = []  # one function_response per call, then one screenshot
            stop = False
            for function_call in function_calls:
                name = function_call.name
                args = dict(function_call.args or {})
                print(f"[action] {name}({args})")

                # SAFETY GATE (block-before-act). Fails safe if signal absent.
                extra_fr = {}
                safety = args.pop("safety_decision", None)
                if safety:
                    decision, explanation = safety.get("decision"), safety.get("explanation", "")
                    if decision == "blocked":
                        print(f"[safety] BLOCKED: {explanation}. Stopping.")
                        stop = True; break
                    if decision == "require_confirmation":
                        print(f"[safety] {explanation}")
                        if not confirm("Model requests confirmation. Proceed?"):
                            print("User declined. Stopping.")
                            stop = True; break
                        extra_fr["safety_acknowledgement"] = "true"  # only after real consent

                # ACT (all exceptions become recoverable feedback, never a crash).
                try:
                    error = execute_action(page, name, args)
                except Exception as e:
                    error = f"execution error in {name}: {type(e).__name__}: {e}"
                if error:
                    print(f"[exec] {error}")

                # One function_response per function_call.
                fr = {"url": page.url}
                if error:
                    fr["error"] = error
                fr.update(extra_fr)
                response_parts.append(types.Part.from_function_response(name=name, response=fr))

            if stop:
                break

            # FEEDBACK: all function_responses + ONE fresh screenshot, same user turn.
            response_parts.append(types.Part.from_bytes(data=screenshot(page), mime_type="image/png"))
            contents.append(types.Content(role="user", parts=response_parts))
            _prune_old_screenshots(contents)
        else:
            print(f"\nReached MAX_STEPS ({MAX_STEPS}); stopping.")

        browser.close()


if __name__ == "__main__":
    run()
