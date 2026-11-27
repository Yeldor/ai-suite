"""A stdlib stand-in for an Ollama server, for host.py tests (docs/gpu-sharing.md 9).

  python fake_ollama.py --port N            (or FakeOllama(port=0) in-process)

  GET  /api/tags, /api/ps, /api/version       models (MODELS), loaded ones with size_vram / expires_at
  POST /api/show                              {"modelfile": ...}
  POST /api/chat, /api/generate               NDJSON (stream, the default) or one JSON object. A model
                                              that isn't loaded loads first (load_seconds); at most
                                              max_loaded stay loaded (the oldest goes). No messages /
                                              no prompt = a load ("done_reason": "load"), and with
                                              keep_alive 0 an unload ("done_reason": "unload").
                                              Answers take answer_seconds (token_count lines).
  POST /api/embed, /api/embeddings            {"embeddings": [[...]]} / {"embedding": [...]}
Every request is recorded in .requests as (method, path, parsed body or None); loads and unloads in
.events as ("load" | "unload" | "evict", model)."""
from __future__ import annotations

import argparse
import http.server
import json
import re
import sys
import threading
import time

MODELS = {"qwen3:8b": 5_200_000_000, "gemma3:12b": 8_100_000_000, "tiny:1b": 800_000_000}


class _Server(http.server.ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = False      # (Windows: never share a port another program listens on)

    def handle_error(self, request, client_address):
        if not isinstance(sys.exc_info()[1], OSError):     # (callers going away is normal here)
            super().handle_error(request, client_address)


def _key(m) -> str:
    m = str(m or "").strip().lower()
    return m if not m or ":" in m.rsplit("/", 1)[-1] else m + ":latest"


def _ka(v):
    if v is None:
        return 300.0
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return float(v)
    s = str(v).strip().lower()
    if re.fullmatch(r"-?[0-9]+(\.[0-9]+)?", s):
        return float(s)
    total, sign = 0.0, -1 if s.startswith("-") else 1
    for n, u in re.findall(r"([0-9]+(?:\.[0-9]+)?)(ms|s|m|h)", s):
        total += float(n) * {"ms": 0.001, "s": 1, "m": 60, "h": 3600}[u]
    return sign * total


class FakeOllama:
    def __init__(self, port: int = 0, host: str = "127.0.0.1", load_seconds: float = 0.2,
                 answer_seconds: float = 0.2, max_loaded: int = 1, token_count: int = 3):
        self.lock = threading.Lock()
        self.loaded: dict = {}             # model -> expires (time.time(); inf = never)
        self.requests: list = []
        self.events: list = []
        self.load_seconds, self.answer_seconds = load_seconds, answer_seconds
        self.max_loaded, self.token_count = max_loaded, token_count
        fake = self

        class H(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def _json(self, obj, code=200):
                d = json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(d)))
                self.end_headers()
                self.wfile.write(d)

            def do_GET(self):
                with fake.lock:
                    fake.requests.append(("GET", self.path, None))
                if self.path == "/api/tags":
                    return self._json({"models": [{"name": m, "model": m, "size": s} for m, s in MODELS.items()]})
                if self.path == "/api/ps":
                    fake._expire()
                    with fake.lock:
                        rows = [{"name": m, "model": m, "size": MODELS.get(m, 1), "size_vram": MODELS.get(m, 1),
                                 "expires_at": "2099-01-01T00:00:00Z" if e == float("inf") else
                                 time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(e))} for m, e in fake.loaded.items()]
                    return self._json({"models": rows})
                if self.path == "/api/version":
                    return self._json({"version": "0.0-fake"})
                return self._json({"error": "not found"}, 404)

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(n) if n else b""
                try:
                    obj = json.loads(raw.decode("utf-8")) if raw else {}
                except ValueError:
                    obj = None
                with fake.lock:
                    fake.requests.append(("POST", self.path, obj))
                if not isinstance(obj, dict):
                    return self._json({"error": "invalid JSON"}, 400)
                model = _key(obj.get("model"))
                if self.path in ("/api/show",):
                    return self._json({"modelfile": "FROM fake", "details": {}})
                if model not in MODELS:
                    return self._json({"error": f"model '{obj.get('model')}' not found"}, 404)
                if self.path in ("/api/embed", "/api/embeddings"):
                    fake._ensure(model, obj.get("keep_alive"))
                    if self.path == "/api/embed":
                        return self._json({"model": obj.get("model"), "embeddings": [[0.1, 0.2]]})
                    return self._json({"embedding": [0.1, 0.2]})
                if self.path not in ("/api/chat", "/api/generate"):
                    return self._json({"error": "not found"}, 404)
                chat = self.path == "/api/chat"
                empty = not obj.get("messages") if chat else not obj.get("prompt")
                ka = _ka(obj.get("keep_alive"))
                if empty and "keep_alive" in obj and ka == 0:
                    with fake.lock:
                        if model in fake.loaded:
                            del fake.loaded[model]
                            fake.events.append(("unload", model))
                    out = {"model": obj.get("model"), "created_at": "now", "done": True, "done_reason": "unload"}
                    out.update({"message": {"role": "assistant", "content": ""}} if chat else {"response": ""})
                    return self._json(out)
                t0 = time.time()
                loaded_now = fake._ensure(model, obj.get("keep_alive"))
                load_d = time.time() - t0
                if empty:
                    out = {"model": obj.get("model"), "created_at": "now", "done": True, "done_reason": "load"}
                    out.update({"message": {"role": "assistant", "content": ""}} if chat else {"response": ""})
                    return self._json(out)
                stream = obj.get("stream", True) is not False
                lines = []
                for i in range(fake.token_count):
                    tok = f"t{i} "
                    lines.append({"model": obj.get("model"), "created_at": "now",
                                  **({"message": {"role": "assistant", "content": tok}} if chat else {"response": tok}),
                                  "done": False})
                final = {"model": obj.get("model"), "created_at": "now", "done": True, "done_reason": "stop",
                         "total_duration": int((time.time() - t0) * 1e9),
                         "load_duration": int(load_d * 1e9) if loaded_now else 0,
                         **({"message": {"role": "assistant", "content": ""}} if chat else {"response": ""})}
                if not stream:
                    time.sleep(fake.answer_seconds)
                    return self._json(dict(final, **({"message": {"role": "assistant", "content": "t0 t1 t2"}}
                                                     if chat else {"response": "t0 t1 t2"})))
                self.send_response(200)
                self.send_header("Content-Type", "application/x-ndjson")
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                try:
                    for ln in lines + [final]:
                        time.sleep(fake.answer_seconds / max(1, len(lines) + 1))
                        d = (json.dumps(ln) + "\n").encode()
                        self.wfile.write(b"%x\r\n" % len(d) + d + b"\r\n")
                        self.wfile.flush()
                    self.wfile.write(b"0\r\n\r\n")
                except OSError:
                    pass

            do_DELETE = do_POST

        self.httpd = _Server((host, port), H)
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True, name=f"fake-ollama-{self.port}").start()

    def _expire(self) -> None:
        now = time.time()
        with self.lock:
            for m in [m for m, e in self.loaded.items() if e <= now]:
                del self.loaded[m]
                self.events.append(("expire", m))

    def _ensure(self, model: str, keep_alive) -> bool:
        """Load the model if needed (evicting the oldest past max_loaded). True when it loaded now."""
        self._expire()
        ka = _ka(keep_alive)
        exp = float("inf") if ka < 0 else time.time() + max(ka, 0.001)
        with self.lock:
            if model in self.loaded:
                self.loaded[model] = exp
                return False
        time.sleep(self.load_seconds)
        with self.lock:
            while len(self.loaded) >= self.max_loaded:
                old = next(iter(self.loaded))
                del self.loaded[old]
                self.events.append(("evict", old))
            self.loaded[model] = exp
            self.events.append(("load", model))
        return True

    def posts(self, path: str) -> list:
        with self.lock:
            return [o for m, p, o in self.requests if m == "POST" and p == path]

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=0)
    a = ap.parse_args()
    f = FakeOllama(a.port)
    sys.stdout.write(json.dumps({"port": f.port}) + "\n")
    sys.stdout.flush()
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        f.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
