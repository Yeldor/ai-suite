"""Curated registry of routable models + reconciliation against a live Ollama.

This is the *catalog* the router picks from. Two provider families are
expressible so cross-provider routing works:
  - ollama  : local models served over Ollama (inference via the native
              /api/chat endpoint; lifecycle via the other /api/* endpoints).
  - gemini  : Google cloud models (GeminiBrain).

IMPORTANT — advertised vs. actual:
  Every numeric/capability field below (tool_capable, typical_context,
  approx_ram_gb, est_tok_s) is an ADVERTISED PRIOR. Sizes, quantization, and
  even tool-calling support vary by the exact tag you pulled. Call
  `ModelRegistry.reconcile()` to overwrite the priors with what the live server
  actually reports (GET /api/tags for what is installed, POST /api/show for the
  real capabilities, thinking levels and context length). The router must
  consult `is_tool_capable` and `context_length`, which prefer the reconciled
  runtime truth when known.

Discovery: reconcile() also adds a generic record for any INSTALLED chat model
that isn't in the curated list, so whatever you `ollama pull` shows up in the
picker without editing this file.

Speed: `expected_tok_s` is the measured generation speed when we have one
(learned from real turns and persisted to model_speeds.<host>.json by the
ModelManager), else the curated prior. The GUI sorts the picker by it.
Load time works the same way (`expected_load_s`, model_loads.<host>.json, learned
from real model switches) and drives the GUI's loading progress bar. Both are
kept per host (a model runs at very different speeds on the Mac and on a PC card).

Which Ollama: the host Chat-Bot runs on (host_link: the Mac through its
tunnel, this computer's private Ollama, or a LAN host). For this computer before
its Ollama has started, reconcile() reads the installed models from disk
(host_link.local_models) so browsing the list never starts or loads anything; the
first model load starts Ollama and reconciles again for the real capabilities.

Nothing here imports a provider SDK; only stdlib + config. Reconciliation talks
to Ollama over plain HTTP (urllib) so importing this module never drags in the
requests / google-genai packages.
"""
from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Optional

import config
import host_link

# The pre-host single files. Still read once: they become the Mac's per-host files
# (host_link.speeds_path / loads_path) and are kept as they are.
SPEEDS_FILE = os.path.abspath(
    os.environ.get("MODEL_SPEEDS_FILE",
                   os.path.join(os.path.dirname(__file__), "model_speeds.json"))
)
LOADS_FILE = os.path.abspath(
    os.environ.get("MODEL_LOADS_FILE",
                   os.path.join(os.path.dirname(__file__), "model_loads.json"))
)
# Cold-load prior when a model has never been timed: seconds per resident GB
# (fits the Mac Studio's SSD; real switches replace it quickly).
_LOAD_S_PER_GB = 0.45

# Models at or above this resident size are "heavy": the GUI asks before
# loading one (slow cold load, and it evicts everything else on the Mac).
HEAVY_RAM_GB = 40.0


# --------------------------------------------------------------------------- #
# Record
# --------------------------------------------------------------------------- #
@dataclass
class ModelRecord:
    tag: str                 # what you pass as the model id (e.g. "flint:40b")
    human_name: str
    provider: str            # "ollama" | "gemini"
    roles: list[str]         # e.g. ["coding"], ["reasoning","big"], ["tool-specialist"]
    approx_ram_gb: float     # rough RESIDENT footprint; verify on your box
    tool_capable: bool       # ADVERTISED prior; runtime capabilities override
    typical_context: int     # TYPICAL family max ctx; verify via /api/show
    speed_tier: int = 3      # 1=slow/heavy .. 4=fast/light (routing tie-breaker)
    note: str = ""
    is_default: bool = False
    est_tok_s: Optional[float] = None   # prior generation speed on the Mac Studio
    vision: bool = False
    discovered: bool = False            # auto-added by reconcile(), not curated
    uncensored: bool = False            # abliterated / uncensored fine-tune

    # --- populated by reconcile(); None means "not checked / server unreachable"
    available: Optional[bool] = None
    tool_capable_actual: Optional[bool] = None
    actual_context: Optional[int] = None
    installed_name: Optional[str] = None  # exact tag the server reports, e.g. "qwen3:latest"
    thinking_values: Optional[list] = None  # /api/show thinking.values, e.g. [False, "low", "max"]
    thinking_default: object = None         # /api/show thinking.default
    measured_tok_s: Optional[float] = None  # learned from real turns
    measured_load_s: Optional[float] = None # learned from real cold loads
    # The model's template always opens a <think> block (older Ollama templates,
    # e.g. qwen3 pulled long ago): thinking can't be switched off, and asking for
    # think=false only makes the reasoning leak into the answer.
    think_forced: bool = False

    @property
    def is_tool_capable(self) -> bool:
        """Runtime truth if we have it, else the advertised prior."""
        if self.tool_capable_actual is not None:
            return self.tool_capable_actual
        return self.tool_capable

    @property
    def context_length(self) -> int:
        """Best known max context: reconciled value if present, else the prior."""
        return self.actual_context or self.typical_context

    @property
    def is_available(self) -> bool:
        """True only if we positively confirmed availability. Unknown (None) is
        treated as NOT available for routing, so we never route into a model we
        could not verify exists."""
        return self.available is True

    @property
    def expected_tok_s(self) -> Optional[float]:
        return self.measured_tok_s or self.est_tok_s

    @property
    def heavy(self) -> bool:
        return self.provider == "ollama" and (self.approx_ram_gb or 0) >= HEAVY_RAM_GB


