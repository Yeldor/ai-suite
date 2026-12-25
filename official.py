"""Is this the original AI Suite?

The original, trusted AI Suite is published only at OFFICIAL_URL. Every official zip carries
OFFICIAL.json: the SHA-256 of each of its code files, signed by the original author's release key
(ECDSA P-256; the private key never leaves the author's computer, its public half is PUBLIC_KEY
below). At start the AI Suite, Bootleg Claude and the host-only edition call status():

  official   OFFICIAL.json is signed by that key and every code file matches it, none added
  author     no OFFICIAL.json, but this computer holds the release key: the author's working copy
  modified   anything else: a file changed or added, no record, or a record not signed by that key

The LICENSE (section 2) requires a modified version to tell the person running it, when it starts,
that it isn't the original and where the original is, and not to be usable until that person has
explicitly agreed. The original code does that itself: a "modified" copy shows the agreement
(AGREEMENT_*) until it is accepted for that exact set of files (fingerprint), and says it isn't the
original wherever the app shows its version. Keeping this working satisfies the LICENSE.

Standard library only (the curve arithmetic is node/tlsconn.py's).
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import sys

APP_DIR = os.path.dirname(os.path.abspath(__file__))
if os.path.join(APP_DIR, "node") not in sys.path:
    sys.path.insert(0, os.path.join(APP_DIR, "node"))
import tlsconn  # noqa: E402  (P-256 arithmetic, DER)

OFFICIAL_URL = "https://github.com/Yeldor/ai-suite"
OFFICIAL_NAME = "Yeldor's AI Suite"
MANIFEST = "OFFICIAL.json"
# The original author's release key (public half). A different key is a different publisher.
PUBLIC_KEY = (0xc78ea3532bef8ce4c1dc1f1aa23f4bc7f581d23744f5c7a576c6df11737742b6,
              0x740f0e1ba9e4d1357cc45b2a4d15ca7649323f592c32fe20934e636fed7864ab)
KEY_FILE = os.path.join(os.path.expanduser("~"), ".ai-suite-release", "signing_key.pem")
# What counts as the program: these kinds of files, in these folders (user data never does).
CODE_EXT = (".py", ".js", ".html", ".bat", ".command", ".sh")
CODE_DIRS = ("", "brains", "core", "tools", "node", "node/host_ui", "vb_ui", "browser_ext")
EXTRA_FILES = ("LICENSE", "browser_ext/manifest.json")
ACCEPTED_FILE = "unofficial_ok.json"

AGREEMENT_TITLE = "This isn't the original AI Suite"
AGREE_BUTTON = "I understand this isn't the original"
QUIT_BUTTON = "Quit"


def agreement_text(why: str) -> str:
    return (f"This copy's files don't match an official release of {OFFICIAL_NAME} ({why}). Someone other "
            f"than the original author may have changed it. The original, trusted files are published only at "
            f"{OFFICIAL_URL}. Use this copy only if you trust where it came from.")


# ------------------------------------------------------------------ which files are the program
def is_code(rel: str) -> bool:
    rel = rel.replace("\\", "/")
    if rel in EXTRA_FILES:
        return True
    folder, _, name = rel.rpartition("/")
    return folder in CODE_DIRS and name.lower().endswith(CODE_EXT) and not name.startswith(".")


def code_files(root: str = APP_DIR) -> list:
    """The program's files in a folder (relative paths with "/"), sorted."""
    out = []
    for folder in CODE_DIRS:
        d = os.path.join(root, *folder.split("/")) if folder else root
        try:
            names = os.listdir(d)
        except OSError:
            continue
        for n in names:
            rel = f"{folder}/{n}" if folder else n
            if os.path.isfile(os.path.join(d, n)) and is_code(rel):
                out.append(rel)
    out += [f for f in EXTRA_FILES if os.path.isfile(os.path.join(root, f))]
    return sorted(set(out))


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def fingerprint(root: str = APP_DIR) -> str:
    """One SHA-256 over this copy's program files (names and bytes): what an agreement is remembered for."""
    h = hashlib.sha256()
    for rel in code_files(root):
        try:
            with open(os.path.join(root, *rel.split("/")), "rb") as f:
                h.update(rel.encode() + b"\0" + f.read() + b"\0")
        except OSError:
            h.update(rel.encode() + b"\0?\0")
    return h.hexdigest()


