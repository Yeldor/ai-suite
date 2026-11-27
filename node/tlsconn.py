#!/usr/bin/env python3
"""TLS for AI hosts on a local network: standard library only, Python 3.9+, any OS.

Everything that crosses the network between computers is encrypted; only connections that stay on
one computer (127.0.0.1 / ::1: the owner's own windows, and ssh tunnels, which are encrypted by ssh)
may stay plain. Used by node/host.py (the server side) and compute_nodes.py (the AI Suite and
Bootleg Claude, the client side).

  ServerTLS(home)        the host's key and certificate in <home>/tls/ (made on first use: an ECDSA
                         P-256 key, kept for good; a certificate for it naming this computer and its
                         addresses, valid 397 days, kept and made again in its last month), and its
                         TLS context.
  sniff(sock)            "tls" | "plain" | None: what a new connection starts with (peeked, not read).
  TLSConn                a TLS connection over a plain socket that one thread may read while another
                         writes (a ComfyUI window's WebSocket, piped both ways at once). Python's own
                         SSLSocket isn't safe for that, so the TLS state lives in an ssl.SSLObject
                         over memory buffers and every touch of it is under a lock; the socket I/O
                         itself is done outside the lock.
  PinnedRelay            127.0.0.1:<port> on this computer -> TLS to the host, accepted only when the
                         host's public key is the one pinned when it was paired.

The pin is the SHA-256 of the certificate's SubjectPublicKeyInfo (the key, not the certificate), so a
re-signed certificate with the same key keeps working. Browsers can't pin: they warn about the
host's self-made certificate the first time; after the user accepts it the traffic is encrypted too.
"""
from __future__ import annotations

import base64
import datetime
import hashlib
import io
import ipaddress
import json
import os
import secrets
import socket
import ssl
import threading
import time

MIN_TLS = ssl.TLSVersion.TLSv1_2
# TLS 1.2 suites: forward-secret key exchange and authenticated encryption only (TLS 1.3's are all so).
CIPHERS_12 = "ECDHE+AESGCM:ECDHE+CHACHA20"
CERT_DAYS = 397                       # inside every browser's and Apple's limit for a TLS certificate
HANDSHAKE_TIMEOUT = 15

# ================================================================== P-256 (secp256r1) and ECDSA
# Used only to make the key (once) and sign this host's own certificate (once per start). Every TLS
# handshake is done by OpenSSL through the ssl module with that key.
_P = 0xffffffff00000001000000000000000000000000ffffffffffffffffffffffff
_A = _P - 3
_B = 0x5ac635d8aa3a93e7b3ebbd55769886bc651d06b0cc53b0f63bce3c3e27d2604b
_N = 0xffffffff00000000ffffffffffffffffbce6faada7179e84f3b9cac2fc632551
_G = (0x6b17d1f2e12c4247f8bce6e563a440f277037d812deb33a0f4a13945d898c296,
      0x4fe342e2fe1a7f9b8ee7eb4a7c0f9e162bce33576b315ececbb6406837bf51f5)


def _ec_add(p1, p2):
    if p1 is None:
        return p2
    if p2 is None:
        return p1
    (x1, y1), (x2, y2) = p1, p2
    if x1 == x2:
        if (y1 + y2) % _P == 0:
            return None
        lam = (3 * x1 * x1 + _A) * pow(2 * y1, -1, _P) % _P
    else:
        lam = (y2 - y1) * pow(x2 - x1, -1, _P) % _P
    x3 = (lam * lam - x1 - x2) % _P
    return x3, (lam * (x1 - x3) - y1) % _P


def _ec_mul(k: int, pt=_G):
    out = None
    while k:
        if k & 1:
            out = _ec_add(out, pt)
        pt = _ec_add(pt, pt)
        k >>= 1
    return out


def _on_curve(pt) -> bool:
    x, y = pt
    return (y * y - (x * x * x + _A * x + _B)) % _P == 0


def _ecdsa_sign(d: int, msg: bytes) -> bytes:
    z = int.from_bytes(hashlib.sha256(msg).digest(), "big")
    while True:
        k = secrets.randbelow(_N - 1) + 1
        r = _ec_mul(k)[0] % _N
        if not r:
            continue
        s = pow(k, -1, _N) * (z + r * d) % _N
        if s:
            return _seq(_int(r), _int(s))