# --------------------------------------------------------------------------- #
# The curated catalog (refreshed 2026-10-25 against ollama.com/library)
# --------------------------------------------------------------------------- #
# Role vocabulary used by the router:
#   "fast", "router", "light", "general", "coding",
#   "reasoning", "big", "tool-specialist", "big-context", "vision", "cloud"
# est_tok_s were measured on the 128GB Mac Studio on 2026-10-25 (220-token
# replies, thinking off); real turns keep refining them via model_speeds.json.
_CURATED: list[ModelRecord] = [
    # --- October 2026 additions ------------------------------------------- #
    ModelRecord(
        tag="nemotron-3.5-bolt:e4b", human_name="Nemotron 3.5 Bolt", provider="ollama",
        roles=["fast", "router", "light", "general", "vision"],
        approx_ram_gb=8.0, tool_capable=True, typical_context=131072, speed_tier=4,
        est_tok_s=66, vision=True,
        note="NVIDIA, Oct 2026. Gemma-4-E4B base (8B total / 4B effective) with a "
             "DFlash draft model for speculative decoding. Vision + audio + tools + "
             "thinking, 128K ctx. The cheap hot model for routing and quick turns.",
    ),
    ModelRecord(
        tag="flint:40b", human_name="Flint 40B (coding agent)", provider="ollama",
        roles=["coding", "general", "fast"],
        approx_ram_gb=23.0, tool_capable=True, typical_context=262144, speed_tier=4,
        est_tok_s=78,
        note="Recursive, Oct 2026. 39.8B MoE with ~2.5B active, built for coding "
             "agents (multi-turn tool use over repos). Publisher-reported SWE-bench "
             "Verified 74.2%, Terminal-Bench 2.1 54.9%. 256K ctx. Best for Code Mode.",
    ),
    ModelRecord(
        tag="bonsai-2:27b", human_name="Bonsai 2 27B (ternary)", provider="ollama",
        roles=["general", "vision", "light"],
        approx_ram_gb=9.0, tool_capable=True, typical_context=262144, speed_tier=3,
        est_tok_s=22, vision=True,
        note="Prism ML, Oct 2026. 27B with ternary (-1/0/+1) weights: ~half the size "
             "of a 4-bit model at near full-precision quality. Vision + tools + "
             "thinking, 256K ctx.",
    ),
    ModelRecord(
        tag="nemotron-3.5-super:120b-a12b-nvfp4", human_name="Nemotron 3.5 Super 120B",
        provider="ollama",
        roles=["reasoning", "big", "big-context", "vision", "general"],
        approx_ram_gb=80.0, tool_capable=True, typical_context=1048576, speed_tier=1,
        est_tok_s=32, vision=True,
        note="NVIDIA, Oct 2026. 120B hybrid Mamba-2/Transformer MoE, 12B active, "
             "C-RADIO vision encoder, 1M ctx, MLX NVFP4 build. NVIDIA's flagship open "
             "model — the deepest local reasoner. Takes most of the Mac's memory.",
    ),
    # --- pulled 2026-09-30 ------------------------------------------------- #
    ModelRecord(
        tag="nemotron-3.5-lightning:30b", human_name="Nemotron 3.5 Lightning 30B",
        provider="ollama",
        roles=["general", "coding", "fast", "reasoning"],
        approx_ram_gb=25.0, tool_capable=True, typical_context=1048576, speed_tier=4,
        est_tok_s=75, is_default=True,
        note="NVIDIA hybrid Mamba MoE. The daily driver: fast, strong tool calling, "
             "thinking on/medium/off, 1M ctx.",
    ),
    ModelRecord(
        tag="muse-glimmer:30b", human_name="Muse Glimmer 30B", provider="ollama",
        roles=["vision", "general", "reasoning"],
        approx_ram_gb=18.0, tool_capable=True, typical_context=131072, speed_tier=2,
        est_tok_s=21, vision=True,
        note="Meta. Vision + tools, five thinking levels (off/low/medium/high/max) — "
             "the model the effort scale maps onto most directly.",
    ),
    ModelRecord(
        tag="laguna-s-2.1:nvfp4", human_name="Laguna S 2.1", provider="ollama",
        roles=["reasoning", "big", "coding"],
        approx_ram_gb=66.0, tool_capable=True, typical_context=1048576, speed_tier=1,
        est_tok_s=43,
        note="118B MoE (~8B active), MLX NVFP4. Heavy hitter for big tasks. Also "
             "used by the PlexMix jobs on the Mac — leave it installed.",
    ),
    # --- uncensored set, pulled 2026-11-12 ------------------------------- #
    # Speeds are priors for the M1 Ultra until real turns measure them.
    ModelRecord(
        tag="dolphin-venice:24b", human_name="Dolphin Venice 24B", provider="ollama",
        roles=["general"], uncensored=True,
        approx_ram_gb=25.0, tool_capable=True, typical_context=32768, speed_tier=2,
        est_tok_s=25,
        note="Dolphin-Mistral-24B-Venice-Edition (Cognitive Computations x Venice.ai, "
             "Q8_0 from bartowski). Mistral Small 24B tuned to follow the system prompt "
             "with no refusals. Alias of hf.co/bartowski/cognitivecomputations_Dolphin-"
             "Mistral-24B-Venice-Edition-GGUF:Q8_0.",
    ),
    ModelRecord(
        tag="hermes-4.3:36b", human_name="Hermes 4.3 36B", provider="ollama",
        roles=["general", "reasoning"], uncensored=True,
        approx_ram_gb=30.0, tool_capable=True, typical_context=131072, speed_tier=2,
        est_tok_s=16,
        note="Nous Research Hermes 4.3 (Seed-OSS-36B base, official Q6_K GGUF). Hybrid "
             "reasoning, highly steerable, low refusal. Alias of "
             "hf.co/NousResearch/Hermes-4.3-36B-GGUF:Q6_K.",
    ),
    ModelRecord(
        tag="huihui_ai/gemma-4-abliterated:48b", human_name="Gemma 4 48B (abliterated)",
        provider="ollama", roles=["general", "vision", "reasoning"], uncensored=True,
        approx_ram_gb=33.0, tool_capable=True, typical_context=262144, speed_tier=4,
        est_tok_s=79, vision=True,
        note="Google Gemma 4 48B mixture-of-experts (256 experts) with the refusal "
             "direction removed (huihui_ai). Vision, tools, thinking, 256K context. "
             "Measured 79 tok/s on the M1 Ultra.",
    ),
    ModelRecord(
        tag="huihui_ai/gpt-oss-abliterated:120b", human_name="gpt-oss 120B (abliterated)",
        provider="ollama", roles=["reasoning", "big"], uncensored=True,
        approx_ram_gb=65.0, tool_capable=True, typical_context=131072, speed_tier=1,
        est_tok_s=66,
        note="OpenAI's open-weight 117B MoE (5.1B active) reasoner with refusals "
             "removed (huihui_ai). Heavy, but fast for its size.",
    ),
    # --- uncensored, small enough for a 6 GB card (RTX 4050), added 2026-12-25 --- #
    ModelRecord(
        tag="huihui_ai/granite4.1-abliterated:8b", human_name="Granite 4.1 8B (abliterated)",
        provider="ollama", roles=["general", "tool-specialist"], uncensored=True,
        approx_ram_gb=6.2, tool_capable=True, typical_context=131072, speed_tier=4,
        note="IBM Granite 4.1 8B with the refusal direction removed (huihui_ai). Text only, no "
             "thinking. The most dependable small one at acting on web pages: 3 of 3 bulk tasks.",
    ),
    ModelRecord(
        tag="huihui_ai/qwen3.5-abliterated:9b", human_name="Qwen 3.5 9B (abliterated)",
        provider="ollama", roles=["general", "vision", "reasoning"], uncensored=True,
        approx_ram_gb=6.6, tool_capable=True, typical_context=262144, speed_tier=4, vision=True,
        note="Alibaba's Qwen 3.5 9B with the refusal direction removed (huihui_ai). Vision, tools, thinking.",
    ),
    ModelRecord(
        tag="huihui_ai/qwen3.5-abliterated:4b", human_name="Qwen 3.5 4B (abliterated)",
        provider="ollama", roles=["general", "vision"], uncensored=True,
        approx_ram_gb=3.3, tool_capable=True, typical_context=262144, speed_tier=4, vision=True,
        note="The 4B sibling (huihui_ai): about 3 GB of graphics memory. Vision, tools, thinking.",
    ),
    # --- older installed models ------------------------------------------- #
    ModelRecord(
        tag="llama3.1:70b", human_name="Llama 3.1 70B", provider="ollama",
        roles=["general"],
        approx_ram_gb=42.0, tool_capable=True, typical_context=131072, speed_tier=1,
        est_tok_s=9,
        note="Dense 70B (Jul 2024). Superseded by Llama 3.3; kept because it's installed.",
    ),
    ModelRecord(
        tag="llama3.3", human_name="Llama 3.3 70B", provider="ollama",
        roles=["big-context", "general"],
        approx_ram_gb=42.0, tool_capable=True, typical_context=131072, speed_tier=1,
        est_tok_s=9,
        note="Dense 70B (Dec 2024). Slow on Apple Silicon next to the MoE models; "
             "kept because it's installed.",
    ),
    ModelRecord(
        tag="qwen3:8b", human_name="Qwen3 8B", provider="ollama",
        roles=["router", "light", "fast", "general"],
        approx_ram_gb=6.0, tool_capable=True, typical_context=40960, speed_tier=4,
        est_tok_s=64,
        note="Small 2025 model; superseded by Nemotron 3.5 Bolt as the router.",
    ),

    # --- Gemini: cross-provider entries ------------------------------------ #
    ModelRecord(
        tag="gemini-2.0-flash", human_name="Gemini 2.0 Flash (cloud)",
        provider="gemini",
        roles=["cloud", "general", "fast", "vision", "big-context"],
        approx_ram_gb=0.0, tool_capable=True, typical_context=1_000_000, speed_tier=4,
        est_tok_s=150, vision=True,
        note="Cloud fallback. Requires GOOGLE_API_KEY or GEMINI_API_KEY AND a billed "
             "project (the free tier returns 429 limit:0 for this project).",
    ),
]

