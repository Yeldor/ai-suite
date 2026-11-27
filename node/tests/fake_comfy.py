"""A stdlib stand-in for ComfyUI 0.45's HTTP + WebSocket API, for host.py tests (docs/gpu-sharing.md 9).

  python fake_comfy.py --port N [--job-seconds S]      (or FakeComfy(port=0) in-process)

What it does, the way ComfyUI does it (server.py 0.45):
  POST /prompt      number (float; else its own counter from 0, "front" negates it), prompt_id (a
                    canonical UUID or minted), client_id (copied into extra_data), extra_data kept;
                    a node with class_type "FakeInvalid" fails validation (400, ComfyUI's error shape)
  GET  /queue       {"queue_running": [[number, id, prompt, extra_data, outputs]], "queue_pending": [...]}
                    (pending in the order they will run: lowest number first)
  POST /queue       {"clear": true} / {"delete": [ids]}
  POST /interrupt   {"prompt_id"}: only if that one is running; {} : whatever runs
  POST /free        {"unload_models", "free_memory"} (recorded in .flags)
  GET  /history[?max_items=N[&offset=I]], /history/<id>; POST /history {"clear"} / {"delete": [ids]}
  GET  /api/jobs, /api/jobs/<id>; POST /api/jobs/<id>/cancel, /api/jobs/cancel {"job_ids"}
  GET  /system_stats, /object_info, /, /view, /settings, /userdata; POST /settings*, /userdata/*,
       /upload/image (writes are only recorded)
  GET  /ws?clientId=  a WebSocket: "status" to every socket on each queue change, "execution_start",
                    "executing", "progress", "execution_success" / "execution_interrupted" to the
                    submitting client_id only; a new socket with a clientId in use replaces the old;
                    a handshake without Sec-WebSocket-Key gets 400 (as aiohttp's)
Every route is also served under /api (as ComfyUI does). Jobs run one at a time on a worker thread,
lowest number first; a job lasts job_seconds, or the "seconds" input of a "FakeWait" node in its
prompt. A job with a "FakeError" node fails at its end with that node's "message" input (a RuntimeError):
its history entry has status_str "error" and an execution_error message, and execution_error goes to
the submitting client_id only - none when it had none (as ComfyUI 0.45's execution.py: broadcast=False).
Every request is recorded in .requests as (method, path, headers, body bytes)."""
from __future__ import annotations

import argparse
import base64
import hashlib
import http.server
import json
import socket
import sys
import threading
import time
import urllib.parse
import uuid

WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


