"""Model-file helpers shared by the host agent (node/agent.py) and the client (visual_builder.py).

Standard library only, Python 3.9+. Public names: MODEL_EXTS, FOLDERS, HF_RE, guess_folder,
target_name, is_model_url.
"""
from __future__ import annotations

import os
import re
import urllib.parse

# File extensions ComfyUI loads model weights from.
MODEL_EXTS = (".safetensors", ".ckpt", ".pt", ".pth", ".bin", ".gguf", ".onnx", ".sft")

# The ComfyUI models/ sub-folders a downloaded file can be put in.
FOLDERS = ["checkpoints", "diffusion_models", "loras", "vae", "text_encoders", "upscale_models",
           "controlnet", "clip_vision", "embeddings", "model_patches", "audio_encoders",
           "latent_upscale_models",
    "style_models", "geometry_estimation", "background_removal", "frame_interpolation", "optical_flow", "detection", "sams", "unet", "clip", "diffusers", "photomaker", "gligen", "hypernetworks", "vae_approx",
]

# https://huggingface.co/<owner>/<repo>/(resolve|blob)/<rev>/<path>  -> groups: repo, rev, path
HF_RE = re.compile(r"https://huggingface\.co/([^/?#]+/[^/?#]+)/(?:resolve|blob)/([^/?#]+)/([^?#]+)")

_MB, _GB = 1_000_000, 1_000_000_000

# File stems that say nothing about which model they are; saved as "<repo>__<name>" instead.
_GENERIC_STEMS = {
    "lora", "loras", "model", "models", "pytorch_lora_weights", "diffusion_pytorch_model",
    "adapter_model", "adapter", "model_fp16", "model_bf16", "model_fp32", "model_fp8", "unet",
    "vae", "pytorch_model", "weights", "lora_weights", "checkpoint", "diffusion_model",
    "transformer", "text_encoder", "controlnet", "embeddings", "embedding", "last", "final",
    "diffusion_pytorch_model_fp16", "diffusion_pytorch_model_bf16", "pytorch_lora_weights_comfy",
    "image_encoder", "upscaler", "ema", "consolidated",
}
_SHARD_RE = re.compile(r"[-_.]\d{1,5}-of-\d{1,5}$")          # model-00001-of-00003
_T5_RE = re.compile(r"(?<![a-z0-9])(u?mt5|t5)")              # t5xxl, umt5_xxl, flan-t5, not "ft5"


def guess_folder(path: str, size: int | None = None, repo_is_lora: bool = False,
                 pipeline_tag: str | None = None) -> str:
    """Best guess of the ComfyUI models/ sub-folder for a model file.

    Order: what the name says, then the extension, then what the repo says, then the size.
    """
    low = (path or "").lower().replace("\\", "/")
    base = low.rsplit("/", 1)[-1]
    stem, ext = os.path.splitext(base)
    known = size is not None and size > 0

    # 1) The name says what it is.
    if "lora" in low:
        return "loras"
    # "vae" only as a whole word of the name (or the repo sub-folder), never inside other words;
    # VAE files are small, so a huge file is not one whatever its name.
    vae_word = (stem.startswith("vae") or stem.endswith("vae") or "vae" in re.split(r"[-_.\s]+", stem)
                or "vae" in low.split("/")[:-1])
    if (vae_word and not (known and size > 2 * _GB)) or re.match(r"^ae\.", base):
        return "vae"
    if "controlnet" in low or "control_" in low:
        return "controlnet"
    if "upscale" in low or "esrgan" in low or re.match(r"^\d+x[-_]", base):
        return "upscale_models"
    if "clip_vision" in low:
        return "clip_vision"
    if _T5_RE.search(low) or "clip_l" in low or "clip_g" in low or "text_encoder" in low:
        return "text_encoders"
    if "embedding" in low:
        return "embeddings"

    # 2) The extension says it.
    if ext in (".pth", ".pt") and not repo_is_lora and (not known or size < 200 * _MB):
        return "upscale_models"         # small .pth/.pt files are almost always upscalers
    if ext == ".gguf":
        return "diffusion_models"

    # 3) The repo says it is a LoRA.
    if repo_is_lora or (pipeline_tag or "").lower() == "lora":
        return "loras"

    # 4) The size.
    if known and size < 1 * _GB:
        return "loras"                  # a small unknown add-on file
    if any(k in low for k in ("unet", "transformer", "diffusion")):
        return "diffusion_models"
    if known and 1.5 * _GB <= size <= 8 * _GB and "/" not in low and ext in (".safetensors", ".ckpt"):
        return "checkpoints"            # a single top-level file this size is usually a full checkpoint
    return "diffusion_models"


def _clean(name: str) -> str:
    """Only A-Z a-z 0-9 . _ - survive; anything else becomes '_'. Never starts with a dot."""
    name = re.sub(r"[^A-Za-z0-9._-]", "_", name)
    return "_" + name if name.startswith(".") else name


def target_name(repo: str, path: str) -> str:
    """File name to save a Hugging Face file under.

    The basename normally; "<repo-name>__<basename>" when the basename is generic (lora,
    model, diffusion_pytorch_model, ...) or the file sits in a sub-folder of the repo, so two
    repos' "pytorch_lora_weights.safetensors" never land on the same name. A generic name
    inside a sub-folder also keeps that sub-folder ("<repo>__unet__diffusion_pytorch_model…")
    because one repo often has several of them.
    """
    path = urllib.parse.unquote(path or "").replace("\\", "/").strip("/")
    parts = [p for p in path.split("/") if p]
    base = parts[-1] if parts else "model.safetensors"
    stem = os.path.splitext(base)[0].lower()
    generic = _SHARD_RE.sub("", stem) in _GENERIC_STEMS
    if not generic and len(parts) <= 1:
        return _clean(base)
    repo_name = (repo or "").strip("/").split("/")[-1] or "model"
    if generic and len(parts) > 1:
        return _clean(f"{repo_name}__{parts[-2]}__{base}")
    return _clean(f"{repo_name}__{base}")


def is_model_url(url: str) -> bool:
    """True for links that download a model file: Hugging Face /resolve/ links, Civitai
    /api/download/ links, and any link whose path ends in a model-file extension."""
    try:
        u = urllib.parse.urlsplit((url or "").strip())
    except ValueError:
        return False
    if u.scheme not in ("http", "https"):
        return False
    host = (u.hostname or "").lower()
    path = urllib.parse.unquote(u.path or "").lower()
    if host in ("huggingface.co", "www.huggingface.co", "hf.co") and "/resolve/" in path:
        return True
    if (host == "civitai.com" or host.endswith(".civitai.com")) and "/api/download/" in path:
        return True
    return path.endswith(MODEL_EXTS)