DEFAULT_OLLAMA_TAG = "nemotron-3.5-lightning:30b"
DEFAULT_ROUTER_TAG = "nemotron-3.5-bolt:e4b"   # small hot model for auto_llm routing

# Short, plain-English "what's this good for" line per model, shown in the GUI
# model picker (Gemini-style: one line under the name).
_BLURBS = {
    "nemotron-3.5-bolt:e4b": "NVIDIA's tiny speedster — instant answers, reads images",
    "flint:40b": "Recursive's coding agent — edits, builds and fixes code",
    "bonsai-2:27b": "Prism ML's compact all-rounder — everyday questions, reads images",
    "nemotron-3.5-super:120b-a12b-nvfp4": "NVIDIA's flagship — deepest thinking, huge context",
    "nemotron-3.5-lightning:30b": "NVIDIA's fast daily driver — reliable tools + reasoning",
    "muse-glimmer:30b": "Meta's vision model — reads images, five thinking levels",
    "laguna-s-2.1:nvfp4": "Laguna 118B heavy hitter — big reasoning and multi-file code",
    "llama3.3": "Meta's older 70B (Dec 2024) — long context, slow",
    "llama3.1:70b": "Meta's older 70B (2024) — slow, superseded by Llama 3.3",
    "qwen3:8b": "Alibaba's small 2025 model — quick but dated",
    "dolphin-venice:24b": "Mistral 24B tuned by Dolphin x Venice — no refusals, great for roleplay",
    "hermes-4.3:36b": "Nous Research's steerable model — does what your system prompt says",
    "huihui_ai/gemma-4-abliterated:48b": "Google's Gemma 4 with its refusal filter cut out — reads images",
    "huihui_ai/granite4.1-abliterated:8b": "IBM's small worker, unfiltered — best small one for clicking and forms",
    "huihui_ai/qwen3.5-abliterated:9b": "Alibaba's 9B, unfiltered — chat, reasoning, reads images",
    "huihui_ai/qwen3.5-abliterated:4b": "Alibaba's 4B, unfiltered — quickest, light on memory, reads images",
    "huihui_ai/gpt-oss-abliterated:120b": "OpenAI's open reasoner with its refusal filter cut out",
    "gemini-2.0-flash": "Google cloud model — needs a billed API key",
}

