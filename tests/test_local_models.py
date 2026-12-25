"""host_link.local_models(): what a model can do, read from a made-up models folder without Ollama.
    .venv/Scripts/python.exe tests/test_local_models.py"""
import json, os, struct, sys, tempfile
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import host_link as h
ROOT = tempfile.mkdtemp(); os.makedirs(os.path.join(ROOT, "blobs"))
h.ollama_models_dir, h.ollama_installed = (lambda: ROOT), (lambda: True)
count = 0


def blob(data: bytes) -> str:
    global count
    count += 1
    d = f"sha256:{count:064x}"
    with open(os.path.join(ROOT, "blobs", d.replace(":", "-")), "wb") as f:
        f.write(data)
    return d


def gguf(**kv) -> bytes:
    s = lambda t: struct.pack("<Q", len(t.encode())) + t.encode()
    out = b"GGUF" + struct.pack("<IQQ", 3, 0, len(kv) + 2)
    out += s("tokenizer.ggml.tokens") + struct.pack("<IIQ", 9, 8, 3) + s("a") + s("bb") + s("é")      # lists are skipped
    out += s("tokenizer.ggml.scores") + struct.pack("<IIQ", 9, 6, 3) + struct.pack("<3f", 0, 1, 2)
    for k, v in kv.items():
        out += s(k.replace("__", ".")) + (struct.pack("<I", 8) + s(v) if isinstance(v, str) else struct.pack("<II", 4, v))
    return out


def model(name: str, weights: bytes, template=None, projector=False, **cfg) -> None:
    layers = [{"mediaType": "application/vnd.ollama.image.model", "digest": blob(weights), "size": len(weights)}]
    if projector:
        layers.append({"mediaType": "application/vnd.ollama.image.projector", "digest": blob(b"x"), "size": 1})
    if template is not None:
        layers.append({"mediaType": "application/vnd.ollama.image.template", "digest": blob(template.encode()), "size": len(template)})
    d = os.path.join(ROOT, "manifests", "registry.ollama.ai", "someone", name); os.makedirs(d)
    with open(os.path.join(d, "x"), "w") as f:
        json.dump({"config": {"digest": blob(json.dumps(cfg).encode())}, "layers": layers}, f)


model("old", gguf(), "{{ if .Tools }}{{ .Think }}{{ end }}")
model("plain", gguf(), "{{ .Prompt }}")
model("parser", gguf(q__vision__block_count=27), "{{ .Prompt }}", parser="qwen3.5", renderer="qwen3.5")
model("coder", gguf(), "{{ .Prompt }}", parser="qwen3-coder")
model("passes", gguf(), "{{ .Prompt }}", parser="passthrough")
model("own", gguf(tokenizer__chat_template="{% if tools %}<think>{% endif %}"), None, projector=True)
model("broken", b"not a model", None)
model("cut", gguf(q__vision__block_count=27)[:60], "{{ .Prompt }}")
got = {k.split("/")[1].split(":")[0]: set(v["capabilities"]) - {"completion"} for k, v in h.local_models().items()}
want = {"old": {"tools", "thinking"}, "plain": set(), "parser": {"tools", "thinking", "vision"}, "coder": {"tools"},
        "passes": set(), "own": {"tools", "thinking", "vision"}, "broken": set(), "cut": set()}
bad = [f"{k}: {sorted(got.get(k, {'missing'}))}, not {sorted(want[k])}" for k in want if got.get(k) != want[k]]
print("\n".join("FAILED " + b for b in bad) or f"ok: {len(want)} kinds of model")
sys.exit(bool(bad))
