"""Discover: search Hugging Face for chat models Ollama can run, and work out
which file sizes (quantizations) a repo offers.

Ollama can pull any public GGUF repo straight from Hugging Face as
`hf.co/<user>/<repo>:<quant>`, so "download" is just a normal pull through the
Updates queue (gui.Api.start_updates), on the host Bootleg Claude runs on
(model_updates.pull -> host_link). This module only searches and lists:
  - search(): GGUF repos whose pipeline is chat (text or image+text -> text),
    public and not gated (gated repos need a login Ollama doesn't have).
  - quants(): the single-file GGUF quantizations in a repo with their sizes,
    plus a recommended pick that fits the host's memory (budget_gb; the Mac's
    by default). Split (multi-part) GGUFs are reported but marked unsupported;
    Ollama's hf.co pulls want one file.
Stdlib only, fails soft (returns an error string instead of raising).
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
import urllib.parse
import urllib.request

API = "https://huggingface.co/api/models"
CHAT_PIPELINES = {"text-generation", "image-text-to-text"}
SORTS = {"trending": "trendingScore", "new": "trendingScore",
         "downloads": "downloads", "likes": "likes"}
NEW_DAYS = 30   # "New this month": trending repos created in the last N days
UNFILTERED_QUERIES = ("abliterated", "uncensored", "heretic")
UNFILTERED_RE = re.compile(r"abliterat|uncensor|heretic|dolphin|unfilter", re.I)
# What a single model may take on the 128GB Mac Studio (GPU wired limit ~96GB,
# minus room for the context cache).
MAC_BUDGET_GB = 88.0

_QUANT_RE = re.compile(
    r"((?:UD-)?(?:I?Q\d(?:_[A-Z0-9]+)*|BF16|F16|F32|FP16|FP8|MXFP4(?:_MOE)?|NVFP4))", re.I)
_SPLIT_RE = re.compile(r"-(\d{5})-of-(\d{5})\.gguf$", re.I)
# Preference when recommending, best quality first.
_PREFERRED = ["Q8_0", "Q6_K", "Q6_K_L", "Q5_K_M", "UD-Q4_K_XL", "Q4_K_M", "Q4_K_S",
              "IQ4_XS", "Q3_K_M", "IQ3_M", "Q3_K_S", "Q2_K"]


def _get(url: str, timeout: float = 15.0):
    req = urllib.request.Request(url, headers={"User-Agent": "bootleg-claude"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _params_b(name: str):
    m = re.search(r"(\d+(?:\.\d+)?)\s*[bB](?![a-z])", name.split("/")[-1])
    return float(m.group(1)) if m else None


def _row(m: dict) -> dict:
    rid = m.get("id") or m.get("modelId") or ""
    tags = m.get("tags") or []
    base = next((t.split(":", 2)[-1] for t in tags if t.startswith("base_model:quantized:")), None) \
        or next((t.split(":", 1)[-1] for t in tags if t.startswith("base_model:")
                 and t.count(":") == 1), None)
    return {
        "id": rid,
        "author": rid.split("/")[0] if "/" in rid else "",
        "name": rid.split("/")[-1],
        "likes": m.get("likes") or 0,
        "downloads": m.get("downloads") or 0,
        "trending": m.get("trendingScore") or 0,
        "created": m.get("createdAt"),
        "vision": m.get("pipeline_tag") == "image-text-to-text",
        "unfiltered": bool(UNFILTERED_RE.search(rid) or UNFILTERED_RE.search(base or "")),
        "base": base,
        "params_b": _params_b(rid),
    }


def _is_chat(m: dict) -> bool:
    if m.get("private") or m.get("gated"):
        return False
    tags = m.get("tags") or []
    return m.get("pipeline_tag") in CHAT_PIPELINES or (
        m.get("pipeline_tag") is None and "conversational" in tags)


def _query(search: str, sort: str, limit: int) -> list[dict]:
    params = {"filter": "gguf", "sort": SORTS.get(sort, "trendingScore"),
              "direction": "-1", "limit": str(limit), "full": "true"}
    if search:
        params["search"] = search
    return _get(f"{API}?{urllib.parse.urlencode(params)}")


def search(query: str = "", sort: str = "trending", unfiltered: bool = False,
           limit: int = 40) -> dict:
    """{"results": [...], "error": str|None}. Sorted the way HF sorted them."""
    query = (query or "").strip()
    try:
        if unfiltered:
            # HF search is a substring match on the repo id, so ask for each
            # unfiltered keyword (narrowed by the user's text afterwards).
            seen, raw = set(), []
            for word in UNFILTERED_QUERIES:
                for m in _query(word, sort, 60):
                    if m.get("id") not in seen:
                        seen.add(m.get("id"))
                        raw.append(m)
            if query:
                raw = [m for m in raw if query.lower() in (m.get("id") or "").lower()]
            key = SORTS.get(sort, "trendingScore")
            raw.sort(key=lambda m: m.get(key) or 0, reverse=True)
        else:
            raw = _query(query, sort, 100)
        rows = [_row(m) for m in raw if _is_chat(m)]
        if sort == "new":
            cutoff = datetime.now(timezone.utc) - timedelta(days=NEW_DAYS)
            rows = [r for r in rows if r["created"] and
                    datetime.fromisoformat(r["created"].replace("Z", "+00:00")) >= cutoff]
            rows.sort(key=lambda r: r["created"], reverse=True)
        return {"results": rows[:limit], "error": None}
    except Exception as e:  # noqa: BLE001 - offline / rate limited
        return {"results": [], "error": f"Hugging Face search failed: {e}"}


def quants(repo: str, budget_gb: float | None = MAC_BUDGET_GB) -> dict:
    """{"repo", "quants": [{quant, size, split, pull, fits}], "recommended", "error"}.
    budget_gb: what one model may take on the host (None = unknown: everything fits)."""
    try:
        tree = _get(f"{API}/{urllib.parse.quote(repo, safe='/')}/tree/main?recursive=true")
    except Exception as e:  # noqa: BLE001
        return {"repo": repo, "quants": [], "recommended": None,
                "error": f"couldn't list files: {e}"}
    # Group files into models first (the parts of a split GGUF are one model),
    # then keep one model per quant label. Repos that ship several variants of
    # the same quant (NEO/CODER/...) get the first one; Ollama's hf.co:<quant>
    # pull resolves the label the same way.
    groups: dict[str, dict] = {}
    for f in sorted(tree, key=lambda f: f.get("path") or ""):
        path = f.get("path") or ""
        if f.get("type") != "file" or not path.lower().endswith(".gguf"):
            continue
        fname = path.split("/")[-1]
        if "mmproj" in fname.lower():          # vision projector, pulled alongside
            continue
        m = _QUANT_RE.search(fname)
        if not m:
            continue
        split = bool(_SPLIT_RE.search(fname))
        key = _SPLIT_RE.sub("", path)
        g = groups.setdefault(key, {"quant": m.group(1).upper(), "size": 0, "split": split})
        g["size"] += (f.get("lfs") or {}).get("size") or f.get("size") or 0
    found: dict[str, dict] = {}
    for g in groups.values():
        found.setdefault(g["quant"], dict(g))
    rows = sorted(found.values(), key=lambda r: r["size"])
    for r in rows:
        r["pull"] = f"hf.co/{repo}:{r['quant']}"
        r["fits"] = budget_gb is None or r["size"] / 1e9 <= budget_gb
    usable = [r for r in rows if r["fits"] and not r["split"]]
    # Big models: step down from Q8 to keep speed reasonable (on a small host, sooner).
    q8_cap = 40e9 if budget_gb is None else min(40e9, budget_gb * 1e9 * 0.5)
    rec = None
    for q in _PREFERRED:
        hit = next((r for r in usable if r["quant"] == q), None)
        if hit and not (q == "Q8_0" and hit["size"] > q8_cap):
            rec = hit["quant"]
            break
    if rec is None and usable:
        rec = usable[-1]["quant"]
    return {"repo": repo, "quants": rows, "recommended": rec, "error": None}