# Names that mark a model as unfiltered when it isn't in the catalog.
_UNCENSORED_RE = re.compile(r"abliterat|uncensor|dolphin|heretic|unfilter", re.I)

# A template whose very last output is an unconditional "<think>" (only {{ end }}
# tags after it) starts every reply inside a thinking block.
_THINK_PREFILL_RE = re.compile(r"<think>\s*(?:\{\{-?\s*end\s*-?\}\}\s*)*$")


def forces_thinking(template) -> bool:
    return isinstance(template, str) and bool(_THINK_PREFILL_RE.search(template.strip()))


def pretty_name(name: str) -> str:
    """'hf.co/bartowski/Some-Model-GGUF:Q8_0' -> 'Some-Model (Q8_0)'."""
    if not name.lower().startswith("hf.co/"):
        return name
    repo, _, quant = name[6:].partition(":")
    base = re.sub(r"[-_.]?gguf$", "", repo.split("/")[-1], flags=re.I)
    return f"{base} ({quant})" if quant else base


def describe(rec: "ModelRecord") -> str:
    """One-line 'what is this' for the picker. Curated blurb if we have one,
    otherwise built from what the server reported about the model."""
    if rec.tag in _BLURBS:
        return _BLURBS[rec.tag]
    bits = []
    if rec.approx_ram_gb:
        bits.append(f"{rec.approx_ram_gb:.0f} GB")
    if rec.is_tool_capable:
        bits.append("uses tools")
    if rec.thinking_values and any(v is not False for v in rec.thinking_values):
        bits.append("thinks")
    if rec.vision:
        bits.append("reads images")
    kind = "Unfiltered local model" if rec.uncensored else "Local model"
    return kind + (" — " + ", ".join(bits) if bits else "")


