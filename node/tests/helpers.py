"""Shared helpers for the host.py phase-1 tests: an in-process HostServer on a throwaway home with
a FAKE agent (fake_agent.FakeAgent), plain HTTP calls, and a tiny WebSocket client. Loopback only;
nothing real is started, stopped or downloaded, and the user's ~/ai-host is never touched."""
from __future__ import annotations

import base64
import http.client
import json
import os
import shutil
import socket
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
NODE = os.path.dirname(HERE)
for p in (HERE, NODE):
    if p not in sys.path:
        sys.path.insert(0, p)

import agent  # noqa: E402
import host  # noqa: E402
import share  # noqa: E402
from fake_agent import FakeAgent  # noqa: E402

REAL_HOME = os.path.abspath(os.path.join(os.path.expanduser("~"), "ai-host"))
TUNABLES = ("KEEP_WARM_S", "REF_TTL", "START_WAIT", "CHAT_KEEP_S", "CHAT_RECENT", "RELEASE_RETRY",
            "RELEASE_RETRY_MAX", "ENGINE_READ_MAX")
SHARE_TUNABLES = ("MINUTE", "PRESENCE_S", "AWAY_S", "DROP_AWAY_S", "RESTORE_CHECKIN_S", "HOLDER_ABSENT_S",
                  "INFLIGHT_WAIT_S", "DRAIN_RECHECK_S", "SAVED_WS_WAIT_S", "USE_NOW_IDLE_S", "HOLD_NOTICE_S",
                  "LINE_MAX_AGE_S", "PERSIST_DEBOUNCE_S", "CARDS_TTL", "JOINS_PER_MIN", "CHECK_AGAIN_S")


class Env:
    """One in-process host server with a fake agent. close() undoes everything.

    turns=False (the phase-1 tests): every computer is let in at once, as before sharing; turns=True:
    the line and turns of share.py. `share_tun` sets share.py's module tunables (MINUTE, ...) for the
    test and puts them back on close()."""

    def __init__(self, job_seconds: float = 0.3, turns: bool = False, share_tun: dict | None = None, **tun):
        self.saved = {k: getattr(host, k) for k in TUNABLES}
        self.saved_share = {k: getattr(share, k) for k in SHARE_TUNABLES}
        for k, v in tun.items():
            setattr(host, k, v)
        for k, v in (share_tun or {}).items():
            setattr(share, k, v)
        self.real_run = agent.run
        self.fake = FakeAgent(job_seconds=job_seconds)
        agent.run = self.fake
        self.home = tempfile.mkdtemp(prefix="aihost_p1_")
        assert os.path.abspath(self.home) != REAL_HOME
        self.st = host.State(self.home)
        self.app = host.HostServer(self.st, "127.0.0.1", 0, discovery_port=None, turns=turns)
        self.app._mac = False
        self.app.holds.fullscreen = lambda: False
        self.app.start()
        self.port = self.app.port
        self.own = self.st.admin_token
        self.ids = {}

    def pair(self, name: str, ip: str = "10.0.0.9") -> str:
        code = self.st.new_code()["code"]
        status, ans = self.st.pair(code, name, ip)
        assert status == 200, ans
        self.ids[ans["token"]] = ans["client_id"]
        return ans["token"]

    def cid(self, token: str) -> str:
        return self.ids[token]

    def agent(self, token: str, *args, timeout: float = 30):
        s, j, _, _ = req(self.port, "POST", "/v1/agent", token=token, body={"args": [str(a) for a in args]},
                         timeout=timeout)
        return s, j

    def log(self) -> str:
        try:
            return open(self.st.log.path, encoding="utf-8").read()
        except OSError:
            return ""

    def close(self) -> None:
        try:
            self.app.stop("test over")
        finally:
            self.fake.close_all()
            agent.run = self.real_run
            for k, v in self.saved.items():
                setattr(host, k, v)
            for k, v in self.saved_share.items():
                setattr(share, k, v)
            shutil.rmtree(self.home, ignore_errors=True)