# ================================================================== DER (just what a certificate needs)
def _len(n: int) -> bytes:
    if n < 0x80:
        return bytes([n])
    b = n.to_bytes((n.bit_length() + 7) // 8, "big")
    return bytes([0x80 | len(b)]) + b


def _tlv(tag: int, body: bytes) -> bytes:
    return bytes([tag]) + _len(len(body)) + body


def _seq(*parts: bytes) -> bytes:
    return _tlv(0x30, b"".join(parts))


def _int(i: int) -> bytes:
    return _tlv(0x02, i.to_bytes(max(1, (i.bit_length() + 8) // 8), "big"))


def _oid(dotted: str) -> bytes:
    nums = [int(x) for x in dotted.split(".")]
    out = bytearray([40 * nums[0] + nums[1]])
    for n in nums[2:]:
        chunk = [n & 0x7F]
        n >>= 7
        while n:
            chunk.append(0x80 | (n & 0x7F))
            n >>= 7
        out += bytes(reversed(chunk))
    return _tlv(0x06, bytes(out))


def _bits(b: bytes) -> bytes:
    return _tlv(0x03, b"\x00" + b)


def _utf8(s: str) -> bytes:
    return _tlv(0x0C, s.encode("utf-8"))


def _time(t: datetime.datetime) -> bytes:
    if t.year < 2050:
        return _tlv(0x17, t.strftime("%y%m%d%H%M%SZ").encode())
    return _tlv(0x18, t.strftime("%Y%m%d%H%M%SZ").encode())


def _name(cn: str) -> bytes:
    return _seq(_tlv(0x31, _seq(_oid("2.5.4.3"), _utf8(cn[:64]))),
                _tlv(0x31, _seq(_oid("2.5.4.10"), _utf8("AI Suite"))))


def _ext(oid: str, critical: bool, value: bytes) -> bytes:
    return _seq(_oid(oid), *([_tlv(0x01, b"\xff")] if critical else []), _tlv(0x04, value))


def _read_tlv(buf: bytes, i: int):
    """(tag, body start, body end) of the DER element at buf[i]."""
    tag, ln = buf[i], buf[i + 1]
    i += 2
    if ln & 0x80:
        k = ln & 0x7F
        ln = int.from_bytes(buf[i:i + k], "big")
        i += k
    return tag, i, i + ln


def spki_of_cert(der: bytes) -> bytes:
    """The SubjectPublicKeyInfo element of a DER certificate."""
    _t, s, _e = _read_tlv(der, 0)                 # Certificate
    _t, s, e = _read_tlv(der, s)                  # tbsCertificate
    i = s
    if der[i] == 0xA0:                            # [0] version
        i = _read_tlv(der, i)[2]
    for _skip in range(5):                        # serial, signature, issuer, validity, subject
        i = _read_tlv(der, i)[2]
    _t, s2, e2 = _read_tlv(der, i)
    return der[i:e2]


def pin_of_cert(der: bytes) -> str:
    """The pin: hex SHA-256 of the certificate's public key (its SubjectPublicKeyInfo)."""
    return hashlib.sha256(spki_of_cert(der)).hexdigest()


def short_code(pin: str) -> str:
    """The pin as a short code to compare by eye: 'A1B2-C3D4-E5F6'."""
    p = (pin or "").upper()
    return "-".join(p[i:i + 4] for i in range(0, 12, 4)) if len(p) >= 12 else p


def _my_names_and_ips():
    names, ips = {"localhost"}, {"127.0.0.1", "::1"}
    host = socket.gethostname()
    if host:
        names.add(host)
        names.add(host.split(".")[0] + ".local")
    try:
        for fam, _t, _p, _c, sa in socket.getaddrinfo(host, None):
            ips.add(sa[0].split("%")[0])
    except OSError:
        pass
    try:                                          # the address this computer uses on its network
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("192.168.255.255", 9))         # (nothing is sent: UDP connect only picks a route)
        ips.add(s.getsockname()[0])
        s.close()
    except OSError:
        pass
    good = []
    for ip in ips:
        try:
            good.append(ipaddress.ip_address(ip))
        except ValueError:
            continue
    return sorted(n for n in names if n and len(n) < 250), sorted(good, key=str)


def make_cert(d: int, cn: str, days: int = CERT_DAYS) -> bytes:
    """A self-signed DER certificate for the P-256 private key d: this computer's names and addresses
    (subjectAltName), server authentication only, valid from yesterday for `days`."""
    qx, qy = _ec_mul(d)
    spki = _seq(_seq(_oid("1.2.840.10045.2.1"), _oid("1.2.840.10045.3.1.7")),
                _bits(b"\x04" + qx.to_bytes(32, "big") + qy.to_bytes(32, "big")))
    names, ips = _my_names_and_ips()
    alt = b"".join([_tlv(0x82, n.encode("idna") if not n.isascii() else n.encode()) for n in names]
                   + [_tlv(0x87, ip.packed) for ip in ips])
    now = datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0)
    sig_alg = _seq(_oid("1.2.840.10045.4.3.2"))   # ecdsa-with-SHA256
    tbs = _seq(
        _tlv(0xA0, _int(2)),                      # v3
        _int(secrets.randbits(120) | (1 << 120)),
        sig_alg,
        _name(cn),
        _seq(_time(now - datetime.timedelta(days=1)), _time(now + datetime.timedelta(days=days))),
        _name(cn),
        spki,
        _tlv(0xA3, _seq(
            _ext("2.5.29.19", True, _seq()),                               # not a CA
            _ext("2.5.29.15", True, _tlv(0x03, b"\x07\x80")),              # digitalSignature
            _ext("2.5.29.37", False, _seq(_oid("1.3.6.1.5.5.7.3.1"))),    # serverAuth
            _ext("2.5.29.17", False, _seq() if not alt else _tlv(0x30, alt)),
        )),
    )
    return _seq(tbs, sig_alg, _bits(_ecdsa_sign(d, tbs)))


def _key_pem(d: int) -> bytes:
    qx, qy = _ec_mul(d)
    der = _seq(_int(1), _tlv(0x04, d.to_bytes(32, "big")),
               _tlv(0xA0, _oid("1.2.840.10045.3.1.7")),
               _tlv(0xA1, _bits(b"\x04" + qx.to_bytes(32, "big") + qy.to_bytes(32, "big"))))
    return _pem("EC PRIVATE KEY", der)


def _pem(label: str, der: bytes) -> bytes:
    b = base64.encodebytes(der).replace(b"\n", b"")
    lines = [b[i:i + 64] for i in range(0, len(b), 64)]
    return (f"-----BEGIN {label}-----\n".encode() + b"\n".join(lines)
            + f"\n-----END {label}-----\n".encode())


def _key_from_pem(data: bytes) -> int:
    body = b"".join(ln for ln in data.splitlines() if ln and not ln.startswith(b"-----"))
    der = base64.b64decode(body)
    _t, s, _e = _read_tlv(der, 0)                 # ECPrivateKey SEQUENCE
    s = _read_tlv(der, s)[2]                      # version
    _t, ks, ke = _read_tlv(der, s)                # privateKey OCTET STRING
    return int.from_bytes(der[ks:ke], "big")


def _write_private(path: str, data: bytes) -> None:
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(data)
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, path)


# ================================================================== the host's side
class ServerTLS:
    """The host's key (kept in <home>/tls/key.pem, owner-only) and a certificate signed for it on
    every start, and the TLS context connections from other computers are wrapped with."""

    def __init__(self, home: str, name: str | None = None):
        self.dir = os.path.join(home, "tls")
        os.makedirs(self.dir, exist_ok=True)
        try:
            os.chmod(self.dir, 0o700)
        except OSError:
            pass
        self.key_path = os.path.join(self.dir, "key.pem")
        self.cert_path = os.path.join(self.dir, "cert.pem")
        self.meta_path = os.path.join(self.dir, "cert.json")
        d = None
        if os.path.isfile(self.key_path):
            try:
                with open(self.key_path, "rb") as f:
                    d = _key_from_pem(f.read())
                if not 0 < d < _N:
                    d = None
            except (OSError, ValueError, IndexError):
                d = None
        if d is None:                             # first start (or a damaged key): a new key
            d = secrets.randbelow(_N - 1) + 1
            _write_private(self.key_path, _key_pem(d))
        assert _on_curve(_ec_mul(d))
        der = self._kept_cert(d)
        if der is None:                           # first start, a new key, or its last month: sign one
            der = make_cert(d, f"AI Suite host {name or socket.gethostname()}")
            with open(self.cert_path + ".tmp", "wb") as f:
                f.write(_pem("CERTIFICATE", der))
            os.replace(self.cert_path + ".tmp", self.cert_path)
            with open(self.meta_path, "w", encoding="utf-8") as f:
                json.dump({"pin": pin_of_cert(der), "until": time.time() + CERT_DAYS * 86400}, f)
        self.cert_der = der
        self.pin = pin_of_cert(der)
        self.cert_sha256 = hashlib.sha256(der).hexdigest()   # what a browser shows as the fingerprint
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.minimum_version = MIN_TLS
        ctx.set_ciphers(CIPHERS_12)
        ctx.options |= getattr(ssl, "OP_NO_RENEGOTIATION", 0) | getattr(ssl, "OP_NO_COMPRESSION", 0)
        ctx.options |= getattr(ssl, "OP_CIPHER_SERVER_PREFERENCE", 0)
        try:
            ctx.set_alpn_protocols(["http/1.1"])
        except (NotImplementedError, AttributeError):
            pass
        ctx.load_cert_chain(self.cert_path, self.key_path)
        self.ctx = ctx

    def _kept_cert(self, d: int):
        """The certificate made earlier, while it is for this key and has more than a month left
        (a browser that accepted it isn't asked again after every restart), else None."""
        try:
            with open(self.meta_path, encoding="utf-8") as f:
                meta = json.load(f)
            with open(self.cert_path, "rb") as f:
                pem = f.read()
            body = b"".join(ln for ln in pem.splitlines() if ln and not ln.startswith(b"-----"))
            der = base64.b64decode(body)
            qx, qy = _ec_mul(d)
            want = _seq(_seq(_oid("1.2.840.10045.2.1"), _oid("1.2.840.10045.3.1.7")),
                        _bits(b"\x04" + qx.to_bytes(32, "big") + qy.to_bytes(32, "big")))
            if spki_of_cert(der) != want or meta.get("pin") != pin_of_cert(der):
                return None
            if float(meta.get("until") or 0) - time.time() < 30 * 86400:
                return None
            return der
        except (OSError, ValueError, IndexError, TypeError, AttributeError):
            return None

    def info(self) -> dict:
        return {"pin": self.pin, "code": short_code(self.pin), "cert_sha256": self.cert_sha256,
                "min": "TLS 1.2"}

    def wrap(self, sock, timeout: float = HANDSHAKE_TIMEOUT) -> "TLSConn":
        t = TLSConn(sock, self.ctx, server_side=True)
        t.handshake(timeout)
        return t


def sniff(sock, timeout: float):
    """What a new connection starts with, without reading it: "tls" (a TLS handshake record),
    "plain", or None (closed, or nothing within `timeout`)."""
    try:
        sock.settimeout(timeout)
        b = sock.recv(1, socket.MSG_PEEK)
    except (OSError, ValueError):
        return None
    if not b:
        return None
    return "tls" if b[0] == 0x16 else "plain"


def client_context() -> ssl.SSLContext:
    """For our own clients: no certificate authority can vouch for a host on a home network, so the
    certificate isn't checked against one; the host's public key is checked against the pin instead
    (PinnedRelay / connect_pinned), right after the handshake and before anything is sent."""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    ctx.minimum_version = MIN_TLS
    ctx.set_ciphers(CIPHERS_12)
    ctx.options |= getattr(ssl, "OP_NO_RENEGOTIATION", 0) | getattr(ssl, "OP_NO_COMPRESSION", 0)
    try:
        ctx.set_alpn_protocols(["http/1.1"])
    except (NotImplementedError, AttributeError):
        pass
    return ctx


# ================================================================== a TLS connection, thread-safe
class _RawIO(io.RawIOBase):
    def __init__(self, conn: "TLSConn", mode: str):
        super().__init__()
        self.conn, self.mode = conn, mode

    def readable(self) -> bool:
        return "r" in self.mode

    def writable(self) -> bool:
        return "w" in self.mode

    def readinto(self, b) -> int:
        return self.conn.recv_into(b)

    def write(self, b) -> int:
        self.conn.sendall(b)
        return len(b)


class TLSConn:
    """A TLS connection with the plain socket's interface (recv, recv_into, sendall, settimeout,
    shutdown, close...). One thread may read while another writes."""

    def __init__(self, sock, ctx: ssl.SSLContext, server_side: bool):
        self.sock = sock
        self._in, self._out = ssl.MemoryBIO(), ssl.MemoryBIO()
        self._obj = ctx.wrap_bio(self._in, self._out, server_side=server_side)
        self._lock = threading.Lock()             # the TLS state (only ever held for in-memory work)
        self._wire = threading.Lock()             # the order of TLS records on the wire
        self._rlock = threading.Lock()            # one reader at a time
        self._wlock = threading.Lock()            # one writer at a time

    # --- plumbing
    def _flush(self) -> None:
        with self._wire:
            with self._lock:
                data = self._out.read()
            if data:
                self.sock.sendall(data)

    def _feed(self) -> None:
        raw = self.sock.recv(65536)
        with self._lock:
            if raw:
                self._in.write(raw)
            else:
                self._in.write_eof()

    def handshake(self, timeout: float = HANDSHAKE_TIMEOUT) -> None:
        old = self.sock.gettimeout()
        end = time.monotonic() + timeout
        try:
            while True:
                err = None
                with self._lock:
                    try:
                        self._obj.do_handshake()
                        done = True
                    except ssl.SSLWantReadError:
                        done = False
                    except ssl.SSLError as e:     # refused (an old protocol, no shared cipher...)
                        done, err = False, e
                try:
                    self._flush()                 # (on a refusal: the TLS alert that says why)
                except OSError:
                    if err is None:
                        raise
                if err is not None:
                    raise err
                if done:
                    return
                left = end - time.monotonic()
                if left <= 0:
                    raise socket.timeout("TLS handshake timed out")
                self.sock.settimeout(left)
                raw = self.sock.recv(65536)
                if not raw:
                    raise ConnectionError("the connection closed during the TLS handshake")
                with self._lock:
                    self._in.write(raw)
        finally:
            self.sock.settimeout(old)

    # --- the socket interface
    def recv(self, n: int = 65536, flags: int = 0) -> bytes:
        if flags:
            raise ValueError("recv flags aren't supported on a TLS connection")
        with self._rlock:
            while True:
                with self._lock:
                    try:
                        data = self._obj.read(max(1, n))
                    except ssl.SSLWantReadError:
                        data = None
                    except (ssl.SSLZeroReturnError, ssl.SSLEOFError):
                        data = b""                # the peer ended the connection
                self._flush()                     # (a post-handshake message may have queued output)
                if data is not None:
                    return data
                self._feed()

    def recv_into(self, buf, nbytes: int = 0) -> int:
        mv = memoryview(buf).cast("B")
        data = self.recv(nbytes or len(mv))
        mv[:len(data)] = data
        return len(data)

    def sendall(self, data, flags: int = 0) -> None:
        if flags:
            raise ValueError("send flags aren't supported on a TLS connection")
        mv = memoryview(data).cast("B")
        with self._wlock:
            while len(mv):
                with self._lock:
                    n = self._obj.write(mv[:16384])
                mv = mv[n:]
                self._flush()

    def send(self, data, flags: int = 0) -> int:
        self.sendall(data, flags)
        return len(data)

    def makefile(self, mode: str = "r", buffering=None, **_kw):
        raw = _RawIO(self, "w" if "w" in mode else "r")
        if buffering == 0:
            return raw
        size = buffering if isinstance(buffering, int) and buffering > 0 else io.DEFAULT_BUFFER_SIZE
        return io.BufferedWriter(raw, size) if "w" in mode else io.BufferedReader(raw, size)

    def shutdown(self, how) -> None:
        if how in (socket.SHUT_WR, socket.SHUT_RDWR):
            try:
                with self._lock:
                    try:
                        self._obj.unwrap()        # queues TLS close_notify
                    except (ssl.SSLWantReadError, ssl.SSLError, ValueError):
                        pass
                self._flush()
            except OSError:
                pass
        self.sock.shutdown(how)

    def close(self) -> None:
        self.sock.close()

    def getpeercert(self, binary_form: bool = False):
        with self._lock:
            return self._obj.getpeercert(binary_form)

    def version(self):
        with self._lock:
            return self._obj.version()

    def cipher(self):
        with self._lock:
            return self._obj.cipher()

    def settimeout(self, t) -> None:
        self.sock.settimeout(t)

    def gettimeout(self):
        return self.sock.gettimeout()

    def fileno(self) -> int:
        return self.sock.fileno()

    def __getattr__(self, name):                  # family, getpeername, setsockopt, ...
        return getattr(self.sock, name)


# ================================================================== our clients' side
class PinError(ConnectionError):
    pass


def connect_pinned(host: str, port: int, pin: str | None, timeout: float = 10.0):
    """(TLSConn, the host's pin) to host:port. With `pin`, a host whose public key isn't that one is
    refused (PinError) before anything is sent; without one (pairing), the key seen is returned to be
    pinned."""
    raw = socket.create_connection((host, int(port)), timeout=timeout)
    try:
        t = TLSConn(raw, client_context(), server_side=False)
        t.handshake(timeout)
        der = t.getpeercert(True)
        seen = pin_of_cert(der) if der else ""
        if pin and not secrets.compare_digest(seen, pin):
            raise PinError(f"{host}'s security key changed since this computer paired with it (it is "
                           f"{short_code(seen)} now, it was {short_code(pin)}), so nothing was sent to it. "
                           "If the AI Suite there wasn't reinstalled, something on the network may be getting "
                           "in between. To trust the new key, pair with it again.")
        raw.settimeout(None)
        return t, seen
    except BaseException:
        try:
            raw.close()
        except OSError:
            pass
        raise


def _pump(src, dst) -> None:
    try:
        while True:
            data = src.recv(65536)
            if not data:
                break
            dst.sendall(data)
    except OSError:
        pass
    finally:
        try:
            dst.shutdown(socket.SHUT_WR)
        except OSError:
            pass


class PinnedRelay:
    """A listener on this computer's 127.0.0.1 that carries each connection to host:port over TLS,
    checking the host's key against the pin (pin_get()) every time. Programs here (urllib, requests,
    the app's windows, WebSockets) speak plain http to 127.0.0.1; only TLS goes over the network.
    on_pin(seen): the key seen while nothing was pinned (pin it). last_error: why the last
    connection was refused (PinError text), else None."""

    def __init__(self, host: str, port: int, pin_get, on_pin=None):
        self.host, self.port, self.pin_get, self.on_pin = host, int(port), pin_get, on_pin
        self.last_error = None
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(64)
        self.local_port = self.sock.getsockname()[1]
        self.closed = False
        threading.Thread(target=self._accept, daemon=True, name=f"tls-relay-{host}:{port}").start()

    def _accept(self) -> None:
        while not self.closed:
            try:
                c, _addr = self.sock.accept()
            except OSError:
                if self.closed:
                    return
                time.sleep(0.2)
                continue
            threading.Thread(target=self._serve, args=(c,), daemon=True).start()

    def _serve(self, c) -> None:
        up = None
        try:
            pin = self.pin_get()
            up, seen = connect_pinned(self.host, self.port, pin)
            self.last_error = None
            if not pin and seen and self.on_pin:
                self.on_pin(seen)
            c.settimeout(None)
            threading.Thread(target=_pump, args=(c, up), daemon=True).start()
            _pump(up, c)
        except PinError as e:
            self.last_error = str(e)
        except ssl.SSLError:
            self.last_error = (f"{self.host} didn't answer with encryption, so nothing was sent to it. If it runs "
                               "an older AI Suite, update it there.")
        except (OSError, ValueError):
            pass
        finally:
            for s in (c, up):
                if s is not None:
                    try:
                        s.close()
                    except OSError:
                        pass

    def close(self) -> None:
        self.closed = True
        try:
            self.sock.close()
        except OSError:
            pass