# --------------------------------------------------------------------------- #
# HTTP helpers (native Ollama /api/*). All fail SOFT: return None on any error.
# --------------------------------------------------------------------------- #
def native_base_url() -> str:
    """The native Ollama base (no /v1) of the host Chat-Bot runs on; '' while
    this computer's private Ollama hasn't started yet."""
    return host_link.ollama_base() or ""


# Requests to the host's Ollama never go through a system proxy.
_DIRECT = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _http_json(path: str, payload: Optional[dict] = None, timeout: float = 3.0):
    """GET (payload=None) or POST a native /api/* endpoint, return parsed JSON or
    None on any failure (or when the host's Ollama isn't started). Never raises."""
    base = native_base_url()
    if not base:
        return None
    url = f"{base}{path}"
    headers = dict(host_link.ollama_headers())
    try:
        if payload is None:
            req = urllib.request.Request(url, method="GET", headers=headers)
        else:
            data = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"
            req = urllib.request.Request(url, data=data, method="POST", headers=headers)
        with _DIRECT.open(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8")
        return json.loads(body) if body else {}
    except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError,
            ValueError, OSError):
        return None


def _context_from_model_info(model_info: dict) -> Optional[int]:
    """model_info holds the max ctx under an architecture-prefixed key, e.g.
    'qwen3.context_length' / 'llama.context_length'. Read it generically."""
    if not isinstance(model_info, dict):
        return None
    for k, v in model_info.items():
        if k.endswith(".context_length"):
            try:
                return int(v)
            except (TypeError, ValueError):
                return None
    return None