def req(port, method, path, body=None, token=None, headers=None, timeout=15, raw_body=None):
    h = dict(headers or {})
    if token:
        h["Authorization"] = "Bearer " + token
    data = raw_body
    if body is not None:
        data = json.dumps(body).encode()
        h.setdefault("Content-Type", "application/json")
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        c.request(method, path, body=data, headers=h)
        r = c.getresponse()
        raw = r.read()
        try:
            j = json.loads(raw) if raw else None
        except ValueError:
            j = None
        return r.status, j, raw, {k.lower(): v for k, v in r.getheaders()}
    finally:
        c.close()


def req_tls(port, method, path, body=None, token=None, headers=None, timeout=15):
    """req() over TLS - how another computer reaches the host (the host's own certificate isn't
    checked here; tlsconn's pinning has its own tests)."""
    import ssl
    h = dict(headers or {})
    if token:
        h["Authorization"] = "Bearer " + token
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        h.setdefault("Content-Type", "application/json")
    c = http.client.HTTPSConnection("127.0.0.1", port, timeout=timeout, context=ssl._create_unverified_context())
    try:
        c.request(method, path, body=data, headers=h)
        r = c.getresponse()
        raw = r.read()
        try:
            j = json.loads(raw) if raw else None
        except ValueError:
            j = None
        return r.status, j, raw, {k.lower(): v for k, v in r.getheaders()}
    finally:
        c.close()


def raw_exchange(port, data: bytes, timeout: float = 10) -> bytes:
    """Send bytes, read until the other side closes."""
    s = socket.create_connection(("127.0.0.1", port), timeout)
    try:
        s.sendall(data)
        out = b""
        while True:
            try:
                d = s.recv(65536)
            except socket.timeout:
                break
            if not d:
                break
            out += d
        return out
    finally:
        s.close()


def wait_for(fn, timeout: float = 10, step: float = 0.05):
    end = time.time() + timeout
    while time.time() < end:
        v = fn()
        if v:
            return v
        time.sleep(step)
    return fn()


class WSClient:
    """A minimal WebSocket client (masked frames out)."""

    def __init__(self, port: int, path: str, token: str | None = None, timeout: float = 5):
        self.s = socket.create_connection(("127.0.0.1", port), timeout)
        key = base64.b64encode(os.urandom(16)).decode()
        auth = f"Authorization: Bearer {token}\r\n" if token else ""
        self.s.sendall((f"GET {path} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nUpgrade: websocket\r\n"
                        f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n"
                        f"{auth}\r\n").encode())
        buf = b""
        while b"\r\n\r\n" not in buf:
            d = self.s.recv(4096)
            if not d:
                break
            buf += d
        head, _, self.buf = buf.partition(b"\r\n\r\n")
        self.status = int(head.split(b" ")[1]) if head.startswith(b"HTTP/") else 0

    def _need(self, n: int) -> bytes:
        while len(self.buf) < n:
            d = self.s.recv(65536)
            if not d:
                raise ConnectionError("closed")
            self.buf += d
        out, self.buf = self.buf[:n], self.buf[n:]
        return out

    def recv(self, timeout: float = 5):
        """The next text frame as JSON (None on time-out / close)."""
        self.s.settimeout(timeout)
        try:
            while True:
                b0, b1 = self._need(2)
                n = b1 & 0x7F
                if n == 126:
                    n = int.from_bytes(self._need(2), "big")
                elif n == 127:
                    n = int.from_bytes(self._need(8), "big")
                payload = self._need(n)
                if b0 & 0x0F == 0x1:
                    return json.loads(payload.decode())
                if b0 & 0x0F == 0x8:
                    return None
        except (socket.timeout, ConnectionError, OSError):
            return None

    def recv_until(self, pred, timeout: float = 5):
        end = time.time() + timeout
        while time.time() < end:
            m = self.recv(max(0.05, end - time.time()))
            if m is None:
                return None
            if pred(m):
                return m
        return None

    def close(self) -> None:
        try:
            self.s.sendall(bytes([0x88, 0x80]) + b"\0\0\0\0")
        except OSError:
            pass
        try:
            self.s.close()
        except OSError:
            pass


def prompt(seconds: float = 0.2, bad: bool = False) -> dict:
    """A tiny workflow for the fake ComfyUI (FakeWait sets how long it runs)."""
    return {"1": {"class_type": "FakeInvalid" if bad else "FakeWait", "inputs": {"seconds": seconds}},
            "9": {"class_type": "SaveImage", "inputs": {"filename_prefix": "ComfyUI", "images": ["1", 0]}}}