# ------------------------------------------------------------------ signatures
def _canonical(record: dict) -> bytes:
    """What the signature covers: the version, the program files, and (in newer records) the release tag
    and every other file of the zip ("data": docs, requirements.txt... which the updater writes only
    when they're signed). Older records without them keep verifying."""
    body = {"version": record.get("version"), "files": record.get("files")}
    for k in ("release", "data"):
        if k in record:
            body[k] = record[k]
    return json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _verify(msg: bytes, sig_der: bytes, pub=PUBLIC_KEY) -> bool:
    try:
        _t, s, _e = tlsconn._read_tlv(sig_der, 0)
        _t, rs, re_ = tlsconn._read_tlv(sig_der, s)
        r = int.from_bytes(sig_der[rs:re_], "big")
        _t, ss, se = tlsconn._read_tlv(sig_der, re_)
        sv = int.from_bytes(sig_der[ss:se], "big")
    except (IndexError, ValueError):
        return False
    n = tlsconn._N
    if not (0 < r < n and 0 < sv < n) or not tlsconn._on_curve(pub):
        return False
    z = int.from_bytes(hashlib.sha256(msg).digest(), "big")
    w = pow(sv, -1, n)
    pt = tlsconn._ec_add(tlsconn._ec_mul(z * w % n), tlsconn._ec_mul(r * w % n, pub))
    return pt is not None and pt[0] % n == r


def signing_key():
    """The release key's private number when this computer holds the original author's key, else None."""
    try:
        with open(KEY_FILE, "rb") as f:
            d = tlsconn._key_from_pem(f.read())
        return d if tlsconn._ec_mul(d) == PUBLIC_KEY else None
    except (OSError, ValueError, IndexError):
        return None


def make_record(files: dict, version: str, release: str | None = None, data: dict | None = None):
    """A signed OFFICIAL.json body for {rel: bytes or sha256 hex} (program files; `data`: the zip's other
    files), or None without the author's key."""
    d = signing_key()
    if d is None:
        return None

    def hashed(m):
        return {k: (v if isinstance(v, str) else _sha(v)) for k, v in sorted(m.items())}
    rec = {"version": version, "files": hashed(files)}
    if release:
        rec["release"] = release
    if data is not None:
        rec["data"] = hashed(data)
    rec["signature"] = base64.b64encode(tlsconn._ecdsa_sign(d, _canonical(rec))).decode("ascii")
    rec["published_at"] = OFFICIAL_URL
    return rec


# ------------------------------------------------------------------ the check
def status(root: str = APP_DIR) -> dict:
    """{"kind": "official" | "author" | "modified", "version", "why", "fingerprint", "url"}."""
    out = {"kind": "modified", "version": None, "why": "", "url": OFFICIAL_URL, "name": OFFICIAL_NAME}
    path = os.path.join(root, MANIFEST)
    rec = None
    try:
        with open(path, encoding="utf-8") as f:
            rec = json.load(f)
    except FileNotFoundError:
        rec = None
    except (OSError, ValueError):
        out["why"] = "its release record can't be read"
    if rec is None and not out["why"]:
        if signing_key() is not None:
            out.update(kind="author", why="the original author's working copy")
        else:
            out["why"] = "it has no signed release record"
    elif isinstance(rec, dict):
        files = rec.get("files") if isinstance(rec.get("files"), dict) else {}
        try:
            sig = base64.b64decode(str(rec.get("signature") or ""))
        except ValueError:
            sig = b""
        if not files or not _verify(_canonical(rec), sig):
            out["why"] = "its release record isn't signed by the original author"
        else:
            out["version"] = rec.get("version")
            have = set(code_files(root))
            changed = []
            for rel, digest in files.items():
                try:
                    with open(os.path.join(root, *rel.split("/")), "rb") as f:
                        if _sha(f.read()) != digest:
                            changed.append(f"{rel} was changed")
                except OSError:
                    changed.append(f"{rel} is missing")
            changed += [f"{rel} was added" for rel in sorted(have - set(files))]
            if changed:
                out["why"] = changed[0] + (f", and {len(changed) - 1} more" if len(changed) > 1 else "")
            else:
                out.update(kind="official", why="")
    out["fingerprint"] = fingerprint(root)
    return out