def load_speeds(path: Optional[str] = None) -> dict:
    """{tag: number} from a learned-stats file (speeds or load times). Default:
    the current host's speeds file."""
    path = path or host_link.speeds_path()
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
        return {str(k): float(v) for k, v in d.items()} if isinstance(d, dict) else {}
    except (OSError, ValueError, TypeError):
        return {}


def save_speeds(speeds: dict, path: Optional[str] = None) -> None:
    path = path or host_link.speeds_path()
    tmp = path + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(speeds, f, indent=2, sort_keys=True)
        os.replace(tmp, path)
    except OSError:
        pass


# --------------------------------------------------------------------------- #
# Registry
# --------------------------------------------------------------------------- #
class ModelRegistry:
    def __init__(self, records: Optional[list[ModelRecord]] = None):
        # Deep-ish copy so reconciliation on one registry doesn't mutate the
        # module-level catalog shared by other callers.
        src = records if records is not None else _CURATED
        self._records: dict[str, ModelRecord] = {
            r.tag: ModelRecord(**{k: getattr(r, k) for k in r.__dataclass_fields__})
            for r in src
        }
        # One registry per host: what it learns goes to that host's files, even if
        # the target changes while a turn is still finishing.
        self.node_id = host_link.current_id()
        self.speeds_file = host_link.speeds_path(self.node_id)
        self.loads_file = host_link.loads_path(self.node_id)
        for tag, tok_s in load_speeds(self.speeds_file).items():
            if tag in self._records:
                self._records[tag].measured_tok_s = tok_s
        for tag, secs in load_speeds(self.loads_file).items():
            if tag in self._records:
                self._records[tag].measured_load_s = secs
        # Set by reconcile() when the list came from this computer's disk because its
        # Ollama isn't started yet (capabilities are then partly guessed).
        self.listed_from_disk: bool = False
        self._disk: Optional[dict] = None
        # Set by reconcile(): was a live reconcile attempted, and was the Ollama
        # server reachable when it ran? None = not reconciled yet. These let
        # callers tell "model genuinely missing" (available False) apart from
        # "couldn't check because the server was down" (available None + reachable
        # False) apart from "ran with --no-reconcile" (available None + reachable None).
        self.reconciled: bool = False
        self.ollama_reachable: Optional[bool] = None

    # --- lookup ------------------------------------------------------------ #
    def all(self) -> list[ModelRecord]:
        return list(self._records.values())

    def get(self, tag: str) -> Optional[ModelRecord]:
        rec = self._records.get(tag)
        if rec is not None:
            return rec
        # Tolerate tag/family aliases: "llama3.3:latest" -> "llama3.3".
        for r in self._records.values():
            if r.installed_name == tag:
                return r
        base = tag.split(":", 1)[0]
        for r in self._records.values():
            if r.tag == base:
                return r
        return None

    def default(self) -> ModelRecord:
        for r in self._records.values():
            if r.is_default:
                return r
        return self._records[DEFAULT_OLLAMA_TAG]

    def by_role(self, role: str, only_available: bool = True,
                tool_only: bool = False) -> list[ModelRecord]:
        out = []
        for r in self._records.values():
            if role not in r.roles:
                continue
            if only_available and not r.is_available:
                continue
            if tool_only and not r.is_tool_capable:
                continue
            out.append(r)
        # Fastest first (best routing tie-break).
        out.sort(key=lambda r: r.speed_tier, reverse=True)
        return out

    def available(self, tool_only: bool = False) -> list[ModelRecord]:
        return [
            r for r in self._records.values()
            if r.is_available and (not tool_only or r.is_tool_capable)
        ]

    def record_speed(self, tag: str, tok_s: float) -> None:
        """Fold a measured tok/s into the model's learned speed (EMA) and persist."""
        rec = self.get(tag)
        if rec is None or not tok_s or tok_s <= 0:
            return
        prev = rec.measured_tok_s
        rec.measured_tok_s = round(tok_s if prev is None else 0.7 * prev + 0.3 * tok_s, 1)
        save_speeds({r.tag: r.measured_tok_s for r in self._records.values()
                     if r.measured_tok_s}, self.speeds_file)

    def expected_load_s(self, rec: ModelRecord) -> float:
        """How long a cold load of this model should take (learned, else a
        size-based prior). Cloud models don't load."""
        if rec.provider != "ollama":
            return 0.0
        if rec.measured_load_s:
            return rec.measured_load_s
        return max(1.5, round((rec.approx_ram_gb or 0) * _LOAD_S_PER_GB, 1))

    def record_load(self, tag: str, secs: float) -> None:
        """Fold a timed cold load into the model's learned load time (EMA)."""
        rec = self.get(tag)
        if rec is None or not secs or secs <= 0:
            return
        prev = rec.measured_load_s
        rec.measured_load_s = round(secs if prev is None else 0.6 * prev + 0.4 * secs, 1)
        save_speeds({r.tag: r.measured_load_s for r in self._records.values()
                     if r.measured_load_s}, self.loads_file)

    def forget_measurements(self, tag: str) -> None:
        """A model's weights changed (updated): drop its learned speed and load
        time so the picker re-learns them instead of trusting the old build."""
        rec = self.get(tag)
        if rec is None:
            return
        rec.measured_tok_s = rec.measured_load_s = None
        save_speeds({r.tag: r.measured_tok_s for r in self._records.values()
                     if r.measured_tok_s}, self.speeds_file)
        save_speeds({r.tag: r.measured_load_s for r in self._records.values()
                     if r.measured_load_s}, self.loads_file)

    # --- reconciliation ---------------------------------------------------- #
    def reconcile(self, timeout: float = 3.0) -> "ModelRegistry":
        """Overwrite advertised priors with live server truth, in place.

        - ollama records: available iff installed (GET /api/tags); if installed,
          POST /api/show to read the real `capabilities` (tool support), the
          `thinking` levels and the `*.context_length`.
        - installed chat models missing from the catalog get a generic record.
        - gemini records: available iff a Google API key is present in the env.

        Fails soft: if the server is unreachable, ollama `available` stays None
        (== not available for routing) rather than raising. Returns self.

        This computer before its private Ollama has started: the installed list
        comes from disk (no server is started for browsing); see listed_from_disk.
        """
        if self.node_id != host_link.current_id():
            # Built for another host (the target changed): don't mix its records
            # with this one's. The GUI builds a fresh registry on a switch.
            return self
        pending = host_link.lazy_pending()
        self.listed_from_disk = pending
        self._disk = host_link.local_models() if pending else None
        if pending:
            installed = self._disk                # None: Ollama isn't installed here
        else:
            installed = self._installed_ollama()  # dict name->details or None if unreachable
        self.reconciled = True
        self.ollama_reachable = installed is not None

        gemini_ok = bool(os.environ.get("GOOGLE_API_KEY")
                         or os.environ.get("GEMINI_API_KEY"))

        matched: set[str] = set()
        for rec in list(self._records.values()):
            if rec.provider == "gemini":
                rec.available = gemini_ok
                # No local introspection endpoint; keep advertised priors.
                continue

            # provider == "ollama"
            if installed is None:
                rec.available = None          # server unreachable -> unknown
                continue
            match = self._match_installed(rec.tag, installed)
            if match is None:
                rec.available = False
                if rec.discovered:            # uninstalled since discovery
                    del self._records[rec.tag]
                continue
            rec.available = True
            rec.installed_name = match
            matched.add(match)
            self._apply_show(rec, match, timeout=timeout)

        if installed:
            self._discover(installed, matched, timeout)
        return self

    def _discover(self, installed: dict, matched: set, timeout: float) -> None:
        speeds = load_speeds(self.speeds_file)
        loads = load_speeds(self.loads_file)
        # Same weights under two tags (qwen3:latest == qwen3:8b) -> list once.
        seen = {installed[n].get("digest") for n in matched if n in installed}
        for name, details in installed.items():
            if name in matched or name in self._records:
                continue
            digest = details.get("digest")
            if digest and digest in seen:
                continue
            seen.add(digest)
            size_gb = round(float(details.get("size") or 0) / 1e9, 1)
            rec = ModelRecord(
                tag=name, human_name=pretty_name(name), provider="ollama", roles=["general"],
                approx_ram_gb=size_gb, tool_capable=False, typical_context=8192,
                # Memory-bandwidth heuristic for an unknown dense model.
                speed_tier=4 if size_gb < 12 else 3 if size_gb < 30 else 1,
                est_tok_s=round(min(120.0, 500.0 / max(size_gb, 1.0)), 0),
                note="Installed on the server but not in the curated catalog.",
                discovered=True, available=True, installed_name=name,
                uncensored=bool(_UNCENSORED_RE.search(name)),
                measured_tok_s=speeds.get(name), measured_load_s=loads.get(name),
            )
            self._apply_show(rec, name, timeout=timeout)
            if rec.tool_capable_actual is None and rec.actual_context is None:
                continue                      # /api/show failed; don't guess
            if getattr(rec, "_caps", None) and "completion" not in rec._caps:
                continue                      # embedding-only models aren't chat brains
            self._records[name] = rec

    def _installed_ollama(self, timeout: float = 3.0) -> Optional[dict]:
        data = _http_json("/api/tags", None, timeout=timeout)
        if data is None:
            return None
        out = {}
        for m in (data.get("models") or []):
            name = m.get("name") or m.get("model")
            if name:
                out[name] = m
        return out

    @staticmethod
    def _match_installed(tag: str, installed: dict) -> Optional[str]:
        """Return the exact installed name matching a curated tag, or None.
        Handles the implicit ':latest' and family-prefix cases."""
        if tag in installed:
            return tag
        if f"{tag}:latest" in installed:
            return f"{tag}:latest"
        # A curated tag that ALREADY pins a variant (e.g. "flint:40b",
        # "qwen3:8b") must match EXACTLY — never fuzzy-match it to the base family.
        if ":" in tag:
            return None
        # Bare family tag (e.g. curated "llama3.3"): match any installed variant of it.
        for name in installed:
            if name == tag or name.split(":", 1)[0] == tag:
                return name
        return None

    def _apply_show(self, rec: ModelRecord, name: str, timeout: float = 3.0) -> None:
        if self._disk is not None:
            # Listed from disk (this computer's Ollama not started yet): what the
            # model's template says. Context length waits for the real /api/show.
            d = self._disk.get(name) or {}
            caps = list(d.get("capabilities") or [])
            rec._caps = caps
            rec.tool_capable_actual = "tools" in caps
            if "vision" in caps:
                rec.vision = True
            rec.thinking_values = [False, True] if "thinking" in caps else None
            rec.think_forced = bool(d.get("think_forced"))
            return
        show = _http_json("/api/show", {"model": name}, timeout=timeout)
        if not show:
            return
        rec.think_forced = forces_thinking(show.get("template"))
        caps = show.get("capabilities") or []
        if isinstance(caps, list):
            rec._caps = caps
            rec.tool_capable_actual = "tools" in caps
            if "vision" in caps:
                rec.vision = True
            if "thinking" not in caps:
                rec.thinking_values = None
        think = show.get("thinking")
        if isinstance(think, dict) and isinstance(think.get("values"), list):
            rec.thinking_values = list(think["values"])
            rec.thinking_default = think.get("default")
        elif isinstance(caps, list) and "thinking" in caps:
            rec.thinking_values = [False, True]   # capability without metadata: on/off
        ctx = _context_from_model_info(show.get("model_info") or {})
        if ctx:
            rec.actual_context = ctx

    # --- reporting --------------------------------------------------------- #
    def summary_rows(self) -> list[dict]:
        """Flat, printable view for `/models` and the GUI picker."""
        rows = []
        for r in self._records.values():
            if r.available is True:
                avail = "installed"
            elif r.available is False:
                avail = "MISSING"
            else:
                avail = "unknown"
            rows.append({
                "tag": r.tag,
                "name": r.human_name,
                "provider": r.provider,
                "roles": ",".join(r.roles),
                "tools": "yes" if r.is_tool_capable else "no",
                "ctx": r.context_length,
                "ram_gb": r.approx_ram_gb,
                "available": avail,
                "note": r.note,
                "blurb": describe(r),
                "thinking": r.thinking_values,
                "vision": r.vision,
                "heavy": r.heavy,
                "uncensored": r.uncensored,
                "tok_s": r.expected_tok_s,
                "tok_s_measured": r.measured_tok_s is not None,
                "load_s": self.expected_load_s(r),
                "discovered": r.discovered,
            })
        return rows


def build_model_registry(reconcile: bool = True) -> ModelRegistry:
    reg = ModelRegistry()
    if reconcile:
        reg.reconcile()
    return reg