class _Server(http.server.ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = False      # (Windows: never share a port another program listens on)

    def handle_error(self, request, client_address):
        if not isinstance(sys.exc_info()[1], OSError):     # (callers going away is normal here)
            super().handle_error(request, client_address)


def _canonical(v) -> bool:
    try:
        return isinstance(v, str) and str(uuid.UUID(v)) == v
    except (ValueError, AttributeError, TypeError):
        return False


class _WS:
    """One server-side WebSocket (unmasked frames out, masked frames in)."""

    def __init__(self, sock: socket.socket, sid: str):
        self.sock, self.sid, self.lock, self.open = sock, sid, threading.Lock(), True

    def send(self, obj) -> None:
        data = json.dumps(obj).encode("utf-8")
        n = len(data)
        head = bytes([0x81]) + (bytes([n]) if n < 126 else bytes([126]) + n.to_bytes(2, "big") if n < 65536
                                else bytes([127]) + n.to_bytes(8, "big"))
        with self.lock:
            if not self.open:
                return
            try:
                self.sock.sendall(head + data)
            except OSError:
                self.open = False

    def _recv(self, n: int) -> bytes:
        out = b""
        while len(out) < n:
            d = self.sock.recv(n - len(out))
            if not d:
                raise ConnectionError("closed")
            out += d
        return out

    def serve(self) -> None:
        """Read frames until the client closes (pings answered)."""
        try:
            while self.open:
                b0, b1 = self._recv(2)
                op, n = b0 & 0x0F, b1 & 0x7F
                if n == 126:
                    n = int.from_bytes(self._recv(2), "big")
                elif n == 127:
                    n = int.from_bytes(self._recv(8), "big")
                mask = self._recv(4) if b1 & 0x80 else b"\0\0\0\0"
                payload = bytes(c ^ mask[i % 4] for i, c in enumerate(self._recv(n)))
                if op == 0x8:
                    with self.lock:
                        try:
                            self.sock.sendall(b"\x88\x00")
                        except OSError:
                            pass
                    break
                if op == 0x9:
                    with self.lock:
                        try:
                            self.sock.sendall(bytes([0x8A, len(payload)]) + payload)
                        except OSError:
                            pass
        except (OSError, ConnectionError, ValueError):
            pass
        finally:
            self.open = False


class FakeComfy:
    def __init__(self, port: int = 0, host: str = "127.0.0.1", job_seconds: float = 0.3):
        self.cond = threading.Condition()
        self.number = 0                    # ComfyUI's own counter (the owner's direct prompts)
        self.pending: list = []            # [number, id, prompt, extra_data, outputs]
        self.running = None
        self.history: dict = {}
        self.sockets: dict = {}            # sid -> _WS
        self.requests: list = []           # (method, path, headers, body)
        self.flags: dict = {}
        self.started: list = []            # prompt ids in the order they started running
        self.job_seconds = job_seconds
        self._interrupt = threading.Event()
        self.closed = False
        fake = self

        class H(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def _body(self) -> bytes:
                te = (self.headers.get("Transfer-Encoding") or "").lower()
                if "chunked" in te:
                    out = b""
                    while True:
                        size = int(self.rfile.readline().split(b";")[0].strip() or b"0", 16)
                        if size == 0:
                            while self.rfile.readline() not in (b"\r\n", b"\n", b""):
                                pass
                            return out
                        out += self.rfile.read(size)
                        self.rfile.readline()
                n = int(self.headers.get("Content-Length") or 0)
                return self.rfile.read(n) if n else b""

            def _send(self, code: int, obj=None, raw: bytes | None = None, ctype="application/json"):
                data = raw if raw is not None else (b"" if obj is None else json.dumps(obj).encode("utf-8"))
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(data)

            def _route(self):
                u = urllib.parse.urlsplit(self.path)
                path = u.path
                if path.startswith("/api/"):
                    path = path[4:]
                body = self._body() if self.command in ("POST", "PUT", "PATCH", "DELETE") else b""
                with fake.cond:
                    fake.requests.append((self.command, self.path, dict(self.headers), body))
                if path == "/ws" and "websocket" in (self.headers.get("Upgrade") or "").lower():
                    return fake._ws(self, dict(urllib.parse.parse_qsl(u.query)).get("clientId") or "")
                try:
                    obj = json.loads(body.decode("utf-8")) if body else {}
                except ValueError:
                    obj = None
                return fake._handle(self, self.command, path, u, obj, body)

            do_GET = do_POST = do_PUT = do_DELETE = do_PATCH = do_HEAD = _route

        self.httpd = _Server((host, port), H)
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True, name=f"fake-comfy-{self.port}").start()
        threading.Thread(target=self._worker, daemon=True, name=f"fake-comfy-run-{self.port}").start()

    # ------------------------------------------------------------------ helpers
    def queue_view(self) -> dict:
        with self.cond:
            return {"queue_running": [list(self.running)] if self.running else [],
                    "queue_pending": [list(i) for i in sorted(self.pending, key=lambda i: i[0])]}

    def submits(self) -> list:
        """The POST /prompt bodies the engine received (parsed)."""
        out = []
        for m, p, _h, b in list(self.requests):
            if m == "POST" and urllib.parse.urlsplit(p).path in ("/prompt", "/api/prompt"):
                try:
                    out.append(json.loads(b.decode("utf-8")))
                except ValueError:
                    out.append(None)
        return out

    def seen(self, method: str, path: str) -> list:
        """Requests the engine received for that route (with or without /api)."""
        return [r for r in list(self.requests) if r[0] == method and
                urllib.parse.urlsplit(r[1]).path in (path, "/api" + path)]

    def wait_idle(self, timeout: float = 20) -> bool:
        end = time.time() + timeout
        with self.cond:
            while self.running or self.pending:
                left = end - time.time()
                if left <= 0:
                    return False
                self.cond.wait(left)
        return True

    def wait_running(self, pid: str, timeout: float = 10) -> bool:
        end = time.time() + timeout
        with self.cond:
            while not (self.running and self.running[1] == pid):
                left = end - time.time()
                if left <= 0:
                    return False
                self.cond.wait(left)
        return True

    def broadcast(self, typ: str, data: dict, sid: str | None = None) -> None:
        with self.cond:
            socks = [self.sockets.get(sid)] if sid else list(self.sockets.values())
        for s in socks:
            if s is not None:
                s.send({"type": typ, "data": data})

    def _status(self) -> None:
        with self.cond:
            n = len(self.pending) + (1 if self.running else 0)
        self.broadcast("status", {"status": {"exec_info": {"queue_remaining": n}}})

    def close(self) -> None:
        self.closed = True
        with self.cond:
            self.cond.notify_all()
            socks = list(self.sockets.values())
        for s in socks:
            s.open = False
            try:
                s.sock.close()
            except OSError:
                pass
        self.httpd.shutdown()
        self.httpd.server_close()

    # ------------------------------------------------------------------ worker
    def _job_len(self, prompt) -> float:
        if isinstance(prompt, dict):
            for node in prompt.values():
                if isinstance(node, dict) and node.get("class_type") == "FakeWait":
                    try:
                        return float((node.get("inputs") or {}).get("seconds"))
                    except (TypeError, ValueError):
                        pass
        return self.job_seconds

    @staticmethod
    def _job_error(prompt):
        """The "message" input of a FakeError node in the prompt (the job fails with it), or None."""
        if isinstance(prompt, dict):
            for node in prompt.values():
                if isinstance(node, dict) and node.get("class_type") == "FakeError":
                    return str((node.get("inputs") or {}).get("message") or "FakeError")
        return None

    def _worker(self) -> None:
        while not self.closed:
            with self.cond:
                while not self.pending and not self.closed:
                    self.cond.wait(0.5)
                if self.closed:
                    return
                self.pending.sort(key=lambda i: i[0])
                item = self.pending.pop(0)
                self.running = item
                self.started.append(item[1])
                self._interrupt.clear()
                self.cond.notify_all()
            sid = (item[3] or {}).get("client_id")
            self._status()
            self.broadcast("execution_start", {"prompt_id": item[1]}, sid)
            self.broadcast("executing", {"node": "1", "prompt_id": item[1]}, sid)
            end = time.time() + self._job_len(item[2])
            stopped = False
            while time.time() < end:
                if self._interrupt.wait(min(0.05, max(0.0, end - time.time()))):
                    stopped = True
                    break
            self.broadcast("progress", {"value": 1, "max": 1, "prompt_id": item[1]}, sid)
            err = None if stopped else self._job_error(item[2])
            err_data = {"prompt_id": item[1], "node_id": "1", "node_type": "FakeError", "executed": [],
                        "exception_message": err, "exception_type": "RuntimeError", "traceback": [],
                        "current_inputs": {}, "current_outputs": []}
            with self.cond:
                if err is not None:
                    self.history[item[1]] = {
                        "prompt": list(item), "outputs": {},
                        "status": {"status_str": "error", "completed": False,
                                   "messages": [["execution_start", {"prompt_id": item[1]}],
                                                ["execution_error", err_data]]}}
                else:
                    self.history[item[1]] = {
                        "prompt": list(item),
                        "outputs": {} if stopped else {"9": {"images": [{"filename": f"{item[1][:8]}.png",
                                                                        "subfolder": "", "type": "output"}]}},
                        "status": {"status_str": "error" if stopped else "success", "completed": not stopped,
                                   "messages": [["execution_interrupted" if stopped else "execution_success",
                                                 {"prompt_id": item[1]}]]}}
                self.running = None
                self.cond.notify_all()
            if err is not None:
                if sid:                            # (ComfyUI: to the window that queued it, else to nobody)
                    self.broadcast("execution_error", err_data, sid)
            else:
                self.broadcast("execution_interrupted" if stopped else "execution_success", {"prompt_id": item[1]},
                               sid)
            self.broadcast("executing", {"node": None, "prompt_id": item[1]}, sid)
            self._status()

    # ------------------------------------------------------------------ routes
    def _ws(self, h, sid: str) -> None:
        key = h.headers.get("Sec-WebSocket-Key") or ""
        if not key:
            # (aiohttp's WebSocketResponse.prepare refuses a handshake without a key: 400)
            return h._send(400, {"error": "Handshake error: Sec-WebSocket-Key is missing"})
        acc = base64.b64encode(hashlib.sha1((key + WS_GUID).encode()).digest()).decode()
        h.wfile.write(("HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                       f"Sec-WebSocket-Accept: {acc}\r\n\r\n").encode())
        h.wfile.flush()
        sid = sid or uuid.uuid4().hex
        ws = _WS(h.connection, sid)
        with self.cond:
            old = self.sockets.pop(sid, None)
            self.sockets[sid] = ws
        if old is not None:
            old.open = False
        with self.cond:
            n = len(self.pending) + (1 if self.running else 0)
        ws.send({"type": "status", "data": {"status": {"exec_info": {"queue_remaining": n}}, "sid": sid}})
        ws.serve()
        with self.cond:
            if self.sockets.get(sid) is ws:
                del self.sockets[sid]
        h.close_connection = True

    def _handle(self, h, m: str, path: str, u, obj, body: bytes) -> None:
        if m in ("GET", "HEAD"):
            if path == "/system_stats":
                return h._send(200, {"system": {"comfyui_version": "0.45.0-fake"},
                                     "devices": [{"name": "fake", "type": "cpu", "torch_vram_total": 0}]})
            if path == "/queue":
                return h._send(200, self.queue_view())
            if path == "/prompt":
                with self.cond:
                    n = len(self.pending) + (1 if self.running else 0)
                return h._send(200, {"exec_info": {"queue_remaining": n}})
            if path == "/history":
                # (ComfyUI's paging: ?max_items=N&offset=I, oldest first; no offset = the newest N)
                q = dict(urllib.parse.parse_qsl(u.query))
                with self.cond:
                    keys = list(self.history)
                    if "max_items" in q:
                        n = int(q["max_items"])
                        # (flags["ignore_offset"]: an older ComfyUI that pages by max_items only)
                        off = (int(q["offset"]) if "offset" in q and not self.flags.get("ignore_offset")
                               else max(0, len(keys) - n))
                        keys = keys[off:off + n]
                    return h._send(200, {k: self.history[k] for k in keys})
            if path.startswith("/history/"):
                pid = path[len("/history/"):]
                with self.cond:
                    return h._send(200, {pid: self.history[pid]} if pid in self.history else {})
            if path == "/jobs":
                with self.cond:
                    jobs = ([{"id": self.running[1], "status": "in_progress"}] if self.running else []) + \
                           [{"id": i[1], "status": "pending"} for i in self.pending] + \
                           [{"id": k, "status": "completed"} for k in self.history]
                return h._send(200, {"jobs": jobs, "pagination": {"offset": 0, "limit": None, "total": len(jobs),
                                                                  "has_more": False}})
            if path.startswith("/jobs/"):
                return h._send(200, {"id": path[6:]})
            if path == "/object_info":
                return h._send(200, {"KSampler": {"input": {}}})
            if path == "/":
                return h._send(200, raw=b"<!doctype html><html><head><title>ComfyUI</title></head><body>fake"
                                        b"</body></html>", ctype="text/html")
            if path == "/view":
                return h._send(200, raw=b"\x89PNG fake", ctype="image/png")
            if path in ("/settings", "/userdata", "/users") or path.startswith("/userdata/"):
                return h._send(200, {})
            return h._send(404, {"error": "not found"})
        if path == "/prompt":
            if not isinstance(obj, dict) or "prompt" not in obj:
                return h._send(400, {"error": {"type": "no_prompt", "message": "No prompt provided",
                                               "details": "", "extra_info": {}}, "node_errors": {}})
            with self.cond:
                if "number" in obj:
                    number = float(obj["number"])
                else:
                    number = self.number
                    if obj.get("front"):
                        number = -number
                    self.number += 1
            pid = obj.get("prompt_id")
            if pid is None:
                pid = str(uuid.uuid4())
            elif not _canonical(pid):
                return h._send(400, {"error": {"type": "invalid_prompt_id", "message": "prompt_id must be a valid UUID",
                                               "details": "", "extra_info": {}}, "node_errors": {}})
            prompt = obj["prompt"]
            if isinstance(prompt, dict) and any(isinstance(n, dict) and n.get("class_type") == "FakeInvalid"
                                                for n in prompt.values()):
                return h._send(400, {"error": {"type": "prompt_outputs_failed_validation", "message": "bad",
                                               "details": "", "extra_info": {}}, "node_errors": {"1": {}}})
            extra = dict(obj.get("extra_data") or {})
            if "client_id" in obj:
                extra["client_id"] = obj["client_id"]
            extra["create_time"] = int(time.time() * 1000)
            with self.cond:
                self.pending.append([number, pid, prompt, extra, ["9"]])
                self.cond.notify_all()
            self._status()
            return h._send(200, {"prompt_id": pid, "number": number, "node_errors": {}})
        if path == "/queue":
            obj = obj or {}
            with self.cond:
                if obj.get("clear"):
                    self.pending.clear()
                for d in obj.get("delete") or []:
                    self.pending = [i for i in self.pending if i[1] != d]
            self._status()
            return h._send(200)
        if path == "/interrupt":
            obj = obj if isinstance(obj, dict) else {}
            with self.cond:
                pid = obj.get("prompt_id")
                if self.running and (not pid or self.running[1] == pid):
                    self._interrupt.set()
            return h._send(200)
        if path == "/free":
            self.flags.update(obj or {})
            return h._send(200)
        if path == "/history":
            obj = obj or {}
            with self.cond:
                if obj.get("clear"):
                    self.history.clear()
                for d in obj.get("delete") or []:
                    self.history.pop(d, None)
            return h._send(200)
        if path == "/jobs/cancel" or (path.startswith("/jobs/") and path.endswith("/cancel")):
            ids = (obj or {}).get("job_ids") if path == "/jobs/cancel" else [path.split("/")[2]]
            done = False
            with self.cond:
                for jid in ids or []:
                    if self.running and self.running[1] == jid:
                        self._interrupt.set()
                        done = True
                    elif any(i[1] == jid for i in self.pending):
                        self.pending = [i for i in self.pending if i[1] != jid]
                        done = True
            self._status()
            return h._send(200, {"cancelled": done})
        if path == "/upload/image" or path == "/upload/mask":
            return h._send(200, {"name": "upload.png", "subfolder": "", "type": "input", "bytes": len(body)})
        if path.startswith("/settings") or path.startswith("/userdata") or path.startswith("/users"):
            if m == "DELETE":
                h.send_response(204)
                h.end_headers()
                return None
            return h._send(200, {"saved": path})
        return h._send(404, {"error": "not found"})


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=0)
    ap.add_argument("--job-seconds", type=float, default=0.3)
    a = ap.parse_args()
    f = FakeComfy(a.port, job_seconds=a.job_seconds)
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