def label(st: dict | None = None) -> str:
    """One line for wherever the app shows its version."""
    st = st or status()
    if st["kind"] == "official":
        return f"Official {OFFICIAL_NAME} {st.get('version') or ''}".strip()
    if st["kind"] == "author":
        return "The author's working copy (not a release)"
    return f"Not the original AI Suite — the original is at {OFFICIAL_URL}"


# ------------------------------------------------------------------ the agreement
def _accepted_path() -> str:
    try:
        import osbits
        base = osbits.app_data_dir(create=True)
    except Exception:  # noqa: BLE001
        base = os.path.join(os.path.expanduser("~"), ".ai-suite")
        os.makedirs(base, exist_ok=True)
    return os.path.join(base, ACCEPTED_FILE)


def needs_agreement(st: dict | None = None) -> bool:
    """A modified copy that the person here hasn't yet agreed to use (for these exact files)."""
    st = st or status()
    if st["kind"] != "modified":
        return False
    try:
        with open(_accepted_path(), encoding="utf-8") as f:
            ok = json.load(f).get("fingerprints") or []
    except (OSError, ValueError, AttributeError):
        ok = []
    return st["fingerprint"] not in ok


def accept(st: dict | None = None) -> bool:
    """Remember that the person here agreed to use this modified copy (these exact files)."""
    st = st or status()
    path = _accepted_path()
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            data = {}
    except (OSError, ValueError):
        data = {}
    fps = [f for f in data.get("fingerprints") or [] if isinstance(f, str)]
    if st["fingerprint"] not in fps:
        fps = (fps + [st["fingerprint"]])[-50:]
    data["fingerprints"] = fps
    try:
        with open(path + ".tmp", "w", encoding="utf-8") as f:
            json.dump(data, f)
        os.replace(path + ".tmp", path)
        return True
    except OSError:
        return False


def view() -> dict:
    """What a window needs: status, label, whether to ask, and the words to ask with."""
    st = status()
    return {"kind": st["kind"], "version": st.get("version"), "why": st.get("why"), "url": OFFICIAL_URL,
            "label": label(st), "ask": needs_agreement(st), "title": AGREEMENT_TITLE,
            "text": agreement_text(st.get("why") or "it isn't a signed release"),
            "agree": AGREE_BUTTON, "quit": QUIT_BUTTON}


def console_agreement() -> bool:
    """For programs started in a console (Start host): ask there. False when the person didn't agree
    (or nobody can be asked: then it stops, telling them how)."""
    st = status()
    if not needs_agreement(st):
        if st["kind"] != "official":
            print("  " + label(st))
        return True
    print()
    print("  " + AGREEMENT_TITLE.upper())
    print("  " + agreement_text(st.get("why") or "it isn't a signed release"))
    if not sys.stdin or not sys.stdin.isatty():
        print("  Start it once in a window to agree to this, then it can run this way.")
        return False
    try:
        ans = input("  Type yes to agree that you know this isn't the original: ").strip().lower()
    except EOFError:
        ans = ""
    if ans in ("yes", "y"):
        accept(st)
        return True
    print("  Not started.")
    return False


if __name__ == "__main__":
    print(json.dumps(view(), indent=2))
