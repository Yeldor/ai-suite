#!/usr/bin/env python3
"""AI host server: the network face of one host (stage 2 of docs/compute-nodes.md).

  python host.py [--home DIR] [--port 47800] [--listen 127.0.0.1] [--name NAME]
                 [--discovery-port 47801] [--parent-pid PID] [--print-admin-token]

Standard library only, Python 3.9+, Windows / macOS / Linux. Runs the host agent (agent.py, same
folder) in-process with the same home, so everything the agent knows (GPUs, engines, models,
downloads) is served from here. Only computers on private networks are answered (127/8, 10/8,
172.16/12, 192.168/16, 169.254/16, ::1, fc00::/7, fe80::/10, IPv4-mapped forms included).

HTTP on <listen>:<port> (JSON unless stated; errors are {"error": "plain English"}):
  GET    /v1/hello                       no auth: {app, version, host_id, name, os, port, code, features,
                                         tls: {pin, code, cert_sha256, min}};
                                         features: what this server does beyond version 1; code: the
                                         first 12 hex characters of sha256 over host.py + agent.py + gpus.py +
                                         vb_common.py + share.py + tlsconn.py (their bytes, in that order, read when this server
                                         started; a missing file counts as empty), so whoever copies new
                                         files can tell a server still running the old ones
  POST   /v1/pair {code, client_name}    no auth: {token, role, host_id, name, client_id, tls_pin}
  GET    /v1/me                          who the caller is + what it may do
  GET    /v1/settings | PUT (owner)      host name, allow_client_downloads, ollama_url, proxy_offset
  GET    /v1/history                     owner: what "Delete all history" (Settings) would delete here, with
                                         counts and sizes: {groups: [{key: chats | made | uploads, title,
                                         default, items: [{what, path, count, unit, bytes}], engines, note}],
                                         skipped: [{what, path, why}]}
  POST   /v1/history/delete {groups: [...], confirm: "delete"}   owner: empties those places for good.
                                         chats: Bootleg Claude's saved chats when this server runs from its
                                         app folder (CONVERSATIONS_DIR, else <app>/conversations: *.json and
                                         files/) and Ollama's ~/.ollama/history; made: ComfyUI's output and
                                         temp folders (<home>/engine-<port> too) and the job lists of the
                                         running picture engines; uploads: ComfyUI's input folder. ComfyUI's
                                         own marker files stay. -> {ok, removed: {group: {chats, files, bytes}},
                                         engines_cleared, errors, error_count, view}; 409 while another
                                         delete runs. Never models, settings, keys, pairing, the store or
                                         workspace / project folders: a folder that is a drive, the home
                                         folder or a general one in it (Pictures, Documents...), or that holds
                                         ComfyUI, its models, the app, this host's data or Ollama's, is left
                                         alone and listed in "skipped"
  POST|GET|DELETE /v1/pairing-code       owner: make / show / withdraw the 6-digit code
  GET    /v1/clients                     owner: paired computers
  DELETE /v1/clients/<id>                owner: unpair one (not the host's own key)
  POST   /v1/agent {args: [...]}         agent.run(args) with per-role limits; engine-start of an image
                                         engine (ComfyUI) also opens an engine proxy and adds proxy_port
  GET|PUT /v1/store/<name>               axioms | dogmas | prefs | theme, text/plain, <= 64 KB (404 "not
                                         set" only when there is no such file; 503 when it can't be read).
                                         GET carries ETag: "<version>" and X-Store-Version (version = the
                                         agent's store version: sha256 hex of the stored bytes, "none" when
                                         nothing is stored). PUT may carry If-Match: <version> (quoted or not;
                                         also its first 16+ hex digits, the clients' short form; "none" or ""
                                         = only if nothing is stored yet; * = only if something is) or
                                         If-None-Match: *; a mismatch is 409 {error, conflict: true, text,
                                         version} with the text stored now (null: none) and its version, and
                                         nothing is written. PUT answers {ok, name, bytes, version}. Every
                                         PUT checks and writes under the agent's own store-set file lock
                                         (<home>/store/<name>.lock), so a save here and one through the
                                         agent on this computer can't both win (503 if it can't be had)
  POST   /v1/shutdown [{if_idle: true}]  owner, from this computer only: stop the server. With if_idle: 409
                                         {"error": "in use"} (and nothing stops) while an engine-start is
                                         under way, another computer holds an engine, or anyone has a
                                         place in a line or a turn
  POST   /v1/share/poke {port, device, change}   owner, from this computer only: the agent's note after
                                         another program's lease change or stop (docs/gpu-sharing.md
                                         4.9; change "added" | "released" | "stopped" - the owner's Stop
                                         - | "swept" - the agent's sweep, not his Stop) -> {ok, note} at
                                         once (note: what the owner's new window
                                         should know, or null); then one look at the agent's engines, so
                                         a stopped engine's hold and door go and the owner's presence on
                                         each card is known (owner_take)
  GET    /v1/share/state?since=REV&wait=25   any paired computer: the sharing view (docs/gpu-sharing.md
                                         6.1; the owner's has more), a long-poll: at once when rev > since,
                                         else when it changes (at most min(wait, 30) s); counts as contact
  POST   /v1/share/join {card, kind, app} | leave {ticket|card} | start {ticket|card} | done {card} |
         let-next-go {ticket|card} | check-again {card}       another computer's place in line and turn
  GET    /v1/share/settings | PUT (owner)    {settings, schema} (other computers: the public part only);
                                         PUT is partial -> {ok, settings} or 400 {error, key}
  GET    /v1/share/people | PUT /v1/share/people/<client id>   owner: nickname, VIP, counts as me, can
                                         use, block
  POST   /v1/share/owner {card|"all", action: use_now|gaming|give_back|pause|resume, how, until,
         minutes}                        owner, from this computer only (403 "Only on the host computer
                                         itself." otherwise)
  POST   /v1/share/admin {action: end_turn|add_time|move|remove|give_turn, card, ticket, to, minutes}  owner
  *      /ollama/<path>                  streamed reverse proxy to the host's Ollama: the ollama_url setting,
                                         except on Windows / Linux while it is the default - there the
                                         host's own chat engine (agent engine-start --kind ollama, on the
                                         card set for chat), started on first use and stopped with the server
  GET    /admin                          the host admin page (host_ui/admin.html)
Encryption (node/tlsconn.py): every connection from another computer - the API port and every
engine door - must be TLS (1.2 or newer, forward-secret AEAD suites only). A connection is told
apart by its first byte: a TLS handshake is answered with the host's own certificate (an ECDSA
P-256 key made on the first start in <home>/tls/, kept; the certificate naming this computer, valid
397 days, kept and made again in its last month); plain http from another computer is never served
(a GET is sent to the same address over https, anything else gets 400). Only this computer itself
(127.0.0.1, ::1: the owner's own windows, and ssh tunnels, which ssh encrypts) may also speak plain
http. The AI Suite and Bootleg Claude pin the host's key when they pair (the SHA-256 of the
certificate's public key: hello's tls.pin) and refuse a host whose key changed; browsers warn about
the self-made certificate once.
Auth: "Authorization: Bearer <token>" or cookie aihost_token. Requests addressed (Host header) to
anything but an IP address, localhost, a .local name, this computer's name or the host's name are
refused (421), so a web page can't reach the server through DNS rebinding.
Computers that aren't the owner may start and stop only image engines (ComfyUI) and download only
from Hugging Face (huggingface.co, hf.co) or Civitai (https). Chat engines (Ollama) are the owner's:
other computers use chat models through /ollama, where downloading and removing models is the
owner's too.

Engines and leases (docs/gpu-sharing.md 5): the agent keeps "leases" in engines.json - one per
process (or name) that needs an engine - and stops an engine only when no live lease is left. This
server holds ONE lease per engine it serves (--lease-pid <this process> --lease-role host --lease-by
host), and in memory a "ref" per computer using that engine: an engine-start from a computer adds
its ref (also on an engine that was already running), and so does every request it sends through
the engine's proxy. A computer's engine-stop only drops its own ref ({"ok", "stopped": [port],
"released": true, "still_running": true|false, "others_using": bool}) - another computer's work, or
the owner's own windows, carry on; a computer may "stop" only an engine it holds a ref on.
engine-release --port N | --device D (no lease options), from any computer and from the owner's key
too, is the same letting go answered the agent's way ({"ok", "released", "count", "stopped": [ports
that really stopped], "still_running", "others_using"}; nothing to let go of: released false and a
note). Refs lapse after REF_TTL seconds without a request or an open connection. When the last ref
is gone the server keeps the engine ready for the owner's keep_warm_minutes (<home>/share.json, as
the AI Suite reads it; KEEP_WARM_S without it) - none while a full-screen program is up or that can't
be told - then releases its lease, and the agent stops the engine unless the owner (the AI Suite,
Bootleg Claude) holds one too. A release the agent couldn't do keeps the hold and is tried again.
The server's own chat engine is held the same way (it replaces --owner-pid), for as long as the
server runs. Other computers never pass lease options (403) and never see the server's lease id.
The owner's engine-start without lease options gets the server's lease too (and a ref); with lease
options of its own it is passed on as given (no door: that program reaches the engine itself). The
owner's engine-stop through /v1/agent stays a forced stop. On the way out the server releases every
lease it holds (no keep-warm), after any engine start still under way has finished (at most
START_WAIT); a start that ends later gives its lease back itself.

Engine proxy: for each image engine served, a TCP listener on <listen>:<engine port +
proxy_offset>. The first request on a connection must carry a valid token (cookie or bearer), or
be GET /__aihost_auth?token=T&next=/ (sets the cookie, 302 to next). The owner's key: the
connection is piped raw to the engine, exactly as it came (keep-alive, WebSockets). Any other
computer: one request per connection ("Connection: close" both ways), so every request is seen:
  - WebSocket: only GET /ws carrying both Upgrade: websocket and Connection: upgrade (any other
    request is judged as below, whatever its headers say). Its clientId is put in that computer's
    own namespace: aihost-<client8>-... is kept when no other computer has it open, any other id X
    becomes aihost-<client8>-<sha256(client id, X)[:12]> (the same X, the same id), none gets a
    fresh one - so no computer can take the owner's windows' sockets or another computer's. The
    handshake alone goes to the engine; only on its 101 is the connection piped raw, else that one
    answer is passed on and the connection ends
  - POST /prompt: number and front removed; prompt_id kept only when it is a canonical UUID that
    no queued item or another computer's job uses (a fresh one when the queue is too big to read);
    client_id: one of this computer's WebSocket ids (an id X it names maps as above; else its
    newest socket); extra_data.aihost_person = its client id; number = 10^9 + n (so the owner's
    own prompts, numbered by ComfyUI from 0, always run first)
  - POST /interrupt, /queue {clear|delete}, /jobs/<id>/cancel, /jobs/cancel, /history
    {clear|delete}: narrowed to that computer's own jobs (one GET /queue or /history first);
    nothing of anyone else's is touched (a global interrupt stops only its own running picture, by
    id). POST /free: answered without forwarding
  - those rewritten bodies are taken only as UTF-8 JSON (another charset or a Content-Encoding:
    415) and sent on as plain application/json with the caller's Content-Type dropped
  - add-on manager routes (manager, customnode, snapshot, externalmodel) and writes to /internal:
    403. ComfyUI settings and saved workflows (POST|PUT|PATCH|DELETE /settings*, /userdata*):
    answered as ComfyUI would without forwarding (the host's ComfyUI settings are the owner's);
    /users writes and changes to /assets (other than an upload): 403
  - anything else is forwarded as it is (one request, its body passed on as it arrives; a
    Transfer-Encoding other than plain chunked, two length headers, or folded header lines: 400)
A leading /api is ignored when deciding what a request is (ComfyUI serves every route under both);
rewritten requests go to the exact route that was judged. Every request renews that computer's ref;
the owner's connections through a door hold the engine too (while open, then REF_TTL).
Chat engines never get a proxy (that would bypass /ollama's owner-only rules).

Sharing (share.py, docs/gpu-sharing.md phase 2): picture cards are used in turns. Every request of
another computer on a door is admitted by the line first (share.Board.admit): the person whose turn
it is - or who is first on a free card (an automatic place in line, for older clients) - gets the
rules above; anyone else may look (reads, WebSocket) and a POST /prompt of theirs is kept as a saved
picture ({"prompt_id", "number": -1, "aihost": {"saved": true, ...}}) that runs by itself on their
turn; a blocked computer is refused. Answered on the door itself (never forwarded): GET
/__aihost/overlay.js (host_ui/overlay.js), GET /__aihost/state?since=&wait= (the share view plus
"this_card"), POST /__aihost/act {action: leave|done|let_next_go|check_again|rejoin} (header
X-AIHost: 1) -> 200 {"ok": true, ...} or {"ok": false, "error"}. GET / (ComfyUI's page) gets <script
src="/__aihost/overlay.js" defer></script> before </head>; someone who may not look at the card yet
(or whose engine isn't running) gets host_ui/waiting.html instead. A computer's engine-start on a card
that isn't free for it (the owner holds it, or someone else's turn while its engine is stopped)
answers 409 {"error", "sharing": {ticket, card, state, position, eta}}.

/ollama (docs/gpu-sharing.md 4.10): a request to unload a model (no prompt / messages, keep_alive
0) is answered at once without forwarding while another computer is answering with that model or
used it in the last CHAT_RECENT seconds; a warm-up (no prompt / messages) for a model that isn't
loaded is answered at once ({"done_reason": "load", "aihost": {"deferred": true}}) while another
computer uses another model; other computers' keep_alive (missing, negative, unreadable or longer)
becomes CHAT_KEEP_S (and 0 on an answer becomes CHAT_RECENT while someone else uses that model). The
owner's requests are passed as they are (apart from the unload rule). Bodies are read as Ollama (Go)
reads them: top-level keys match whatever their case, so they are judged and sent on in lower case,
and a body naming one field twice is refused (400); another computer's body that isn't one UTF-8 JSON
object is refused too.

Connections: at most HTTP_MAX_CONNS (HTTP_MAX_PER_IP per address). When full, the connection that
has waited longest (a finished one still closing, an idle keep-alive, one still sending its request,
or one whose caller hasn't shown a key yet) is closed to make room; requests that have shown a valid
key are never closed for room. This computer's own 127.0.0.1 / ::1 has room beyond the total (its
per-address cap still applies), so the owner can't be locked out by computers on the network.

Discovery: UDP <discovery port> answers the datagram "AIHOST-DISCOVER 1" with the hello JSON.

State in <home> (default ~/ai-host): host.json, clients.json, admin_token (0600), store/,
host.log. On start one JSON line is printed ({"ok": true, ...} or {"error": ...}); everything
else goes to host.log.
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import http.client
import http.server
import io
import ipaddress
import json
import os
import posixpath
import re
import secrets
import signal
import socket
import socketserver
import sys
import threading
import time
import traceback
import urllib.parse
import uuid

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    # Embedded Pythons (ComfyUI portable's ._pth file) don't put the script's folder on sys.path.
    sys.path.insert(0, HERE)

import agent  # noqa: E402
import share  # noqa: E402
import tlsconn  # noqa: E402

APP = "ai-host"
HOST_VERSION = 2
# What this server can do beyond version 1 (hello's "features"): engines held through agent leases
# with per-computer refs, the per-request guest proxy, versioned store texts (ETag / If-Match), and
# sharing (the /v1/share/* line, turns, VIPs and the owner's override), and the owner's "Delete all
# history" (/v1/history), and TLS for every connection from another computer (tlsconn.py).
HOST_FEATURES = ("leases", "guest-proxy", "store-versions", "sharing", "history", "tls")
DEFAULT_PORT = 47800
DISCOVERY_PORT = 47801
DISCOVER_MSG = b"AIHOST-DISCOVER 1"
UI_DIR = os.path.join(HERE, "host_ui")
IS_WIN = os.name == "nt"

STORE_NAMES = ("axioms", "dogmas", "prefs", "theme")
STORE_MAX = 64 * 1024             # bytes per stored text
JSON_MAX = 1024 * 1024            # request bodies of the JSON endpoints
PAIR_MAX = 16 * 1024              # the one unauthenticated body (/v1/pair: a code and a name; a long
#                                   name is trimmed to 60, not refused) - all callers together: 4 MB
OLLAMA_MAX = 64 * 1024 * 1024     # chat requests can carry images
READ_STEP = 64 * 1024             # bodies are read this much at a time (memory follows what arrives)
OLLAMA_CONNECT = 5                # seconds to reach Ollama
OLLAMA_READ = 900                 # seconds Ollama may stay silent (loading a big model)
OLLAMA_RETRY = 10                 # after the host's own chat engine failed to start, its error is
#                                   repeated this long before the next try (no start per request)
HEAD_MAX = 64 * 1024              # a request head (HTTP server: plus what one read takes past its end;
#                                   engine proxy: the first request on a connection)
IDLE_TIMEOUT = 120                # a connection that sends nothing (idle keep-alive) is closed after this
HEAD_DEADLINE = 15                # once a request starts arriving, its head must be complete within this
BODY_DEADLINE = 20                # the body of the one unauthenticated request with a body (/v1/pair)
LINGER = 2.0                      # after a close, drop what the caller still sends for this long (no RST)
LINGER_MAX = 1024 * 1024          # ... or until this much has been dropped
HTTP_MAX_CONNS = 256              # open connections to the HTTP server (all callers together)
HTTP_MAX_PER_IP = 64              # ... from one address
PROXY_MAX_CONNS = 512             # open connections to the engine proxies (all of them together)
PROXY_MAX_PER_IP = 256
# This computer's own addresses (the Suite and the admin page it opens use these). They have room
# beyond the total cap (their per-address cap still applies), so callers on the network can't lock
# the owner out. Other loopback addresses (127.0.0.2, ...) count like any caller.
OWNER_ADDRS = frozenset(("127.0.0.1", "::1"))
CODE_TTL = 600                    # a pairing code lives 10 minutes
PAIR_WINDOW = 600
PAIR_MAX_BAD = 5                  # wrong codes per address per PAIR_WINDOW
CODE_MAX_BAD = 20                 # wrong guesses (from anyone) before the current code is withdrawn
SEEN_FLUSH = 60                   # last_seen / last_ip reach the disk at most this often
USER_REFRESH = {"gpus": 60, "catalog": 600}   # how often a non-owner may force a re-check
HOST_CLIENT_ID = "host"           # the host's own admin entry in clients.json

USER_CMDS = frozenset(("info", "gpus", "config", "engines", "catalog", "status", "models", "jobs", "job",
                       "disk", "engine-start", "engine-stop", "engine-release"))
DOWNLOAD_CMDS = frozenset(("install", "add", "cancel"))
OLLAMA_USER = frozenset({("GET", "api/tags"), ("GET", "api/ps"), ("GET", "api/version"),
                         ("POST", "api/chat"), ("POST", "api/generate"), ("POST", "api/show"),
                         ("POST", "api/embed"), ("POST", "api/embeddings")})
OLLAMA_ADMIN = frozenset({("POST", "api/pull"), ("DELETE", "api/delete"), ("POST", "api/copy"),
                          ("POST", "api/create")})
CHAT_GATED = ("api/chat", "api/generate", "api/embed", "api/embeddings")   # requests that use a model
DEFAULT_SETTINGS = {"allow_client_downloads": True, "ollama_url": "http://127.0.0.1:11434", "proxy_offset": 1000}
# A value in host.json that doesn't pass its check falls back to this (else to its default): an
# unreadable switch that opens the host up to other computers reads as off.
BAD_SETTING_FALLBACK = {"allow_client_downloads": False}
DOWNLOAD_SITES = ("huggingface.co", "civitai.com")   # (and their subdomains) for computers that aren't the owner
DOWNLOAD_EXACT = ("hf.co",)                          # Hugging Face's short address (exactly this name)
# The host agent's options (agent.Host.dispatch's _parse call): keep in step with agent.py.
# Computers that aren't the owner are held to exactly these; the owner's newer options go to the
# agent, which judges them itself.
AGENT_FLAGS = ("--refresh", "--all", "--if-missing")
LEASE_OPTS = ("--owner-pid", "--lease-pid", "--lease-name", "--lease-ttl", "--lease-role", "--lease-by",
              "--lease-label", "--lease", "--keep-warm")
AGENT_VALUED = ("--device", "--port", "--kind", "--b64") + LEASE_OPTS + ("--if-version",)
IMAGE_KIND = "comfy"              # the only engine kind other computers may start or stop
HOST_LEASE_LABEL = "Shared with other computers"
CHAT_LEASE_LABEL = "Chat for this host's users"
# Why the line gives an engine back (share.Board.release_reason), in the log's words.
RELEASE_WHY = {"gaming": "the owner is gaming", "offline": "its card went offline",
               "blip": "its pictures kept failing with a card error though the card is there"}
KEEP_WARM_S = 180                 # an engine no computer uses any more stays ready this long (then released)
REF_TTL = 300                     # a computer's ref on an engine lapses after this long without contact
START_WAIT = 160                  # on the way out, wait this long for engine starts still under way
RELEASE_LOG = 64                  # leases given back recently (a start that renewed one of them asks again)
GUEST_NUMBER = 10 ** 9            # other computers' prompts are numbered from here (the owner's from 0)
SUBMIT_MAX = 16 * 1024 * 1024     # a POST /prompt body from another computer
MUTATE_MAX = 1024 * 1024          # the body of a queue / interrupt / history / cancel request
ENGINE_READ_MAX = 8 * 1024 * 1024  # an engine answer this server reads whole (queue, history)
ENGINE_IO = 10                    # seconds for this server's own requests to an engine
WS_HANDSHAKE = 30                 # seconds an engine may take to answer another computer's WebSocket handshake
HISTORY_PAGE = 64                 # /history entries read per request when the whole history is too big to read
RELEASE_RETRY = 60                # a lease the agent couldn't give back is tried again after this (doubling) ...
RELEASE_RETRY_MAX = 900           # ... up to this
CHAT_KEEP_S = 600                 # other computers' chat models stay loaded at most this long after use
CHAT_RECENT = 120                 # a model used this recently by someone else isn't unloaded / swapped
GUEST_COMFY_SETTINGS = False      # may other computers change ComfyUI's settings / saved workflows?
#                                   (or the owner's share setting guest_comfy_settings)
HTML_MAX = 2 * 1024 * 1024        # ComfyUI's page read whole to add the overlay (bigger: passed as it is)
ENGINE_LOOK_S = 10                # an engine refusing a door's connection: one look at the agent's engines per this
CLOSING_WAIT = 1.0                # on the way out, long-polls get this long to carry the closing notice

MSG_AUTH = ("This computer isn't paired with this host (or its pairing was removed). "
            "Pair it again from the AI Suite.")
MSG_OWNER = "Only the host's owner can do that."
MSG_PRIVATE = "This host only answers computers on its own private network."
# (Never "busy" or "try again in a moment": Visual Builder retries such answers for 3 minutes.)
MSG_BUSY = "This host has too many open connections right now. It takes new ones as others close."
MSG_HOST = ("This host only answers requests addressed to its IP address, localhost or its .local name. "
            "Connect with the address shown in the AI Suite.")
MSG_DL_SITE = ("Other computers can only download from Hugging Face or Civitai (https links). "
               "The host's owner can add other links.")
MSG_OWNER_ENGINE = ("This computer hasn't opened that engine through this host, so it can't stop it (only the "
                    "host's owner can). Other computers can stop only engines they opened through this host.")
MSG_ADDONS = "Only the host's owner can change ComfyUI's add-ons."
MSG_ASSETS = "Only the host's owner can change or remove ComfyUI's saved files on this host."
MSG_CODING = ("This host takes these requests only as plain UTF-8 JSON (no other character set, no "
              "compression).")
MSG_SHUTTING = "This host is shutting down."
MSG_ENGINE_GONE = "The image engine on this host didn't answer. Open it again from the AI Suite."
MSG_CARD_ENGINE_DOWN = "This card's picture engine isn't running right now. Your place in line is kept."
MSG_CHAT_ENGINE = ("Other computers can start and stop only image engines (ComfyUI) on this host. Chat models "
                   "are used through the host's chat service; its chat engines are the owner's.")

_PRIVATE_NETS = tuple(ipaddress.ip_network(n) for n in (
    "127.0.0.0/8", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "169.254.0.0/16",
    "::1/128", "fc00::/7", "fe80::/10"))

CODE_FILES = ("host.py", "agent.py", "gpus.py", "vb_common.py", "share.py", "tlsconn.py")   # what hello's "code" covers, in order


def code_stamp(folder: str = HERE) -> str:
    """The first 12 hex characters of sha256 over the bytes of CODE_FILES in `folder`, in that order
    (a missing or unreadable file counts as empty)."""
    h = hashlib.sha256()
    for name in CODE_FILES:
        try:
            with open(os.path.join(folder, name), "rb") as f:
                h.update(f.read())
        except OSError:
            pass
    return h.hexdigest()[:12]


CODE_STAMP = code_stamp()         # the code this process loaded (read once, at start)


# ============================================================================ small helpers
def peer_allowed(addr) -> bool:
    """Is this peer address on a private network (or this computer)? IPv4-mapped IPv6
    addresses (::ffff:a.b.c.d) are judged by their IPv4 part; anything unparseable is refused."""
    try:
        s = str(addr or "").strip()
        if s.startswith("[") and s.endswith("]"):
            s = s[1:-1]
        ip = ipaddress.ip_address(s.split("%", 1)[0])       # drop an IPv6 zone ("fe80::1%eth0")
    except ValueError:
        return False
    if ip.version == 6 and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return any(ip.version == n.version and ip in n for n in _PRIVATE_NETS)


def _sha(token: str) -> str:
    return hashlib.sha256(str(token).encode("utf-8", "replace")).hexdigest()


def _clean_text(s, limit: int = 60) -> str:
    return re.sub(r"[\x00-\x1f\x7f]", "", str(s or "")).strip()[:limit].strip()


def _load_dict(path) -> dict:
    d = agent._load(path, {})
    return d if isinstance(d, dict) else {}


def _write_secret(path: str, text: str) -> None:
    """Write a file only this user can read (0600 on POSIX), atomically."""
    tmp = f"{path}.{os.getpid()}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)
    if not IS_WIN:
        os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def _safe_next(nxt: str) -> str:
    """Only a path on the same server ("/..."), never another site. Spaces and non-ASCII
    characters are percent-encoded so the Location header is plain ASCII."""
    nxt = str(nxt or "/")
    if (not nxt.startswith("/") or nxt.startswith("//") or "\\" in nxt or len(nxt) > 2000
            or any(ord(ch) < 0x20 or ord(ch) == 0x7f for ch in nxt)):
        return "/"
    return re.sub(r"[^\x21-\x7e]", lambda m: urllib.parse.quote(m.group(0), safe=""), nxt)


def _check_setting(key: str, v, lenient: bool = False) -> tuple:
    """(True, clean value) or (False, plain-English problem). `lenient` (host.json read from
    disk) also takes "true"/"false"/0/1 for switches and digit strings for numbers."""
    if key == "name":
        name = _clean_text(v, 200)
        if not name or len(name) > 60:
            return False, "The host name must be 1 to 60 characters."
        return True, name
    if key == "allow_client_downloads":
        if isinstance(v, bool):
            return True, v
        if lenient and isinstance(v, (str, int)):
            s = str(v).strip().lower()
            if s in ("true", "yes", "on", "1"):
                return True, True
            if s in ("false", "no", "off", "0"):
                return True, False
        return False, "allow_client_downloads must be true or false."
    if key == "ollama_url":
        bad = (False, "The Ollama address must look like http://127.0.0.1:11434.")
        if not isinstance(v, str):
            return bad
        url = v.strip().rstrip("/")
        try:
            u = urllib.parse.urlsplit(url)
            ok = u.scheme in ("http", "https") and bool(u.hostname) and len(url) < 300 and not u.query \
                and not u.fragment and (u.port is None or 0 < u.port < 65536) \
                and not re.search(r"[\s\x00-\x1f\x7f]", url)
        except ValueError:
            ok = False
        return (True, url) if ok else bad
    if key == "proxy_offset":
        if lenient and isinstance(v, str) and re.fullmatch(r"[0-9]{1,5}", v.strip()):
            v = int(v.strip())
        if not isinstance(v, int) or isinstance(v, bool) or not 1 <= v <= 30000:
            return False, "proxy_offset must be a whole number from 1 to 30000."
        return True, v
    return False, f"Unknown setting '{key}'."


def download_url_ok(url) -> bool:
    """May a computer that isn't the owner have this host download from `url`? Only https on
    huggingface.co / civitai.com (or a subdomain) or hf.co, default port, no user part, no IP address."""
    if not isinstance(url, str) or len(url) > 4000 or re.search(r"[\s\\\x00-\x1f\x7f]", url):
        return False
    try:
        u = urllib.parse.urlsplit(url)
    except ValueError:
        return False
    m = re.fullmatch(r"([a-z0-9-]+(?:\.[a-z0-9-]+)+)\.?(?::443)?", (u.netloc or "").lower())
    if u.scheme != "https" or not m:
        return False
    name = m.group(1)
    return name in DOWNLOAD_EXACT or any(name == d or name.endswith("." + d) for d in DOWNLOAD_SITES)


def _agent_opts(args: list, lenient: bool = False) -> tuple:
    """The agent's own reading of a command's arguments: ({option: value or True}, [positional]),
    AgentError on a bad one. `lenient` (the owner): an option newer than AGENT_FLAGS / AGENT_VALUED
    is left for the agent to judge instead of refused here (it isn't in the answer)."""
    try:
        return agent._parse(args, flags=AGENT_FLAGS, valued=AGENT_VALUED)
    except agent.AgentError:
        if not lenient:
            raise
    known = AGENT_FLAGS + AGENT_VALUED
    rest = [a for a in args if not (a.startswith("--") and len(a) > 2 and a.partition("=")[0] not in known)]
    return agent._parse(rest, flags=AGENT_FLAGS, valued=AGENT_VALUED)


def _host_name_part(value: str):
    """The name or address in a Host header ("name", "name:port", "[v6]:port"), lower case, or
    None when the header isn't well formed."""
    v = str(value or "").strip().lower()
    if not v or len(v) > 255:
        return None
    if v.startswith("["):
        end = v.find("]")
        if end < 0 or (v[end + 1:] and not re.fullmatch(r":[0-9]{1,5}", v[end + 1:])):
            return None
        return v[1:end]
    name, sep, port = v.rpartition(":")
    if sep:
        if not re.fullmatch(r"[0-9]{1,5}", port):
            return None
        v = name
    return v[:-1] if v.endswith(".") else v


def _same_pid(a, b) -> bool:
    """Same engine process? (Unknown on either side counts as the same.)"""
    return a is None or b is None or str(a) == str(b)


def _is_ip(text: str) -> bool:
    try:
        ipaddress.ip_address(text.replace("%25", "%").split("%", 1)[0])
        return True
    except ValueError:
        return False


def _linger_close(sock: socket.socket, seconds: float = LINGER, limit: int = LINGER_MAX) -> None:
    """Close a connection gracefully: send FIN, then read and drop what the caller still sends
    (briefly), so an answer already sent isn't lost to a TCP reset for unread data."""
    try:
        sock.shutdown(socket.SHUT_WR)
        end, got = time.monotonic() + seconds, 0
        while got < limit:
            left = end - time.monotonic()
            if left <= 0:
                break
            sock.settimeout(left)
            data = sock.recv(65536)
            if not data:
                break
            got += len(data)
    except OSError:
        pass
    try:
        sock.close()
    except OSError:
        pass


def _secure(app, sock, ip: str, port: int, limiter=None):
    """Every connection from another computer is TLS. Returns what to serve: a TLSConn after the
    handshake; the plain socket only for this computer itself (127.0.0.1 / ::1 - the owner's own
    windows and ssh tunnels, which ssh encrypts); None when the connection was dealt with here
    (closed or silent, or plain http from the network: told to use https). A failed handshake raises
    (OSError / ssl.SSLError); the caller closes the connection."""
    kind = tlsconn.sniff(sock, IDLE_TIMEOUT)
    if kind is None:
        return None
    if kind == "plain":
        if _is_loopback(ip):
            return sock
        _to_https(app, sock, port)
        return None
    tls = getattr(app, "tls", None)
    if tls is None:                               # (its key couldn't be set up: logged at start)
        return None
    t = tls.wrap(sock, HEAD_DEADLINE)
    if limiter is not None:
        limiter.swap(sock, t)
    return t


def _to_https(app, sock, port: int) -> None:
    """Plain http from another computer is never served: a browser's GET is sent to the same address
    over https, anything else is told to use https. (Nothing is read past the request head.)"""
    buf, end = b"", time.monotonic() + HEAD_DEADLINE
    try:
        while b"\r\n\r\n" not in buf and len(buf) <= HEAD_MAX:
            left = end - time.monotonic()
            if left <= 0:
                break
            sock.settimeout(left)
            chunk = sock.recv(65536)
            if not chunk:
                break
            buf += chunk
    except OSError:
        pass
    lines = buf.split(b"\r\n\r\n", 1)[0].decode("latin-1", "replace").split("\r\n")
    first = lines[0].split(" ") if lines else []
    method, target = (first[0], first[1]) if len(first) == 3 else ("", "")
    host = next((ln.partition(":")[2].strip() for ln in lines[1:] if ln.partition(":")[0].strip().lower() == "host"), "")
    name = _host_name_part(host) if host else None
    if method in ("GET", "HEAD") and name and app.host_header_ok(host) and target.startswith("/") \
            and not target.startswith("//"):
        where = (f"[{name}]" if ":" in name else name) + f":{int(port)}"
        data = (f"HTTP/1.1 302 Found\r\nLocation: https://{where}{target}\r\nContent-Length: 0\r\n"
                "Cache-Control: no-store\r\nConnection: close\r\n\r\n").encode("latin-1", "replace")
    else:
        data = _raw_json(400, {"error": "This host only takes encrypted connections from other computers: "
                                        "use https:// (the AI Suite does this by itself)."})
    _send_and_close(sock, data)


def _send_and_close(sock: socket.socket, data: bytes) -> None:
    """Answer and close a connection whose request we won't serve (the request may still be
    unread)."""
    try:
        sock.settimeout(2)
        sock.sendall(data)
    except OSError:
        pass
    _linger_close(sock)


def _listen_host(listen: str) -> str:
    """An address of this computer that reaches a server listening on `listen`."""
    first = (listen or "").split(",")[0].strip().strip("[]")
    return "127.0.0.1" if first in ("", "0.0.0.0", "::", "localhost") else first


def _is_loopback(addr) -> bool:
    """127.x / ::1 (or their IPv4-mapped form): only this computer."""
    try:
        ip = ipaddress.ip_address(str(addr or "").strip("[]").split("%", 1)[0])
    except ValueError:
        return False
    if ip.version == 6 and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return ip.is_loopback


def _bind_socket(sock: socket.socket, host: str, port: int) -> None:
    # Windows: a plain bind already refuses a port another program listens on, and (unlike
    # SO_EXCLUSIVEADDRUSE) still allows a quick restart while old connections sit in TIME_WAIT;
    # SO_REUSEADDR there would let two servers share the port. POSIX needs SO_REUSEADDR for the
    # quick restart and it never lets two listeners share a port.
    if not IS_WIN:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    if sock.family == socket.AF_INET6:
        try:
            sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0 if host == "::" else 1)
        except (OSError, AttributeError):
            pass
    sock.bind((host, port))


def _tcp_listener(host: str, port: int) -> socket.socket:
    s = socket.socket(socket.AF_INET6 if ":" in host else socket.AF_INET, socket.SOCK_STREAM)
    try:
        _bind_socket(s, host, port)
        s.listen(64)
        s.settimeout(1.0)                    # the accept loop wakes up to notice a stop
    except OSError:
        s.close()
        raise
    return s


_REASONS = {302: "Found", 400: "Bad Request", 401: "Unauthorized", 403: "Forbidden", 413: "Payload Too Large",
            415: "Unsupported Media Type", 431: "Request Header Fields Too Large", 502: "Bad Gateway",
            503: "Service Unavailable"}

_PAGE = ("<!doctype html><html><head><meta charset=\"utf-8\"><title>AI host</title><style>"
         "body{font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif;background:#1f1e1d;"
         "color:#ecece9;display:flex;align-items:center;justify-content:center;height:100vh;margin:0}"
         "div{max-width:460px;padding:24px;line-height:1.5}h2{margin:0 0 8px;font-size:18px}p{color:#a6a29b}"
         "@media (prefers-color-scheme:light){body{background:#f6f5f2;color:#1f1e1d}p{color:#5f5b55}}"
         "</style></head><body><div><h2>{title}</h2><p>{text}</p></div></body></html>")


def _raw_page(code: int, title: str, text: str) -> bytes:
    body = _PAGE.replace("{title}", title).replace("{text}", text).encode("utf-8")
    head = (f"HTTP/1.1 {code} {_REASONS.get(code, 'Error')}\r\nContent-Type: text/html; charset=utf-8\r\n"
            f"Content-Length: {len(body)}\r\nCache-Control: no-store\r\nConnection: close\r\n\r\n")
    return head.encode("latin-1") + body


def _raw_json(code: int, obj) -> bytes:
    body = json.dumps(obj).encode("utf-8")
    head = (f"HTTP/1.1 {code} {_REASONS.get(code, 'Error')}\r\nContent-Type: application/json; charset=utf-8\r\n"
            f"Content-Length: {len(body)}\r\nCache-Control: no-store\r\nConnection: close\r\n\r\n")
    return head.encode("latin-1") + body


def _raw_empty(code: int = 200) -> bytes:
    """An answer with no body (ComfyUI's own answer to /queue, /interrupt, /free, /history)."""
    reason = {200: "OK", 204: "No Content"}.get(code) or _REASONS.get(code, "Error")
    extra = "" if code == 204 else "Content-Length: 0\r\n"
    return f"HTTP/1.1 {code} {reason}\r\n{extra}Cache-Control: no-store\r\nConnection: close\r\n\r\n".encode("latin-1")


def store_version(data) -> str:
    """The version of a stored text, as the agent computes it (agent.store_version: sha256 hex of its
    bytes, "none" when nothing is stored)."""
    fn = getattr(agent, "store_version", None)
    if callable(fn):
        try:
            v = fn(None if data is None else bytes(data))
            if isinstance(v, str) and v:
                return v
        except Exception:  # noqa: BLE001 - fall back to the same formula
            pass
    return "none" if data is None else hashlib.sha256(bytes(data)).hexdigest()


def store_version_matches(given: str, data) -> bool:
    """Does a version a client names (If-Match) mean the text stored now (`data`, None = nothing)?
    Accepted: the agent's form (full sha256 hex / "none"), and the clients' short form (the first
    16 or more hex digits / ""); case and surrounding quotes don't matter."""
    g = str(given or "").strip().lower()
    if data is None:
        return g in ("", "none")
    if g in ("", "none"):
        return False
    full = hashlib.sha256(bytes(data)).hexdigest()
    own = store_version(data).lower()
    return g == own or (len(g) >= 16 and re.fullmatch(r"[0-9a-f]+", g) is not None and full.startswith(g))


def _etag_list(value: str) -> list:
    """The versions an If-Match / If-None-Match header names (quotes and W/ dropped); ["*"] for *."""
    out = []
    for part in str(value or "").split(","):
        p = part.strip()
        if p.startswith("W/"):
            p = p[2:].strip()
        if len(p) >= 2 and p[0] == p[-1] == '"':
            p = p[1:-1]
        out.append(p.strip())
    return out or [""]


def _open_in_file_manager(folder: str) -> bool:
    """Show a folder in this computer's file manager (Explorer, Finder, the desktop's own). Only ever
    on the owner's click, never by itself. False when it couldn't."""
    import subprocess
    try:
        if IS_WIN:
            os.startfile(folder)                                  # noqa: S606 - a folder, never a program
        else:
            tool = "open" if sys.platform == "darwin" else "xdg-open"
            subprocess.Popen([tool, folder], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, start_new_session=True)
        return True
    except Exception:  # noqa: BLE001
        return False


def _pick_folder(start: str, prompt: str):
    """The system's own folder chooser on this computer's screen (Windows: the Forms folder dialog via
    PowerShell; macOS: AppleScript's choose folder; Linux: zenity or kdialog). (True, folder or None when
    cancelled) or (False, plain reason). Only ever on the owner's click, at this computer."""
    import subprocess
    env = dict(os.environ, AIHOST_START=start or "", AIHOST_PROMPT=prompt)
    if IS_WIN:
        script = ("[Console]::OutputEncoding = [Text.Encoding]::UTF8; Add-Type -AssemblyName System.Windows.Forms; "
                  "$d = New-Object System.Windows.Forms.FolderBrowserDialog; $d.Description = $env:AIHOST_PROMPT; "
                  "$d.ShowNewFolderButton = $true; if ($env:AIHOST_START -and (Test-Path -LiteralPath $env:AIHOST_START)) "
                  "{ $d.SelectedPath = $env:AIHOST_START }; "
                  "$o = New-Object System.Windows.Forms.Form -Property @{TopMost = $true; ShowInTaskbar = $false}; "
                  "if ($d.ShowDialog($o) -eq [System.Windows.Forms.DialogResult]::OK) { [Console]::Out.Write($d.SelectedPath) }")
        cmds = [["powershell", "-NoProfile", "-STA", "-NonInteractive", "-Command", script]]
    elif sys.platform == "darwin":
        cmds = [["osascript", "-e", 'set p to system attribute "AIHOST_PROMPT"', "-e",
                 'set s to system attribute "AIHOST_START"', "-e",
                 'try\nset f to choose folder with prompt p default location (POSIX file s)\non error number -1700\n'
                 'set f to choose folder with prompt p\nend try', "-e", "POSIX path of f"]]
    else:
        cmds = [["zenity", "--file-selection", "--directory", "--title", prompt] + (["--filename", start + "/"] if start else []),
                ["kdialog", "--getexistingdirectory", start or os.path.expanduser("~"), "--title", prompt]]
    for cmd in cmds:
        try:
            p = subprocess.run(cmd, env=env, capture_output=True, timeout=900,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except FileNotFoundError:
            continue
        except (OSError, subprocess.SubprocessError):
            return False, "This computer couldn't show its folder chooser."
        out = p.stdout.decode("utf-8", "replace").strip()
        if out:
            return True, os.path.normpath(out)
        return True, None                                         # cancelled
    return False, "This computer has no folder chooser (type the folder's path instead)."


# --------------------------------------------------------------------------- history
# Host settings > Settings > "Delete all history" (the owner's): the chats kept on this computer and
# everything ComfyUI made here. Only ever what is INSIDE these places; models, settings, the owner key,
# pairing, the store (axioms, dogmas, prefs) and workspace / project folders are never touched.
HISTORY_GROUPS = ("chats", "made", "uploads")
HISTORY_DEFAULT = {"chats": True, "made": True, "uploads": False}
HISTORY_LOCK = threading.Lock()                       # one delete at a time
_MARKER_RE = re.compile(r"^_.*_will_be_put_here$")    # ComfyUI's own marker files: kept
_REPARSE_POINT = 0x400                                # FILE_ATTRIBUTE_REPARSE_POINT (Windows junctions)
_GENERAL_DIRS = ("Desktop", "Documents", "Pictures", "Downloads", "Music", "Videos", "Movies", "OneDrive",
                 "Public", "Library", "Applications", "AppData")


def _is_link(entry) -> bool:
    """A symlink or (Windows) a junction: removed itself, never followed into."""
    try:
        if entry.is_symlink():
            return True
        st = entry.stat(follow_symlinks=False)
        return bool(getattr(st, "st_file_attributes", 0) & _REPARSE_POINT)
    except OSError:
        return True


def _rm_file(path: str) -> None:
    try:
        os.remove(path)
    except PermissionError:
        if not IS_WIN:
            raise
        import stat as _stat
        os.chmod(path, _stat.S_IWRITE)                 # a read-only file on Windows
        os.remove(path)


def _rm_link(path: str) -> None:
    try:
        os.unlink(path)
    except OSError:
        os.rmdir(path)                                 # a junction / directory link: the link itself


def _empty_dir(path: str, delete: bool, errors=None, keep=None) -> tuple:
    """(files, bytes) inside `path`, never `path` itself; with delete=True each is removed as it is
    counted (counted only once it is gone). Links count as one file of 0 bytes and are removed
    themselves. keep(name) -> True keeps a top-level entry."""
    files = size = 0
    try:
        entries = list(os.scandir(path))
    except FileNotFoundError:
        return 0, 0
    except OSError as e:
        if errors is not None:
            errors.append(f"{path}: {e.strerror or e}")
        return 0, 0
    for entry in entries:
        if keep and keep(entry.name):
            continue
        try:
            if _is_link(entry):
                if delete:
                    _rm_link(entry.path)
                files += 1
            elif entry.is_dir(follow_symlinks=False):
                f, n = _empty_dir(entry.path, delete, errors)
                files += f
                size += n
                if delete:
                    try:
                        os.rmdir(entry.path)
                    except OSError:
                        pass                           # something inside stayed (its error is listed)
            else:
                n = entry.stat(follow_symlinks=False).st_size
                if delete:
                    _rm_file(entry.path)
                files += 1
                size += n
        except OSError as e:
            if errors is not None:
                errors.append(f"{entry.path}: {e.strerror or e}")
    return files, size


def _norm(path: str) -> str:
    return os.path.normcase(os.path.realpath(os.path.abspath(path)))


def _holds(parent: str, child: str) -> bool:
    """Is `child` the folder `parent` itself, or inside it?"""
    try:
        return os.path.commonpath([parent, child]) == parent
    except ValueError:                                 # different drives
        return False


def _history_problem(path: str, protect: list):
    """Why this folder must not be emptied, or None when it may be. ComfyUI's folders can be set to any
    folder at all, so a whole drive, the home folder or a general one in it, or a folder holding
    ComfyUI, its models, the app, this host's data or Ollama's is left alone."""
    p = _norm(path)
    if os.path.dirname(p) == p:
        return "it's a whole drive"
    home = _norm(os.path.expanduser("~"))
    if p == home:
        return "it's your whole home folder"
    for name in _GENERAL_DIRS:
        if p == _norm(os.path.join(home, name)):
            return f"it's your whole {name} folder, not one of ComfyUI's own"
    for what, q in protect:
        if q and _holds(p, _norm(q)):
            return f"it holds {what}"
    return None


def _chats_dir():
    """Where Bootleg Claude keeps its saved chats on this computer, or None when this server doesn't run
    from the app's folder (a host that only shares, like ~/ai-host/node on a Mac)."""
    env = os.environ.get("CONVERSATIONS_DIR")
    if env:
        return os.path.abspath(os.path.expanduser(env))
    app_dir = os.path.dirname(HERE)
    if os.path.isfile(os.path.join(app_dir, "gui.py")):
        return os.path.join(app_dir, "conversations")
    return None


def _chat_files(folder: str) -> list:
    """The chat files themselves (<id>.json, and .json.tmp left by an interrupted save)."""
    try:
        return [e for e in os.scandir(folder)
                if e.is_file(follow_symlinks=False) and e.name.endswith((".json", ".json.tmp"))]
    except OSError:
        return []


def _flag_value(args: list, flag: str):
    """--flag VALUE or --flag=VALUE from ComfyUI's extra arguments, else None."""
    for i, a in enumerate(args):
        a = str(a)
        if a == flag and i + 1 < len(args):
            return str(args[i + 1])
        if a.startswith(flag + "="):
            return a.split("=", 1)[1]
    return None


def fullscreen_app():
    """Is a full-screen program (a game, a presentation) up on this computer? One read-only call
    (shell32 SHQueryUserNotificationState: 2 busy, 3 Direct3D full screen, 4 presentation); no GPU is
    touched. False off Windows; None when it couldn't be asked (callers then take the game's side,
    like the AI Suite's own check)."""
    if not IS_WIN:
        return False
    try:
        import ctypes
        st = ctypes.c_int(0)
        if ctypes.windll.shell32.SHQueryUserNotificationState(ctypes.byref(st)) != 0:
            return None
        return st.value in (2, 3, 4)
    except Exception:  # noqa: BLE001 - unknown: the caller assumes a game may be up
        return None


def _keepalive(sock: socket.socket) -> None:
    """Short TCP keepalive, so a computer that vanished (sleep, network gone) is noticed in about a
    minute: 30 s idle, then probes every 5 s."""
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        if IS_WIN and hasattr(socket, "SIO_KEEPALIVE_VALS"):
            sock.ioctl(socket.SIO_KEEPALIVE_VALS, (1, 30000, 5000))
        else:
            for name, val in (("TCP_KEEPIDLE", 30), ("TCP_KEEPINTVL", 5), ("TCP_KEEPCNT", 6)):
                opt = getattr(socket, name, None)
                if opt is not None:
                    sock.setsockopt(socket.IPPROTO_TCP, opt, val)
    except (OSError, ValueError, AttributeError):
        pass


def _engine_path(target: str) -> str:
    """The path an engine (ComfyUI, aiohttp) acts on for this request target, the way its router
    sees it: percent-decoded, // and dot segments resolved, a trailing / dropped, and any leading
    /api removed (every route is served under both). Lower case, for matching only.

    A target in origin form ("/...") is cut at "?" / "#" as it is - never through urlsplit, which
    reads a leading "//" as a host name ("//prompt" would be judged as "/"). Guests' targets starting
    with "//" are refused before this anyway (EngineProxy._serve)."""
    if target.startswith("/"):
        path = target.split("#", 1)[0].split("?", 1)[0] or "/"
    else:
        path = urllib.parse.urlsplit(target).path or "/"
    for _ in range(3):                                   # %2561 -> %61 -> a
        dec = urllib.parse.unquote(path)
        if dec == path:
            break
        path = dec
    path = re.sub(r"[/\\]+", "/", "/" + path)
    path = posixpath.normpath(path)
    path = "/" + path.lstrip("/")
    path = path.lower()                                  # (before /api goes: "/API/prompt" is "/prompt" too)
    while path == "/api" or path.startswith("/api/"):
        path = path[4:] or "/"
    if len(path) > 1:
        path = path.rstrip("/") or "/"
    return path


_ADDON_SEGS = frozenset(("manager", "customnode", "snapshot", "externalmodel", "comfyui-manager", "comfyui_manager"))
_USERDATA_RE = re.compile(r"/(v2/)?(settings|userdata|users)(/.*)?")


def _tokens(value) -> list:
    """The comma-separated tokens of a header value (Connection, Upgrade), lower case."""
    return [t.strip().lower() for t in str(value or "").split(",") if t.strip()]


def _is_ws(method: str, path: str, headers: dict) -> bool:
    """Is this request a WebSocket handshake to ComfyUI's /ws? Only GET /ws (or /api/ws) carrying
    both Upgrade: websocket and Connection: upgrade is one; anything else - whatever its headers
    say - is an ordinary request, judged and forwarded one at a time."""
    return (method == "GET" and path == "/ws" and "websocket" in _tokens(headers.get("upgrade"))
            and "upgrade" in _tokens(headers.get("connection")))


def _classify(method: str, path: str, headers: dict) -> str:
    """What a request from another computer is (docs/gpu-sharing.md 4.2): ws | submit | mutate |
    blocked | assets | userdata | html (ComfyUI's page: GET /) | read."""
    if _is_ws(method, path, headers):
        return "ws"
    if method == "GET" and path in ("/", "/index.html"):
        return "html"
    segs = [s for s in path.split("/") if s]
    first = segs[1] if len(segs) > 1 and segs[0] == "v2" else (segs[0] if segs else "")
    if first in _ADDON_SEGS:
        return "blocked"
    if segs and segs[0] == "internal" and method not in ("GET", "HEAD"):
        return "blocked"
    if first == "assets" and method not in ("GET", "HEAD", "OPTIONS") and not (method == "POST" and len(segs) == 1):
        # (ComfyUI started with --enable-assets: deleting, changing or pruning the host's saved files
        # is the owner's; an upload - POST /assets - is like /upload/image)
        return "assets"
    if method in ("GET", "HEAD", "OPTIONS"):
        return "read"
    if path == "/prompt":
        return "submit"
    if path in ("/queue", "/interrupt", "/free", "/history", "/jobs/cancel") or re.fullmatch(r"/jobs/[^/]+/cancel", path):
        return "mutate"
    if _USERDATA_RE.fullmatch(path):
        return "userdata"
    return "read"


def _canonical_uuid(v) -> bool:
    try:
        return isinstance(v, str) and str(uuid.UUID(v)) == v
    except (ValueError, AttributeError, TypeError):
        return False


def _comfy_error(code: int, kind: str, message: str, details: str = "") -> bytes:
    """A refusal in ComfyUI's own error shape (its frontend shows it in its normal error dialog)."""
    return _raw_json(code, {"error": {"type": kind, "message": message, "details": details or message,
                                      "extra_info": {}}, "node_errors": {}})


def _dur_seconds(v):
    """Ollama's keep_alive as seconds (a number of seconds, or a Go duration such as "5m", "1h30m",
    "-1"), or None when it can't be read. A JSON number is read as Ollama reads it: a negative one is
    "forever", any other is cut to whole seconds (0.9 is 0 there - an unload)."""
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        if v != v:                                  # (NaN)
            return None
        return float(v) if v < 0 else float(int(v))
    if not isinstance(v, str):
        return None
    s = v.strip().lower()
    if re.fullmatch(r"[-+]?[0-9]+(\.[0-9]+)?", s):
        f = float(s)
        return f if f < 0 else float(int(f))
    # Go's time.ParseDuration: "1.5h", ".5m", "5.s", "300ms", "2h45m"; µ (micro sign) or μ (Greek mu).
    num = r"(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)"
    m = re.fullmatch(rf"([-+]?)((?:{num}(?:ns|us|µs|μs|ms|s|m|h))+)", s)
    if not m:
        return None
    unit = {"ns": 1e-9, "us": 1e-6, "µs": 1e-6, "μs": 1e-6, "ms": 1e-3, "s": 1, "m": 60, "h": 3600}
    total = sum(float(n) * unit[u] for n, u in re.findall(rf"({num})(ns|us|µs|μs|ms|s|m|h)", m.group(2)))
    return -total if m.group(1) == "-" else total


# Go's encoding/json (Ollama) matches a JSON key to a field ignoring case, and these non-ASCII
# letters fold to ASCII ones there (İ ı -> i, ſ -> s, K Kelvin -> k).
_GO_FOLD = str.maketrans({"İ": "i", "ı": "i", "ſ": "s", "K": "k"})


def _go_key(k: str) -> str:
    """The field a JSON key reaches in Ollama's Go structs (its fields are lower-case ASCII)."""
    return str(k).translate(_GO_FOLD).lower()


class _JsonObj(dict):
    """A parsed JSON object that remembers its keys as sent (duplicates and spelling included)."""

    def __init__(self, pairs):
        super().__init__(pairs)
        self.pairs = pairs


def _no_constant(name):
    """json.loads' parse_constant: NaN / Infinity aren't JSON (Go refuses them too)."""
    raise ValueError(f"{name} isn't JSON")


def _dur_text(seconds: int) -> str:
    seconds = int(seconds)
    return f"{seconds // 60}m" if seconds % 60 == 0 else f"{seconds}s"


def _model_key(m) -> str:
    """A chat model's name as Ollama resolves it ("llama3" is "llama3:latest")."""
    m = str(m or "").strip().lower()
    return m if not m or ":" in m.rsplit("/", 1)[-1] else m + ":latest"


def _ollama_time() -> str:
    t = time.time()
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(t)) + f".{int(t % 1 * 1e6):06d}Z"


class Log:
    def __init__(self, path: str):
        self.path, self.lock = path, threading.Lock()

    def __call__(self, text: str) -> None:
        with self.lock:
            try:
                if os.path.isfile(self.path) and os.path.getsize(self.path) > 1_000_000:
                    keep = agent._tail(self.path, 2000)
                    with open(self.path, "w", encoding="utf-8") as f:
                        f.write(keep + "\n")
                with open(self.path, "a", encoding="utf-8") as f:
                    f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + str(text).rstrip() + "\n")
            except OSError:
                pass


# ================================================================================ state
class State:
    """The host's identity, paired computers, owner key, settings and pairing code."""

    def __init__(self, home: str | None = None):
        self.home = os.path.abspath(os.path.expanduser(home or agent.DEFAULT_HOME))
        os.makedirs(self.home, exist_ok=True)
        self.host_path = os.path.join(self.home, "host.json")
        self.clients_path = os.path.join(self.home, "clients.json")
        self.token_path = os.path.join(self.home, "admin_token")
        self.store_dir = os.path.join(self.home, "store")
        self.log = Log(os.path.join(self.home, "host.log"))
        self.lock = threading.RLock()
        self.store_lock = threading.Lock()  # a conditional PUT checks and writes in one step
        self.host = _load_dict(self.host_path)
        changed = False
        try:
            uuid.UUID(str(self.host.get("host_id")))
        except ValueError:
            self.host["host_id"] = str(uuid.uuid4())
            changed = True
        name = _clean_text(self.host.get("name"))
        if not name:
            node = _load_dict(os.path.join(self.home, "node.json"))
            name = _clean_text(node.get("name")) or _clean_text(socket.gethostname()) or "AI host"
        if name != self.host.get("name"):
            self.host["name"] = name
            changed = True
        # Settings are checked like PUT /v1/settings checks them (host.json may be hand-edited);
        # anything that doesn't pass falls back to its default - or, for a switch that lets other
        # computers do more, to off. A missing setting gets its default.
        settings = dict(DEFAULT_SETTINGS)
        given = self.host.get("settings")
        if given is not None and not isinstance(given, dict):
            self.log(f"host.json: settings={json.dumps(given)[:80]} isn't a set of settings; using the defaults, "
                     f"with {', '.join(f'{k}={json.dumps(v)}' for k, v in BAD_SETTING_FALLBACK.items())}")
            settings.update(BAD_SETTING_FALLBACK)
        for k, v in (given if isinstance(given, dict) else {}).items():
            if k not in DEFAULT_SETTINGS:
                continue
            ok, val = _check_setting(k, v, lenient=True)
            if ok:
                settings[k] = val
            else:
                settings[k] = BAD_SETTING_FALLBACK.get(k, DEFAULT_SETTINGS[k])
                self.log(f"host.json: setting {k}={json.dumps(v)[:80]} isn't valid ({val}); using "
                         f"{json.dumps(settings[k])}")
        if settings != self.host.get("settings"):
            changed = True
        self.host["settings"] = settings
        if changed:
            self.save_host()
        self.clients: list = []
        self._clients_mtime = None
        self._dirty = False
        self._flushed = time.time()
        self._load_clients()
        self.admin_token = self._ensure_admin()
        self.code = None                  # {"code", "expires", "bad"}
        self.code_ended = None            # how the last code ended: used | withdrawn | too_many | expired
        self.bad: dict = {}               # address -> [times of wrong codes]

    # ------------------------------------------------------------------- files
    def save_host(self) -> None:
        with self.lock:
            agent._save(self.host_path, self.host)

    def _load_clients(self) -> None:
        data = agent._load(self.clients_path, [])
        rows = []
        for c in data if isinstance(data, list) else []:
            if (isinstance(c, dict) and c.get("id") and c.get("role") in ("user", "admin")
                    and re.fullmatch(r"[0-9a-f]{64}", str(c.get("token_sha256") or ""))):
                rows.append(c)
        self.clients = rows
        self._clients_mtime = agent._mtime(self.clients_path)

    def _save_clients(self) -> None:
        agent._save(self.clients_path, self.clients)
        if not IS_WIN:
            try:
                os.chmod(self.clients_path, 0o600)
            except OSError:
                pass
        self._clients_mtime = agent._mtime(self.clients_path)
        self._dirty = False
        self._flushed = time.time()

    def _maybe_reload(self) -> None:
        """Another process (--print-admin-token on a fresh home) changed clients.json: re-read it,
        keeping the last_seen we haven't written yet."""
        mt = agent._mtime(self.clients_path)
        if mt == self._clients_mtime:
            return
        seen = {c["id"]: (c.get("last_seen"), c.get("last_ip")) for c in self.clients}
        self._load_clients()
        for c in self.clients:
            if c["id"] in seen and (seen[c["id"]][0] or 0) > (c.get("last_seen") or 0):
                c["last_seen"], c["last_ip"] = seen[c["id"]]

    def flush(self) -> None:
        with self.lock:
            if self._dirty:
                self._save_clients()

    def _ensure_admin(self) -> str:
        tok = ""
        try:
            with open(self.token_path, encoding="utf-8") as f:
                tok = f.read().strip()
        except OSError:
            pass
        if len(tok) < 20:
            tok = secrets.token_urlsafe(32)
            _write_secret(self.token_path, tok)
        elif not IS_WIN:
            try:
                os.chmod(self.token_path, 0o600)
            except OSError:
                pass
        sha = _sha(tok)
        with self.lock:
            me = next((c for c in self.clients if c["id"] == HOST_CLIENT_ID), None)
            if me is None:
                self.clients.insert(0, {"id": HOST_CLIENT_ID, "name": "this host", "role": "admin",
                                        "token_sha256": sha, "created": round(time.time()),
                                        "last_seen": None, "last_ip": None})
                self._save_clients()
            elif me.get("token_sha256") != sha or me.get("role") != "admin":
                me.update(token_sha256=sha, role="admin")
                self._save_clients()
        return tok

    # -------------------------------------------------------------------- auth
    def find_client(self, token) -> dict | None:
        """The paired computer holding this token (a copy), or None."""
        if not token or not isinstance(token, str) or len(token) > 512:
            return None
        sha = _sha(token)
        with self.lock:
            self._maybe_reload()
            found = None
            for c in self.clients:                       # compare every entry: no early exit
                if hmac.compare_digest(sha, str(c.get("token_sha256") or "")):
                    found = c
            return dict(found) if found else None

    def touch(self, client_id: str, ip: str) -> None:
        with self.lock:
            c = next((c for c in self.clients if c["id"] == client_id), None)
            if c is None:
                return
            now = time.time()
            c["last_seen"], c["last_ip"] = round(now), ip
            self._dirty = True
            if now - self._flushed > SEEN_FLUSH:
                self._save_clients()

    def clients_view(self, caller_id: str) -> list:
        with self.lock:
            self._maybe_reload()
            return [{"id": c["id"], "name": c.get("name"), "role": c["role"], "created": c.get("created"),
                     "last_seen": c.get("last_seen"), "last_ip": c.get("last_ip"),
                     "self": c["id"] == HOST_CLIENT_ID, "you": c["id"] == caller_id} for c in self.clients]

    def remove_client(self, client_id: str) -> tuple:
        with self.lock:
            self._maybe_reload()
            if client_id == HOST_CLIENT_ID:
                return 403, {"error": "The host's own key can't be removed."}, None
            c = next((c for c in self.clients if c["id"] == client_id), None)
            if c is None:
                return 404, {"error": "There's no such computer paired with this host."}, None
            self.clients.remove(c)
            self._save_clients()
            return 200, {"ok": True, "removed": client_id}, c["token_sha256"]

    # ----------------------------------------------------------------- pairing
    def new_code(self) -> dict:
        with self.lock:
            self.code = {"code": f"{secrets.randbelow(1_000_000):06d}", "expires": time.time() + CODE_TTL, "bad": 0}
            self.code_ended = None
            return self.code_view()

    def _end_code(self, why: str) -> None:
        if self.code is not None:
            self.code, self.code_ended = None, why

    def code_view(self) -> dict:
        """{code, expires_in}; with no code, "ended" says how the last one ended (used, withdrawn,
        too_many, expired) or is None."""
        with self.lock:
            c, now = self.code, time.time()
            if c and c["expires"] > now:
                return {"code": c["code"], "expires_in": int(c["expires"] - now + 0.999)}
            self._end_code("expired")
            return {"code": None, "expires_in": 0, "ended": self.code_ended}

    def cancel_code(self) -> dict:
        with self.lock:
            self._end_code("withdrawn")
            return {"ok": True}

    def pair(self, code, client_name, ip: str) -> tuple:
        with self.lock:
            now = time.time()
            self.bad = {a: [t for t in ts if now - t < PAIR_WINDOW] for a, ts in self.bad.items()}
            self.bad = {a: ts for a, ts in self.bad.items() if ts}
            tries = self.bad.get(ip, [])
            if len(tries) >= PAIR_MAX_BAD:
                wait = int(PAIR_WINDOW - (now - tries[0])) + 1
                return 429, {"error": f"Too many wrong codes from this computer. Try again in "
                                      f"{max(1, (wait + 59) // 60)} minutes.", "retry_after": wait}
            if self.code and self.code["expires"] <= now:
                self._end_code("expired")
            c = self.code
            given = re.sub(r"[\s-]", "", str(code or ""))
            if c is None or not hmac.compare_digest(given.encode("utf-8"), c["code"].encode("utf-8")):
                self.bad.setdefault(ip, []).append(now)
                if c is not None:
                    c["bad"] += 1
                    if c["bad"] >= CODE_MAX_BAD:
                        self._end_code("too_many")    # too many guesses: the owner makes a new one
                return 403, {"error": "That code isn't right, or it has expired. Make a new code on the host "
                                      "and try again."}
            self._end_code("used")                # single use
            token = secrets.token_urlsafe(32)
            entry = {"id": uuid.uuid4().hex[:12], "name": _clean_text(client_name) or "A computer", "role": "user",
                     "token_sha256": _sha(token), "created": round(now), "last_seen": round(now), "last_ip": ip}
            self.clients.append(entry)
            self._save_clients()
            self.bad.pop(ip, None)
            return 200, {"token": token, "role": "user", "host_id": self.host["host_id"], "name": self.host["name"],
                         "client_id": entry["id"]}

    # ---------------------------------------------------------------- settings
    def settings(self) -> dict:
        with self.lock:
            return dict(self.host["settings"])

    def check_settings(self, upd) -> tuple:
        """(200, {key: clean value}) or (400, {"error"}). Changes nothing."""
        if not isinstance(upd, dict) or not upd:
            return 400, {"error": "Send the settings to change, e.g. {\"name\": \"Studio\"}."}
        allowed = ("name", "allow_client_downloads", "ollama_url", "proxy_offset")
        unknown = [k for k in upd if k not in allowed]
        if unknown:
            return 400, {"error": f"Unknown setting '{unknown[0]}'. Settings: {', '.join(allowed)}."}
        clean = {}
        for k in allowed:
            if k in upd:
                ok, val = _check_setting(k, upd[k])
                if not ok:
                    return 400, {"error": val}
                clean[k] = val
        return 200, clean

    def apply_settings(self, clean: dict) -> None:
        """Store settings already checked by check_settings."""
        clean = dict(clean)
        with self.lock:
            if "name" in clean:
                self.host["name"] = clean.pop("name")
            self.host["settings"].update(clean)
            self.save_host()

    def set_settings(self, upd) -> tuple:
        """(status, answer). Only the keys given change (host.json only; HostServer.set_settings
        also keeps the agent's name in step)."""
        code, clean = self.check_settings(upd)
        if code == 200:
            self.apply_settings(clean)
            return 200, {"ok": True}
        return code, clean

    def put_store(self, name: str, data: bytes) -> None:
        os.makedirs(self.store_dir, exist_ok=True)
        path = os.path.join(self.store_dir, name + ".txt")
        tmp = f"{path}.{os.getpid()}-{threading.get_ident()}.tmp"
        try:
            with open(tmp, "wb") as f:
                f.write(data)
            for attempt in range(5):
                try:
                    os.replace(tmp, path)
                    return
                except PermissionError:           # Windows: a reader has it open for a moment
                    if attempt == 4:
                        raise
                    time.sleep(0.1)
        except OSError:
            try:
                os.remove(tmp)                    # (no half-written temp file left behind)
            except OSError:
                pass
            raise

    def get_store(self, name: str):
        """The stored text's bytes, or None when it was never stored (no such file). Any other
        problem reading it raises OSError: "not set" would let a client's seed (store-set
        --if-missing) overwrite the real text."""
        path = os.path.join(self.store_dir, name + ".txt")
        for attempt in range(5):
            try:
                with open(path, "rb") as f:
                    return f.read()
            except FileNotFoundError:
                return None
            except PermissionError:               # Windows: another request is replacing it this moment
                if attempt == 4:
                    raise
                time.sleep(0.05)
        return None


# ========================================================================== connections
class _Conn:
    """One open connection, by phase:
      wait     waiting for (or receiving) a request head
      anon     handling a request whose caller hasn't shown a valid key (yet)
      busy     handling a request that showed a valid key, or piped to an engine
      closing  answered and closed on our side; still dropping what the caller sends (LINGER)
    Only "busy" connections are never closed to make room for new ones; a connection becomes busy
    only through ConnLimiter.mark_busy."""
    __slots__ = ("sock", "ip", "phase", "since", "head_at", "deadline", "gone", "head_bytes")

    def __init__(self, sock, ip: str):
        self.sock, self.ip = sock, ip
        self.phase, self.since, self.head_at, self.deadline = "wait", time.monotonic(), None, None
        self.head_bytes = 0               # bytes received while waiting for this request's head
        self.gone = False                 # closed by the limiter (to make room, or by stop())

    def waiting(self) -> None:
        self.phase, self.since, self.head_at, self.deadline = "wait", time.monotonic(), None, None
        self.head_bytes = 0

    def anon(self) -> None:
        self.phase, self.since, self.deadline = "anon", time.monotonic(), None

    def busy(self) -> None:
        self.phase, self.since, self.deadline = "busy", time.monotonic(), None

    def closing(self) -> None:
        self.phase, self.since, self.deadline = "closing", time.monotonic(), None


class ConnLimiter:
    """Caps open connections in total and per address, so idle, slow or unpaired callers can't
    each pin a thread without end. When a cap is reached, a connection that isn't busy is closed
    to make room: one already closing first, else the one waiting longest (idle keep-alive, slow
    sender, or a caller that hasn't shown a key); when every one is busy, the new connection is
    refused. OWNER_ADDRS (this computer) aren't held to the total, only to the per-address cap."""

    EVICT_ORDER = (("closing",), ("wait", "anon"))

    def __init__(self, total: int, per_ip: int):
        self.total, self.per_ip = total, per_ip
        self.lock = threading.Lock()
        self.conns: dict = {}             # socket -> _Conn
        self._refusers = threading.BoundedSemaphore(16)

    def refuse(self, sock, data: bytes) -> None:
        """Answer a connection that can't be admitted. A few at a time are closed gracefully on a
        short-lived thread (so the answer isn't lost to a reset); beyond that they're just closed."""
        if not self._refusers.acquire(blocking=False):
            _close(sock)
            return

        def run():
            try:
                _send_and_close(sock, data)
            finally:
                self._refusers.release()
        threading.Thread(target=run, daemon=True, name="refuse").start()

    @staticmethod
    def _owner_addr(ip: str) -> bool:
        try:
            a = ipaddress.ip_address(str(ip or "").strip("[]").split("%", 1)[0])
        except ValueError:
            return False
        if a.version == 6 and a.ipv4_mapped is not None:
            a = a.ipv4_mapped
        return str(a) in OWNER_ADDRS

    def admit(self, sock, ip: str):
        """The new connection's _Conn, or None when it must be refused."""
        victim = None
        with self.lock:
            mine = [r for r in self.conns.values() if r.ip == ip]
            pool = None
            if len(mine) >= self.per_ip:
                pool = mine
            elif len(self.conns) >= self.total and not self._owner_addr(ip):
                pool = list(self.conns.values())
            if pool is not None:
                for phases in self.EVICT_ORDER:
                    free = [r for r in pool if r.phase in phases]
                    if free:
                        victim = min(free, key=lambda r: r.since)
                        break
                if victim is None:
                    return None
                self.conns.pop(victim.sock, None)
                victim.gone = True
            rec = _Conn(sock, ip)
            self.conns[sock] = rec
        if victim is not None:
            _close(victim.sock)           # its thread notices and ends
        return rec

    def get(self, sock):
        with self.lock:
            return self.conns.get(sock)

    def swap(self, old, new) -> None:
        """A connection is now served through `new` (its TLS layer): count and close that instead."""
        with self.lock:
            rec = self.conns.pop(old, None)
            if rec is not None:
                rec.sock = new
                self.conns[new] = rec

    def mark_busy(self, rec: _Conn) -> bool:
        """Make a connection busy (never closed for room) - unless admit() has already chosen it
        to make room (or stop() closed it): then False, and the caller ends the request. Under the
        lock, so admit() can't pick a connection that is turning busy."""
        with self.lock:
            if rec.gone:
                return False
            rec.busy()
            return True

    def release(self, sock) -> None:
        with self.lock:
            self.conns.pop(sock, None)

    def __len__(self) -> int:
        with self.lock:
            return len(self.conns)

    def close_all(self) -> None:
        with self.lock:
            recs = list(self.conns.values())
            self.conns.clear()
        for r in recs:
            r.gone = True
            _close(r.sock)


class _ConnReader(io.RawIOBase):
    """The HTTP handler's socket reader: an idle connection may wait IDLE_TIMEOUT for its next
    request, but once a request starts arriving its head must be complete within HEAD_DEADLINE
    (so one byte every minute can't hold a thread) and within HEAD_MAX bytes (http.server alone
    would keep 100 header lines of 64 KB each per connection, before any key is checked),
    conn.deadline (if set) bounds a body, and a caller that hasn't shown a key gets HEAD_DEADLINE
    for anything else it sends."""

    def __init__(self, sock: socket.socket, conn: _Conn):
        super().__init__()
        self.sock, self.conn = sock, conn

    def readable(self) -> bool:
        return True

    def readinto(self, b) -> int:
        c = self.conn
        if c.deadline is not None:
            end = c.deadline
        elif c.phase == "wait":
            end = None if c.head_at is None else c.head_at + HEAD_DEADLINE
        elif c.phase == "anon":
            end = c.since + HEAD_DEADLINE
        else:
            end = None
        t = IDLE_TIMEOUT if end is None else min(IDLE_TIMEOUT, end - time.monotonic())
        if t <= 0:
            raise socket.timeout("timed out")
        self.sock.settimeout(t)
        n = self.sock.recv_into(b)
        if n and c.phase == "wait":
            if c.head_at is None:
                c.head_at = time.monotonic()
            c.head_bytes += n
            if c.head_bytes > HEAD_MAX + READ_STEP:   # a head is at most HEAD_MAX (+ one read past its end)
                try:
                    self.sock.settimeout(2)
                    self.sock.sendall(_raw_json(431, {"error": "The request's headers are too big."}))
                except OSError:
                    pass
                raise socket.timeout("request head too big")   # http.server ends the connection quietly
        return n


# ========================================================================== engine holds
class Holds:
    """This server's hold on the engines it serves (docs/gpu-sharing.md 5.2): ONE agent lease per
    engine (taken by engine-start --lease-pid <this process> --lease-role host --lease-by host; the
    agent renews the same lease on every such start), and in memory a "ref" per computer using it.
    A ref is renewed by every request through the engine's proxy and stays while that computer has a
    connection open; it lapses REF_TTL seconds after the last contact. The host's own chat engine is
    held while the server runs ("chat"). When nothing holds an engine any more, it is kept ready for
    app.keep_warm_s() seconds (none while a full-screen program is up, or when that can't be told),
    then its lease is given back
    (engine-release; the agent stops the engine unless someone else - the AI Suite, Bootleg Claude -
    holds a lease too). One clock thread sleeps until the next deadline (no polling; with nothing
    due it waits without a time-out). Releases run outside the lock, through app._release_hold.

    The agent renews ONE lease per process, so an engine-start of this server and a release of the
    same lease can meet: every release is noted when it is decided (released, inflight) and again
    when it has finished (app._release_hold -> release_done), and a start that took the lease while
    a release of it was under way (or that finished after the start read its mark) is asked again
    instead of holding an engine the release may have stopped."""

    def __init__(self, app: "HostServer"):
        self.app = app
        self.cond = threading.Condition(threading.RLock())
        self.by_port: dict = {}
        self.closed = False               # the server gave everything back: a later start gives its lease back
        self.released: list = []          # [(mark, lease id)] releases decided / finished lately (newest last)
        self.inflight: dict = {}          # lease id -> releases of it decided but not finished yet
        self.mark = 0
        self.now = time.monotonic         # (tests may move these)
        self.fullscreen = fullscreen_app
        self._thread = None

    # ---------------------------------------------------------------- records
    def take(self, port: int, ans: dict, cid: str | None = None, chat: bool = False, mark: int | None = None):
        """Note an engine-start answer that carries this server's lease: the hold (one per engine)
        plus, with cid, that computer's ref. True when taken; False when the server has already let
        go of everything (stopping): then the caller gives the lease back itself. With `mark` (the
        release_mark read before the start asked the agent): None - nothing taken - when a release
        of that lease was under way meanwhile or finished after `mark`: the caller waits for it
        (wait_released) and asks the agent again."""
        port = int(port)
        with self.cond:
            if self.closed:
                return False
            lease = str(ans["lease"]) if ans.get("lease") else None
            if mark is not None and lease and (self.inflight.get(lease) or self._released_since(mark, lease)):
                return None
            h = self.by_port.get(port)
            if h is None:
                h = self.by_port[port] = {"lease": None, "pid": None, "kind": None, "device": None, "refs": {},
                                          "conns": {}, "chat": False, "warm_until": None, "releasing": False}
            if lease:
                h["lease"] = lease
            h["pid"] = ans.get("pid", h["pid"])
            h["kind"] = ans.get("kind") or h["kind"] or IMAGE_KIND
            h["device"] = ans.get("device") or h["device"]
            h["releasing"] = False
            h["warm_until"] = None
            h.pop("fails", None)
            if cid:
                h["refs"][cid] = self.now()
            if chat:
                h["chat"] = True
            self._wake()
            return True

    def held(self, port) -> bool:
        with self.cond:
            h = self.by_port.get(_int(port))
            return h is not None and not h["releasing"]

    def get(self, port):
        with self.cond:
            h = self.by_port.get(_int(port))
            return None if h is None else dict(h, refs=dict(h["refs"]), conns=dict(h["conns"]))

    def ports(self) -> list:
        with self.cond:
            return sorted(self.by_port)

    def lease_of(self, port):
        with self.cond:
            h = self.by_port.get(_int(port))
            return h["lease"] if h else None

    def has_ref(self, port, cid: str) -> bool:
        with self.cond:
            h = self.by_port.get(_int(port))
            return bool(h and not h["releasing"] and (cid in h["refs"] or h["conns"].get(cid)))

    def users(self, port) -> list:
        """Computer ids holding a ref on that engine (oldest contact first)."""
        with self.cond:
            h = self.by_port.get(_int(port))
            if not h:
                return []
            ids = set(h["refs"]) | {k for k, n in h["conns"].items() if n}
            return sorted(ids, key=lambda k: h["refs"].get(k, 0))

    def warm_until(self, port):
        """When the keep-warm of that engine ends (epoch seconds), or None."""
        with self.cond:
            h = self.by_port.get(_int(port))
            if not h or h["warm_until"] is None:
                return None
            return round(time.time() + (h["warm_until"] - self.now()), 1)

    def touch(self, port, cid: str) -> bool:
        """A request from that computer on that engine: its ref is renewed (made, if new). False
        when this server doesn't hold the engine (any more)."""
        with self.cond:
            h = self.by_port.get(_int(port))
            if h is None or h["releasing"]:
                return False
            h["refs"][cid] = self.now()
            if h["warm_until"] is not None:
                h["warm_until"] = None
                self._wake()
            return True

    def conn_open(self, port, cid: str) -> None:
        with self.cond:
            h = self.by_port.get(_int(port))
            if h is not None and not h["releasing"]:
                h["conns"][cid] = h["conns"].get(cid, 0) + 1
                h["refs"][cid] = self.now()
                h["warm_until"] = None

    def conn_close(self, port, cid: str) -> list:
        """A connection of that computer ended: its contact time is now (the ref lapses REF_TTL
        later unless it comes back)."""
        with self.cond:
            h = self.by_port.get(_int(port))
            if h is None:
                return []
            n = h["conns"].get(cid, 0) - 1
            if n > 0:
                h["conns"][cid] = n
            else:
                h["conns"].pop(cid, None)
            if cid in h["refs"]:
                h["refs"][cid] = self.now()
            self._wake()
            return []

    def drop_ref(self, port, cid: str) -> tuple:
        """That computer is done with the engine (its engine-stop). (had a ref, give back now,
        lease). The engine is kept ready (keep-warm) when nothing else holds it, or is to be given
        back at once (by the caller) when keep-warm doesn't apply."""
        with self.cond:
            h = self.by_port.get(_int(port))
            if h is None or h["releasing"] or not (cid in h["refs"] or h["conns"].get(cid)):
                return False, False, None
            h["refs"].pop(cid, None)
            now = self._settle(h)
            return True, now, h["lease"]

    def forget(self, port) -> dict | None:
        """The engine stopped (or isn't the one this server held): drop its record, no release."""
        with self.cond:
            h = self.by_port.pop(_int(port), None)
            self._wake()
            return h

    def give_back(self, port) -> str | None:
        """Mark one engine's hold as being given back now (no keep-warm): its lease, or None."""
        with self.cond:
            h = self.by_port.get(_int(port))
            if h is None or h["releasing"]:
                return None
            h["releasing"] = True
            self._note_release(h["lease"])
            return h["lease"]

    def release_all(self) -> list:
        """Stopping: every hold is given back, no keep-warm, and later starts give theirs back at
        once. [(port, lease)]."""
        with self.cond:
            self.closed = True
            out = []
            for p, h in sorted(self.by_port.items()):
                if not h["releasing"] and h["lease"]:
                    h["releasing"] = True
                    self._note_release(h["lease"])
                    out.append((p, h["lease"]))
            self.cond.notify_all()
            return out

    def release_mark(self) -> int:
        with self.cond:
            return self.mark

    def released_since(self, mark: int, lease) -> bool:
        """Was a release of this lease decided or finished after `mark`, or is one under way? (A
        start that renewed it at the same moment must ask again: the release may stop the engine
        under it.)"""
        if not lease:
            return False
        with self.cond:
            return bool(self.inflight.get(lease)) or self._released_since(mark, lease)

    def _released_since(self, mark: int, lease) -> bool:
        return any(m > mark and lid == lease for m, lid in self.released)

    def _note_release(self, lease) -> None:
        """(Under the lock) a release of `lease` has been decided; app._release_hold runs it and
        calls release_done."""
        self.mark += 1
        if lease:
            self.released.append((self.mark, lease))
            del self.released[:-RELEASE_LOG]
            self.inflight[lease] = self.inflight.get(lease, 0) + 1

    def release_done(self, lease) -> None:
        """A release of `lease` has finished (given back, kept for a retry, or failed): starts
        waiting for it go on, and one that read its mark before now asks again."""
        if not lease:
            return
        with self.cond:
            n = self.inflight.get(lease, 0) - 1
            if n > 0:
                self.inflight[lease] = n
            else:
                self.inflight.pop(lease, None)
            self.mark += 1
            self.released.append((self.mark, lease))
            del self.released[:-RELEASE_LOG]
            self.cond.notify_all()

    def wait_released(self, lease, timeout: float) -> bool:
        """Wait (at most `timeout` seconds) until no release of `lease` is under way."""
        end = time.monotonic() + timeout
        with self.cond:
            while lease and self.inflight.get(lease):
                left = end - time.monotonic()
                if left <= 0:
                    return False
                self.cond.wait(left)
            return True

    def recheck(self, port) -> None:
        """The line's need of that engine may have ended (a turn ended, saved pictures went): with
        nothing else holding it, its keep-warm starts (or it is given back now)."""
        give = None
        with self.cond:
            h = self.by_port.get(_int(port))
            if h is None or h["releasing"]:
                return
            if self._idle(h):
                if self._settle(h):
                    give = (_int(port), h["lease"])
            elif h["warm_until"] is not None:
                h["warm_until"] = None
            self._wake()
        if give is not None:
            threading.Thread(target=self.app._release_hold, args=(give[0], give[1], "nobody is using it"),
                             daemon=True, name="release").start()

    # ------------------------------------------------------------------ clock
    def _idle(self, h: dict) -> bool:
        if h["chat"] or h["refs"] or any(h["conns"].values()):
            return False
        # (A turn on its card, or saved pictures due there, keep it too: share.Board.needs_engine
        # takes only the board's lock, never the other way round.)
        needs = getattr(self.app, "share_needs", None)
        return not (callable(needs) and h["kind"] in (None, IMAGE_KIND) and needs(self._port_of(h)))

    def _port_of(self, h: dict):
        for p, x in self.by_port.items():
            if x is h:
                return p
        return None

    def _settle(self, h: dict) -> bool:
        """(Under the lock) an engine nothing holds any more: start its keep-warm, or (keep-warm 0,
        a full-screen program up) mark it to be given back now: True, and the caller does that."""
        if not self._idle(h) or h["releasing"] or h["warm_until"] is not None:
            return False
        keep = getattr(self.app, "keep_warm_s", None)
        warm = keep() if callable(keep) else KEEP_WARM_S
        if warm > 0:
            try:
                game = self.fullscreen()
            except Exception:  # noqa: BLE001
                game = None
            if game is not False:
                warm = 0                          # a game is (or may be) up: the memory goes back now
        if warm > 0:
            h["warm_until"] = self.now() + warm
            self._wake()
            return False
        h["releasing"] = True
        self._note_release(h["lease"])
        return True

    def _wake(self) -> None:
        """(Under the lock) the deadlines changed: start the clock thread, or wake it."""
        if self.closed:
            self.cond.notify_all()
            return
        if self._thread is None or not self._thread.is_alive():
            self._thread = threading.Thread(target=self._clock, daemon=True, name="holds-clock")
            self._thread.start()
        self.cond.notify_all()

    def _next(self, now: float):
        """(Under the lock) the earliest deadline, or None."""
        due = None
        for h in self.by_port.values():
            if h["releasing"]:
                continue
            for cid, t in h["refs"].items():
                if not h["conns"].get(cid):
                    d = t + REF_TTL
                    due = d if due is None or d < due else due
            if h["warm_until"] is not None:
                d = h["warm_until"]
                due = d if due is None or d < due else due
        return due

    def _due(self, now: float) -> list:
        """(Under the lock) refs that lapsed, keep-warms that ended: [(port, lease)] to give back."""
        out = []
        for p, h in self.by_port.items():
            if h["releasing"]:
                continue
            for cid in [k for k, t in h["refs"].items() if not h["conns"].get(k) and now - t >= REF_TTL]:
                del h["refs"][cid]
            if h["warm_until"] is not None and now >= h["warm_until"] and self._idle(h):
                h["warm_until"] = None
                h["releasing"] = True
                self._note_release(h["lease"])
                out.append((p, h["lease"]))
                continue
            if not self._idle(h):
                h["warm_until"] = None
                continue
            if self._settle(h):
                out.append((p, h["lease"]))
        return out

    def _clock(self) -> None:
        while True:
            with self.cond:
                if self.closed:
                    return
                now = self.now()
                due = self._next(now)
                if due is None:
                    self.cond.wait()              # nothing scheduled: sleep until something changes
                elif due > now:
                    self.cond.wait(min(due - now, 3600))
                if self.closed:
                    return
                work = self._due(self.now())
            for port, lease in work:
                try:
                    self.app._release_hold(port, lease, "nobody is using it")
                except Exception:  # noqa: BLE001 - the clock keeps going
                    self.app.state.log(f"engine on port {port}: giving it back failed\n{traceback.format_exc()}")


def _int(v):
    try:
        return int(v)
    except (TypeError, ValueError):
        return v


# ========================================================================= engine proxy
def _pump(src: socket.socket, dst: socket.socket) -> None:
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
            dst.shutdown(socket.SHUT_WR)          # pass the end of the stream on
        except OSError:
            pass


def _close(*socks) -> None:
    for s in socks:
        if s is None:
            continue
        try:
            s.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            s.close()
        except OSError:
            pass


def _token_from_headers(headers: dict):
    auth = headers.get("authorization", "")
    if auth[:7].lower() == "bearer ":
        return auth[7:].strip(), "bearer"
    for part in headers.get("cookie", "").split(";"):
        k, _, v = part.strip().partition("=")
        if k == "aihost_token" and v:
            return v.strip().strip('"'), "cookie"
    return None, None


class _TooBig(Exception):
    """A request body over its limit."""


class _Src:
    """What a client sends after its request head: the bytes already read (buf), then the socket."""

    def __init__(self, sock: socket.socket, buf: bytes = b""):
        self.sock, self.buf = sock, buf

    def _more(self) -> bytes:
        if self.buf:
            d, self.buf = self.buf, b""
            return d
        d = self.sock.recv(65536)
        if not d:
            raise ValueError("the caller went away")
        return d

    def _line(self, limit: int = 1024) -> bytes:
        data = b""
        while b"\n" not in data:
            if len(data) > limit:
                raise ValueError("line too long")
            data += self._more()
        line, _, rest = data.partition(b"\n")
        self.buf = rest + self.buf
        return line + b"\n"

    def _exact(self, n: int, sink=None) -> bytes:
        """n bytes: returned, or (sink) passed on as they arrive."""
        out = bytearray()
        while n > 0:
            d = self._more()
            take, extra = d[:n], d[n:]
            if extra:
                self.buf = extra + self.buf
            n -= len(take)
            if sink is not None:
                sink(take)
            else:
                out += take
        return bytes(out)

    @staticmethod
    def _length(headers: dict, strict: bool = True):
        te = (headers.get("transfer-encoding") or "").strip().lower()
        if te:
            # A request: only plain "chunked" (any other coding could be framed differently by the
            # engine than here). An engine's answer: chunked if it says so.
            if not strict and "chunked" in te:
                return "chunked"
            if te != "chunked":
                raise ValueError("unsupported Transfer-Encoding")
            return "chunked"
        val = (headers.get("content-length") or "").strip()
        if not val:
            return 0
        if not re.fullmatch(r"[0-9]{1,18}", val):
            raise ValueError("bad Content-Length")
        return int(val)

    def body(self, headers: dict, limit: int) -> bytes:
        """The whole request body (de-chunked), at most `limit` bytes (_TooBig past it)."""
        n = self._length(headers)
        if n != "chunked":
            if n > limit:
                raise _TooBig()
            return self._exact(n)
        out = bytearray()
        while True:
            size = self._line().split(b";")[0].strip()
            if not re.fullmatch(rb"[0-9A-Fa-f]{1,8}", size):
                raise ValueError("bad chunk")
            k = int(size, 16)
            if k == 0:
                for _ in range(65):
                    if self._line() in (b"\r\n", b"\n"):
                        return bytes(out)
                raise ValueError("too many trailers")
            if len(out) + k > limit:
                raise _TooBig()
            out += self._exact(k)
            if self._line(16) not in (b"\r\n", b"\n"):
                raise ValueError("bad chunk end")

    def forward_body(self, headers: dict, dst: socket.socket, strict: bool = True) -> None:
        """Pass exactly one request body on as it arrives (chunked: as framed, up to its last
        chunk); anything after it (a second request on the connection) is not passed on."""
        n = self._length(headers, strict)
        if n != "chunked":
            self._exact(n, dst.sendall)
            return
        while True:
            line = self._line()
            size = line.split(b";")[0].strip()
            if not re.fullmatch(rb"[0-9A-Fa-f]{1,8}", size):
                raise ValueError("bad chunk")
            dst.sendall(line)
            k = int(size, 16)
            if k == 0:
                for _ in range(65):
                    t = self._line()
                    dst.sendall(t)
                    if t in (b"\r\n", b"\n"):
                        return
                raise ValueError("too many trailers")
            self._exact(k, dst.sendall)
            end = self._line(16)
            if end not in (b"\r\n", b"\n"):
                raise ValueError("bad chunk end")
            dst.sendall(end)


_HOP_HEADERS = frozenset(("connection", "keep-alive", "proxy-connection", "expect", "te", "upgrade"))


def _guest_head(lines: list, target: str | None = None, drop=(), extra=(), connection: str = "close") -> bytes:
    """A request head for the engine: the request line (target replaced if given), the caller's
    header lines without the hop-by-hop ones and `drop`, then `extra`, then Connection: close (one
    request per connection, so nothing after it slips past the checks; "Upgrade" only for a /ws
    handshake)."""
    method, old, ver = lines[0].split()
    out = [f"{method} {target or old} {ver}"]
    for ln in lines[1:]:
        k = ln.partition(":")[0].strip().lower()
        if k in _HOP_HEADERS or k in drop:
            continue
        out.append(ln)
    out += list(extra)
    out.append(f"Connection: {connection}")
    return ("\r\n".join(out) + "\r\n\r\n").encode("latin-1", "replace")


def _coding_problem(lines: list):
    """Why a JSON body this server rewrites (a submit, a queue change) can't be taken: a character
    set other than UTF-8 in its Content-Type, or a Content-Encoding (compression) - the engine would
    decode either differently from what was checked here. None when it's plain UTF-8."""
    for ln in lines[1:]:
        k, _, v = ln.partition(":")
        k = k.strip().lower()
        if k == "content-encoding" and any(t not in ("", "identity") for t in _tokens(v)):
            return "The request was compressed (Content-Encoding)."
        if k == "content-type":
            for param in v.split(";")[1:]:
                name, _, val = param.partition("=")
                if name.strip().lower() == "charset" and val.strip().strip('"').strip().lower() not in ("utf-8", "utf8"):
                    return f"The request's character set ({_clean_text(val.strip().strip(chr(34)), 40)}) isn't UTF-8."
    return None


def _relay_response(up: socket.socket, c: socket.socket, method: str = "GET", first: bytes = b"") -> None:
    """The engine's answer to ONE request, passed to the caller as it comes, with Connection:
    close (the connection ends after it). Its end is where its own framing says (Content-Length,
    the last chunk), or where the engine closes - so an engine that keeps the connection open
    anyway doesn't hold the caller. `first`: what was already read of it."""
    src = _Src(up, first)
    while True:
        buf = b""
        while b"\r\n\r\n" not in buf and len(buf) <= HEAD_MAX:
            try:
                d = src._more()
            except ValueError:
                d = b""
            if not d:
                break
            buf += d
        if b"\r\n\r\n" not in buf:
            c.sendall(buf)                        # no proper head: pass on what came, then end
            return
        head, rest = buf.split(b"\r\n\r\n", 1)
        src.buf = rest
        hl = head.decode("latin-1").split("\r\n")
        parts = hl[0].split()
        code = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 200
        if 100 <= code < 200 and code != 101:
            c.sendall(head + b"\r\n\r\n")         # an interim answer: the real one follows
            continue
        hdrs = {}
        for ln in hl[1:]:
            k, _, v = ln.partition(":")
            hdrs[k.strip().lower()] = v.strip()
        keep = [hl[0]] + [ln for ln in hl[1:] if ln.partition(":")[0].strip().lower()
                          not in ("connection", "keep-alive", "proxy-connection")]
        keep.append("Connection: close")
        c.sendall(("\r\n".join(keep) + "\r\n\r\n").encode("latin-1"))
        break
    if method == "HEAD" or code in (204, 304):
        return
    try:
        if "chunked" in (hdrs.get("transfer-encoding") or "").lower() or \
                re.fullmatch(r"[0-9]{1,18}", hdrs.get("content-length") or ""):
            src.forward_body(hdrs, c, strict=False)
            return
    except ValueError:
        return                                    # the engine went away mid-answer
    while True:                                   # no length: until the engine closes
        try:
            d = src._more()
        except ValueError:
            return
        c.sendall(d)


OVERLAY_TAG = b'<script src="/__aihost/overlay.js" defer></script>'


def _add_overlay(body: bytes) -> bytes:
    """The overlay's script tag right before </head> (else </body>, else at the end)."""
    low = body.lower()
    for mark in (b"</head>", b"</body>"):
        i = low.find(mark)
        if i >= 0:
            return body[:i] + OVERLAY_TAG + body[i:]
    return body + OVERLAY_TAG


def _whole_response(up: socket.socket, cap: int):
    """ONE answer of the engine read whole: (status, head lines, headers, body (de-chunked), raw bytes,
    complete). complete is False when it is bigger than `cap` (raw then holds what was read so far, the
    rest still to come); None when no answer came."""
    src = _Src(up)
    raw = b""
    while True:
        buf = b""
        while b"\r\n\r\n" not in buf and len(buf) <= HEAD_MAX:
            try:
                d = src._more()
            except (ValueError, OSError):
                d = b""
            if not d:
                break
            buf += d
        if b"\r\n\r\n" not in buf:
            return None
        head, rest = buf.split(b"\r\n\r\n", 1)
        src.buf = rest
        raw += head + b"\r\n\r\n"
        hl = head.decode("latin-1").split("\r\n")
        parts = hl[0].split()
        code = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 200
        if 100 <= code < 200 and code != 101:
            continue
        break
    hdrs = {}
    for ln in hl[1:]:
        k, _, v = ln.partition(":")
        hdrs[k.strip().lower()] = v.strip()
    body = bytearray()
    try:
        n = _Src._length(hdrs, strict=False)
    except ValueError:
        n = None
    try:
        if code in (204, 304):
            pass
        elif n == "chunked":
            while True:
                line = src._line()
                raw += line
                size = line.split(b";")[0].strip()
                if not re.fullmatch(rb"[0-9A-Fa-f]{1,8}", size):
                    return code, hl, hdrs, bytes(body), raw, False
                k = int(size, 16)
                if k == 0:
                    for _ in range(65):
                        t = src._line()
                        raw += t
                        if t in (b"\r\n", b"\n"):
                            break
                    break
                if len(body) + k > cap:
                    return code, hl, hdrs, bytes(body), raw + src.buf, False
                chunk = src._exact(k)
                body += chunk
                end = src._line(16)
                raw += chunk + end
        elif isinstance(n, int) and "content-length" in hdrs:
            if n > cap:
                return code, hl, hdrs, b"", raw + src.buf, False
            body += src._exact(n)
            raw += bytes(body)
        else:
            while True:
                try:
                    d = src._more()
                except ValueError:
                    break
                body += d
                raw += d
                if len(body) > cap:
                    return code, hl, hdrs, bytes(body), raw, False
    except (ValueError, OSError):
        return code, hl, hdrs, bytes(body), raw, False
    return code, hl, hdrs, bytes(body), raw, True


def _queue_tag(item):
    """Who a ComfyUI queue item belongs to: the aihost_person tag this server set, or None (the
    owner's own, untagged)."""
    if isinstance(item, (list, tuple)) and len(item) > 3 and isinstance(item[3], dict):
        t = item[3].get("aihost_person")
        return t if isinstance(t, str) else None
    return None


def _hist_tag(entry):
    """The same for a /history entry ({"prompt": [number, id, prompt, extra_data, ...], ...})."""
    return _queue_tag(entry.get("prompt")) if isinstance(entry, dict) else None


class EngineProxy:
    """One listener in front of one engine: checks the token on a connection's first request,
    then pipes the connection raw to the engine."""

    def __init__(self, app: "HostServer", engine_port: int, proxy_port: int, target_host: str,
                 limiter: ConnLimiter | None = None, card_id: str | None = None):
        self.app, self.engine_port, self.target_host = app, int(engine_port), target_host
        # (not `limiter or ...`: an empty ConnLimiter is falsy - it has a length - and every proxy
        # would get a limiter of its own instead of the one ProxyManager shares among them)
        self.limiter = limiter if limiter is not None else ConnLimiter(PROXY_MAX_CONNS, PROXY_MAX_PER_IP)
        self.sock = _tcp_listener(app.listen, int(proxy_port))
        self.proxy_port = self.sock.getsockname()[1]
        self.closed = False
        # The card this door is for (the engine-start's device), and whether its engine has gone: a door
        # whose card still has a line stays open for it (docs/gpu-sharing.md 4.2) - its waiting pages and
        # /__aihost/* keep working, nothing is forwarded - until the engine is back (go_up) or the line
        # is empty.
        self.card_id = card_id
        self.down = False
        self.looked_at = None             # (monotonic) the last look at the agent's engines after a refusal
        self.lock = threading.Lock()
        self.conns: dict = {}             # key -> (client socket, engine socket, token sha)
        self.ws_ids: dict = {}            # other computers' open /ws clientIds -> (client id, opened, count)
        threading.Thread(target=self._accept_loop, daemon=True, name=f"proxy-{self.proxy_port}").start()

    def card(self):
        """The card this door serves: the line's own record of the engine's port while the engine is up,
        else the card it was opened for."""
        if not self.down:
            c = self.app.share.card_of_port(self.engine_port)
            if c is not None:
                return c
        return self.card_id

    def go_down(self) -> None:
        """The engine has gone, but the card's line hasn't: connections to the engine end, the door stays."""
        self.down = True
        with self.lock:
            conns = list(self.conns.values())
            self.conns.clear()
            self.ws_ids.clear()
        for c, up, _s in conns:
            _close(c, up)

    def go_up(self, engine_port: int) -> None:
        """The card's engine is back (maybe on another port): this door leads to it again."""
        self.engine_port = int(engine_port)
        self.down = False

    def _engine_gone_look(self) -> None:
        """Its engine refused a connection - a crash nobody has noticed yet, maybe: one look at the agent's
        engines (at most every ENGINE_LOOK_S per door, on the poke thread), so a dead engine's door goes
        down and the line can start it again for the turn on it (docs 8.13)."""
        now = time.monotonic()
        with self.lock:
            if self.closed or (self.looked_at is not None and now - self.looked_at < ENGINE_LOOK_S):
                return
            self.looked_at = now
        try:
            self.app.poked({})
        except Exception:  # noqa: BLE001 - a look never fails the request
            pass

    def _accept_loop(self) -> None:
        while not self.closed:
            try:
                c, addr = self.sock.accept()
            except socket.timeout:
                continue
            except OSError:
                if self.closed:
                    break
                time.sleep(0.2)
                continue
            rec = self.limiter.admit(c, str(addr[0]))
            if rec is None:                    # every connection is busy
                self.limiter.refuse(c, _raw_page(503, "Too many connections", MSG_BUSY))
                continue
            threading.Thread(target=self._serve, args=(c, addr, rec), daemon=True).start()

    def _serve(self, c: socket.socket, addr, rec: _Conn | None = None) -> None:
        up, key = None, None
        st = self.app.state

        def refuse(data: bytes) -> None:
            _send_and_close(c, data)           # FIN + drain: the caller gets the page, not a reset

        try:
            ip = str(addr[0])
            if not peer_allowed(ip):
                refuse(_raw_page(403, "Not available", MSG_PRIVATE))
                return
            # TLS from another computer (plain http only from this computer itself)
            got = _secure(self.app, c, ip, self.proxy_port, self.limiter)
            if got is None:
                return
            c = got
            # The head may take IDLE_TIMEOUT to start arriving (browsers open connections early),
            # then HEAD_DEADLINE to complete.
            c.settimeout(IDLE_TIMEOUT)
            buf, deadline = b"", None
            while b"\r\n\r\n" not in buf:
                if len(buf) > HEAD_MAX:
                    refuse(_raw_page(431, "Request too big", "The request was too big."))
                    return
                if deadline is not None:
                    left = deadline - time.monotonic()
                    if left <= 0:
                        return
                    c.settimeout(left)
                chunk = c.recv(65536)
                if not chunk:
                    return
                if deadline is None:
                    deadline = time.monotonic() + HEAD_DEADLINE
                buf += chunk
            head = buf.split(b"\r\n\r\n", 1)[0].decode("latin-1")
            lines = head.split("\r\n")
            parts = lines[0].split()
            if len(parts) != 3:
                refuse(_raw_page(400, "Bad request", "The request couldn't be understood."))
                return
            method, target = parts[0].upper(), parts[1]
            headers: dict = {}
            for ln in lines[1:]:
                k, sep, v = ln.partition(":")
                if not sep:
                    continue
                k, v = k.strip().lower(), v.strip()
                if k in headers and k == "cookie":
                    headers[k] = f"{headers[k]}; {v}"
                elif k in headers and k in ("connection", "upgrade", "content-encoding"):
                    headers[k] = f"{headers[k]}, {v}"     # (list headers: every line counts)
                else:
                    headers[k] = v
            u = urllib.parse.urlsplit(target)
            if u.path == "/__aihost_auth" and method == "GET":
                q = urllib.parse.parse_qs(u.query)
                tok = (q.get("token") or [""])[0]
                cl = st.find_client(tok)
                if cl is None:
                    refuse(_raw_page(401, "This pass isn't valid", "This computer isn't paired with the host any "
                                     "more. Pair it again from the AI Suite."))
                    return
                st.touch(cl["id"], ip)
                nxt = _safe_next((q.get("next") or ["/"])[0])
                # Over TLS from a browser: Secure, so it never sends the key in plain http (a typed http://
                # address). Not on this computer itself, nor for the AI Suite's own windows ("relay=1"):
                # they reach the door through the app's TLS relay as http://127.0.0.1, where some
                # browser engines refuse a Secure cookie (the key crosses the network inside TLS either way).
                relay = (q.get("relay") or [""])[0] == "1"
                secure = "; Secure" if isinstance(c, tlsconn.TLSConn) and not relay else ""
                refuse((f"HTTP/1.1 302 Found\r\nLocation: {nxt}\r\n"
                        f"Set-Cookie: aihost_token={tok}; HttpOnly; SameSite=Lax; Path=/{secure}\r\n"
                        "Cache-Control: no-store\r\nReferrer-Policy: no-referrer\r\nContent-Length: 0\r\n"
                        "Connection: close\r\n\r\n").encode("latin-1", "replace"))
                return
            tok, _via = _token_from_headers(headers)
            cl = st.find_client(tok) if tok else None
            if cl is None:
                refuse(_raw_page(401, "Open this from the AI Suite",
                                 "This image engine belongs to an AI host. Open it from the AI Suite on a "
                                 "computer that is paired with this host."))
                return
            st.touch(cl["id"], ip)
            # The owner's key: the connection is piped raw, exactly as it came. Any other computer:
            # one request per connection, each one seen (docs/gpu-sharing.md 4.2 - 4.4).
            guest = cl.get("role") != "admin"
            cid = cl["id"]
            cls = path = card = None
            if guest and target.startswith("//"):
                # (A target starting with "//" is read as a host name by some parsers and as a path by
                # others: the line can't judge it the way the engine would route it.)
                refuse(_raw_page(400, "Bad request", "The request couldn't be understood."))
                return
            if u.path.startswith("/__aihost/"):
                # The overlay, the share view and its buttons: answered here, never forwarded.
                if rec is not None and not self.limiter.mark_busy(rec):
                    return
                self._local(c, buf, lines, method, target, headers, cid, guest)
                return
            down = self.down
            if guest:
                if any(not ln or ln[0] in " \t" or ":" not in ln or re.search(r"[\x00\r\n]", ln) for ln in lines[1:]):
                    # (folded or broken header lines: the engine could read them differently from here)
                    refuse(_raw_page(400, "Bad request", "The request couldn't be understood."))
                    return
                path = _engine_path(target)
                cls = _classify(method, path, headers)
                card = self.card()
                # The line first (docs/gpu-sharing.md 4.3): allow | view (look, submits saved) | wait | refuse.
                # (A door whose card the line doesn't know lets nothing through on a guess: "wait".)
                dec = self.app.share.admit(cid, card, cls, engine=not down)
                if dec.kind == "refuse":
                    refuse(_raw_page(dec.status, dec.title or "Not available", dec.text) if cls == "html"
                           else _comfy_error(dec.status, "aihost_refused", dec.text) if cls == "submit"
                           else _raw_json(dec.status, {"error": dec.text}))
                    return
                if getattr(dec, "kept", False):
                    # ("Who can use my cards" keeps them out - Nobody right now, Only my VIPs: their place waits.
                    # Nothing of theirs reaches the engine, a look or a socket included, and their hold on it
                    # isn't renewed - an open tab of theirs doesn't keep the engine up meanwhile.)
                    refuse(self._waiting_page() if cls == "html" else
                           _comfy_error(400, "aihost_not_now", *self.app.share.not_now(cid, card))
                           if cls == "submit" else _raw_json(409, {"error": dec.text}))
                    return
                if down:
                    # (Its engine has gone - Gaming, a crash -, its line hasn't: wait here, nothing is forwarded.)
                    refuse(self._waiting_page() if cls == "html" else
                           _comfy_error(503, "aihost_not_now", MSG_CARD_ENGINE_DOWN, "Your picture wasn't run.")
                           if cls == "submit" else _raw_json(503, {"error": MSG_CARD_ENGINE_DOWN}))
                    return
                self.app.holds.touch(self.engine_port, cid)
                early = self._guest_local(cls, path, method, target, headers)
                if early is not None:
                    refuse(early)
                    return
                if dec.kind == "wait" and cls not in ("mutate", "read"):
                    refuse(self._waiting_page() if cls == "html" else
                           _comfy_error(400, "aihost_not_now", *(self.app.share.not_now(cid, card) if card is not None
                                                                 else (dec.text, "Your picture wasn't run.")))
                           if cls == "submit" else _raw_json(409, {"error": dec.text}))
                    return
            elif down:
                refuse(_raw_page(502, "The engine isn't running",
                                 "The image engine on this host isn't running any more. Start it again from "
                                 "the AI Suite."))
                return
            try:
                up = socket.create_connection((self.target_host, self.engine_port), timeout=10)
            except OSError:
                self._engine_gone_look()
                if guest and cls == "html":
                    refuse(self._waiting_page())   # (the card's engine is stopped: wait here, not a 502)
                    return
                if guest and card is not None and self.app.share.turns:
                    # (Its engine has just gone - a crash, the owner's Stop -, and the look above keeps the door for
                    # the line: the answer every later request gets, never a 502 page an app can't show and a guest
                    # can't act on.)
                    refuse(_comfy_error(503, "aihost_not_now", MSG_CARD_ENGINE_DOWN, "Your picture wasn't run.")
                           if cls == "submit" else _raw_json(503, {"error": MSG_CARD_ENGINE_DOWN}))
                    return
                refuse(_raw_page(502, "The engine isn't running",
                                 "The image engine on this host isn't running any more. Start it again from "
                                 "the AI Suite."))
                return
            if rec is not None and not self.limiter.mark_busy(rec):
                return                             # closed to make room just before: end it here
            # (piped from here on: never closed to make room)
            for s in (c, up):
                s.settimeout(None)
                _keepalive(s)
                try:
                    s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                except OSError:
                    pass
            key = object()
            with self.lock:
                if self.closed:
                    return
                self.conns[id(key)] = (c, up, cl["token_sha256"])
            if not guest:
                # (The owner's use through the door holds the engine too - an open connection, then
                # REF_TTL - so an engine the owner started through /v1/agent isn't let go of under it.)
                self.app.holds.touch(self.engine_port, cid)
                self.app.holds.conn_open(self.engine_port, cid)
                try:
                    up.sendall(buf)                   # the first request, exactly as it came
                    back = threading.Thread(target=_pump, args=(up, c), daemon=True)
                    back.start()
                    _pump(c, up)
                    back.join(120)                    # the engine closes once it sees the end
                finally:
                    self.app.holds.conn_close(self.engine_port, cid)
                return
            self.app.holds.conn_open(self.engine_port, cid)
            if card is not None:
                self.app.share.conn(cid, card, +1)
            try:
                self._guest(c, up, buf, lines, method, target, headers, cls, path, cid, card)
            finally:
                self.app.holds.conn_close(self.engine_port, cid)
                if card is not None:
                    self.app.share.conn(cid, card, -1)
        except OSError:
            pass
        except Exception:  # noqa: BLE001 - one bad connection must not take the proxy down
            st.log(f"engine proxy {self.proxy_port}: connection failed\n{traceback.format_exc()}")
        finally:
            if key is not None:
                with self.lock:
                    self.conns.pop(id(key), None)
            self.limiter.release(c)
            _close(c, up)

    # ------------------------------------------------------------------ guests
    def _guest_local(self, cls: str, path: str, method: str, target: str, headers: dict):
        """The answer to a request from another computer that the engine never sees, or None."""
        if cls == "blocked":
            return _raw_json(403, {"error": MSG_ADDONS})
        if cls == "assets":
            return _raw_json(403, {"error": MSG_ASSETS})
        if cls == "mutate" and path == "/free":
            return _raw_empty(200)                # nobody's models are unloaded from under them
        if cls == "userdata" and (path == "/users" or path.startswith("/users/")):
            return _raw_json(403, {"error": "Only the host's owner can add ComfyUI users on this host."})
        if cls == "userdata" and not (GUEST_COMFY_SETTINGS or self.app.share.setting("guest_comfy_settings")):
            if method == "DELETE":
                return _raw_empty(204)
            if re.match(r"/(?:v2/)?userdata/", path) and method in ("POST", "PUT", "PATCH"):
                # The answer ComfyUI gives to a save, but nothing is written on the host.
                u = urllib.parse.urlsplit(target)
                q = dict(urllib.parse.parse_qsl(u.query))
                parts = [p for p in u.path.split("/") if p]
                i = parts.index("userdata") if "userdata" in parts else len(parts) - 1
                rest = parts[i + 1:]
                pick = rest[2] if len(rest) >= 3 and rest[1] == "move" else (rest[0] if rest else "")
                name = urllib.parse.unquote(pick).replace("\\", "/")
                if q.get("full_info", "false").lower() == "true":
                    n = headers.get("content-length") or "0"
                    return _raw_json(200, {"path": name, "size": int(n) if n.isdigit() else 0,
                                           "modified": int(time.time() * 1000), "created": int(time.time() * 1000)})
                return _raw_json(200, name)
            return _raw_empty(200)               # settings: the host's own stay as they are
        return None

    def _guest(self, c, up, buf: bytes, lines: list, method: str, target: str, headers: dict, cls: str,
               path: str, cid: str, card=None) -> None:
        """Serve ONE request of another computer (the connection is closed after it)."""
        head_end = buf.index(b"\r\n\r\n") + 4
        src = _Src(c, buf[head_end:])
        names = [ln.partition(":")[0].strip().lower() for ln in lines[1:]]
        if names.count("content-length") > 1 or names.count("transfer-encoding") > 1:
            _send_and_close(c, _raw_json(400, {"error": "The request's length couldn't be read."}))
            return
        try:
            size = _Src._length(headers)          # (checked before anything reaches the engine)
        except ValueError:
            _send_and_close(c, _raw_json(400, {"error": "The request's length couldn't be read."}))
            return
        if cls == "ws":
            if size == "chunked" or size:
                # (A handshake never has a body; one would be read as WebSocket frames by the engine.)
                _send_and_close(c, _raw_json(400, {"error": "A WebSocket request can't have a body."}))
                return
            self._guest_ws(c, up, src, lines, method, target, path, cid, card)
            return
        c.settimeout(IDLE_TIMEOUT)
        if cls == "html" and not size:
            self._guest_html(c, up, lines)
            return
        if cls in ("submit", "mutate"):
            bad = _coding_problem(lines)
            if bad:
                _send_and_close(c, _comfy_error(415, "aihost_bad_request", MSG_CODING, bad))
                return
        if "100-continue" in (headers.get("expect") or "").lower():
            c.sendall(b"HTTP/1.1 100 Continue\r\n\r\n")    # (Expect isn't passed on)
        if cls in ("submit", "mutate"):
            try:
                body = src.body(headers, SUBMIT_MAX if cls == "submit" else MUTATE_MAX)
            except _TooBig:
                _send_and_close(c, _comfy_error(413, "aihost_too_big", "That request is too big for this host."))
                return
            except ValueError:
                _send_and_close(c, _comfy_error(400, "aihost_bad_request", "The request couldn't be read."))
                return
            try:
                obj = json.loads(body.decode("utf-8") or "null")
            except (UnicodeDecodeError, ValueError):
                obj = None
            turn = None
            if cls == "submit":
                new, queued = self._guest_prompt(obj, cid, card)
                if not isinstance(new, bytes):
                    # The line decides now (docs/gpu-sharing.md 4.4): run it, keep it for their turn, or not
                    # (jobs_per_person counts the holder's own waiting pictures too).
                    kind, a, b = (self.app.share.submit_begin(cid, card, queued) if card is not None
                                  else ("allow", None, True))
                    if kind == "refuse":
                        new = _comfy_error(400, "aihost_not_now", a, b)
                    elif kind == "too_many":
                        new = _comfy_error(400, "aihost_too_many", a)
                    elif kind == "save":
                        code, ans = self.app.share.save_picture(cid, card, new, queued)
                        new = _raw_json(200, ans) if code == 200 else _comfy_error(400, "aihost_too_many", ans)
                    else:
                        turn = a
                        if b:
                            new["number"] = self.app.guest_number(self.engine_port)
            else:
                new = self._guest_mutation(path, obj, cid, card)
            if isinstance(new, bytes) and new.startswith(b"HTTP/"):
                _send_and_close(c, new)          # answered here, the engine never saw it
                return
            data = json.dumps(new).encode("utf-8")   # (ASCII: every other character as \u escapes)
            # (Sent to the route that was judged - ComfyUI serves every route under /api - so the
            # engine can't read the address differently from this check; and as plain JSON with no
            # character set or coding of the caller's, so it can't read the body differently either.)
            try:
                up.sendall(_guest_head(lines, target="/api" + path,
                                       drop=("content-length", "transfer-encoding", "content-type", "content-encoding"),
                                       extra=("Content-Type: application/json", f"Content-Length: {len(data)}"))
                           + data)
                up.settimeout(OLLAMA_READ)
                _relay_response(up, c, method)
            finally:
                if turn is not None:
                    self.app.share.submit_end(card, turn, True)
            return
        else:
            chunked = "chunked" in (headers.get("transfer-encoding") or "").lower()
            up.sendall(_guest_head(lines, drop=("content-length",) if chunked else ()))
            try:
                src.forward_body(headers, up)
            except ValueError:
                return                            # a body that doesn't add up: nothing more is sent
        up.settimeout(OLLAMA_READ)
        _relay_response(up, c, method)

    def _sid_for(self, cid: str, want) -> str:
        """(Under self.lock) the /ws clientId another computer gets. Every one of its sockets lives in
        its own namespace, aihost-<client8>-...: an id it already has there (and no other computer
        has open) is kept; any other id X becomes aihost-<client8>-<sha256(client id, X)[:12]> - the
        same X always gives the same id, so a reconnect keeps it, and no computer can ever take the
        id of the owner's own windows (which connect to the engine directly) or of another computer;
        none at all gets a fresh one."""
        pre = f"aihost-{cid[:8]}-"
        want = want if isinstance(want, str) else ""
        if (want.startswith(pre) and re.fullmatch(r"[A-Za-z0-9_-]{1,64}", want)
                and want != f"aihost-watch-{self.engine_port}" and self.ws_ids.get(want, (None,))[0] in (None, cid)):
            return want
        if want:
            sid = pre + hashlib.sha256(f"{cid}\n{want}".encode("utf-8", "replace")).hexdigest()[:12]
            if self.ws_ids.get(sid, (None,))[0] in (None, cid):
                return sid
        return pre + secrets.token_hex(6)

    def _guest_ws(self, c, up, src, lines: list, method: str, target: str, path: str, cid: str, card=None) -> None:
        """ComfyUI's /ws for another computer (only GET /ws with Upgrade: websocket and Connection:
        upgrade gets here): a clientId in that computer's own namespace (_sid_for), the handshake
        alone is sent (to /ws exactly, nothing after it), and only when the engine answers 101 is
        the connection piped raw both ways for as long as it lasts. Any other answer is passed on
        as it is and the connection ends there."""
        u = urllib.parse.urlsplit(target)
        pairs = urllib.parse.parse_qsl(u.query, keep_blank_values=True)
        q = [(k, v) for k, v in pairs if k != "clientId"]
        want = dict(pairs).get("clientId") or ""
        with self.lock:
            sid = self._sid_for(cid, want)
            self.ws_ids[sid] = (cid, time.monotonic(), self.ws_ids.get(sid, (None, None, 0))[2] + 1)
        q.append(("clientId", sid))
        target = urllib.parse.urlunsplit(("", "", "/ws", urllib.parse.urlencode(q), ""))
        head = _guest_head(lines, target=target, drop=("content-length", "transfer-encoding"),
                           extra=("Upgrade: websocket",), connection="Upgrade")
        counted = False
        try:
            up.settimeout(WS_HANDSHAKE)
            up.sendall(head)
            ans = b""
            while b"\r\n\r\n" not in ans and len(ans) <= HEAD_MAX:
                d = up.recv(65536)
                if not d:
                    break
                ans += d
            status = ans.split(b"\r\n", 1)[0].split()
            if b"\r\n\r\n" not in ans or len(status) < 2 or status[1] != b"101":
                # No WebSocket after all: that one answer, then the end of the connection.
                up.settimeout(OLLAMA_READ)
                _relay_response(up, c, "GET", ans)
                return
            c.settimeout(None)
            up.settimeout(None)
            c.sendall(ans)                        # the 101 (and any frames already behind it)
            if src.buf:
                up.sendall(src.buf)               # (frames the caller sent right behind its handshake)
                src.buf = b""
            if card is not None:
                counted = True                    # (its window is here: saved pictures go to this socket)
                self.app.share.conn(cid, card, +1, ws=True)
            back = threading.Thread(target=_pump, args=(up, c), daemon=True)
            back.start()
            _pump(c, up)
            back.join(120)
        finally:
            if counted:
                self.app.share.conn(cid, card, -1, ws=True)
            with self.lock:
                rec = self.ws_ids.get(sid)
                if rec is not None and rec[0] == cid:
                    if rec[2] > 1:
                        self.ws_ids[sid] = (rec[0], rec[1], rec[2] - 1)
                    else:
                        del self.ws_ids[sid]

    def ws_of(self, cid: str) -> list:
        """That computer's open WebSocket clientIds on this engine, newest first."""
        with self.lock:
            return [k for k, v in sorted(self.ws_ids.items(), key=lambda kv: -kv[1][1]) if v[0] == cid]

    TOO_BIG = "too big"                   # _engine_call's status for an answer over ENGINE_READ_MAX

    def _engine_call(self, method: str, path: str, obj=None):
        """One request of this server's own to the engine: (status, parsed JSON or None), or
        (None, None) when it didn't answer, or (TOO_BIG, None) when its answer was more than
        ENGINE_READ_MAX."""
        conn = http.client.HTTPConnection(self.target_host, self.engine_port, timeout=ENGINE_IO)
        try:
            body = None if obj is None else json.dumps(obj).encode("utf-8")
            conn.request(method, path, body=body, headers={"User-Agent": APP, "Content-Type": "application/json"}
                         if body is not None else {"User-Agent": APP})
            r = conn.getresponse()
            raw_ = r.read(ENGINE_READ_MAX + 1)
            if len(raw_) > ENGINE_READ_MAX:
                return self.TOO_BIG, None
            try:
                return r.status, json.loads(raw_.decode("utf-8")) if raw_ else None
            except (UnicodeDecodeError, ValueError):
                return r.status, None
        except (OSError, http.client.HTTPException):
            return None, None
        finally:
            conn.close()

    def _queue(self):
        """(running items, pending items) from one GET /queue, or None."""
        s, q = self._engine_call("GET", "/queue")
        if s != 200 or not isinstance(q, dict):
            return None
        run = [i for i in q.get("queue_running") or [] if isinstance(i, list) and len(i) > 1]
        pend = [i for i in q.get("queue_pending") or [] if isinstance(i, list) and len(i) > 1]
        return run, pend

    def _history_mine(self, cid: str):
        """The ids of that computer's finished pictures in ComfyUI's history, or None when the
        engine didn't answer. One GET /history; when that is too big to read (finished pictures carry
        their whole workflow), the history is read in pages (?max_items=N&offset=I, ComfyUI's own
        paging), a page that is still too big in smaller ones; a single entry too big to read is
        passed over."""
        s, hist = self._engine_call("GET", "/history")
        if s == 200 and isinstance(hist, dict):
            return [k for k, v in hist.items() if isinstance(v, dict) and _hist_tag(v) == cid]
        if s != self.TOO_BIG:
            return None
        mine, offset, size, skipped, seen = [], 0, HISTORY_PAGE, 0, set()
        for _ in range(20000):                    # (ComfyUI keeps at most 10000 finished pictures)
            s, page = self._engine_call("GET", f"/history?max_items={size}&offset={offset}")
            if s == self.TOO_BIG:
                if size > 1:
                    size = max(1, size // 4)
                    continue
                skipped += 1
                if skipped > 8:
                    return None                   # (an engine that doesn't page its history)
                offset += 1                       # (one finished picture bigger than ENGINE_READ_MAX)
                continue
            if s != 200 or not isinstance(page, dict) or len(page) > size:
                return None
            if not page:
                break
            new = [k for k in page if k not in seen]
            if not new:
                # (An engine that honours max_items but not offset sends the same page again: what
                # was found is all there is to find.)
                return mine
            seen.update(new)
            mine += [k for k, v in page.items() if isinstance(v, dict) and _hist_tag(v) == cid and k not in mine]
            offset += len(page)
            size, skipped = HISTORY_PAGE, 0
        return mine

    def _guest_prompt(self, obj, cid: str, card=None):
        """POST /prompt of another computer, cleaned (docs/gpu-sharing.md 4.4): (the body to send - its
        number is set by the caller - and how many of that computer's pictures are queued), or (a whole
        answer (bytes) when it can't go to the engine, 0)."""
        if not isinstance(obj, dict):
            return _comfy_error(400, "aihost_bad_request", "The picture request couldn't be read."), 0
        obj = dict(obj)
        obj.pop("number", None)                   # (the host numbers other computers' pictures)
        obj.pop("front", None)
        pid = obj.get("prompt_id")
        q = self._queue()
        queued = sum(1 for i in q[1] if _queue_tag(i) == cid) if q is not None else 0
        saved = self.app.share.saved_ids(cid, card) if card is not None else set()
        # (A queue too big to read - the owner's many queued pictures - doesn't refuse the picture: its
        # id is then a fresh one, which no queued or finished picture can have.)
        keep = q is not None and _canonical_uuid(pid) and pid not in {str(i[1]) for i in q[0] + q[1]} \
            and pid not in saved
        if keep:
            s, h = self._engine_call("GET", "/history/" + pid)
            ent = h.get(pid) if s == 200 and isinstance(h, dict) else None
            if s != 200 or (ent is not None and _hist_tag(ent) != cid):
                keep = False                      # someone else's finished picture has that id
        if not keep:
            obj["prompt_id"] = str(uuid.uuid4())
        # client_id: one of this computer's own sockets. An id X it names means its socket opened with
        # clientId=X (the same mapping as _guest_ws), so it can never name another computer's or the
        # owner's window; with no socket of that id, its newest socket; with none, X as it maps (its
        # socket may open later).
        own = self.ws_of(cid)
        want = obj.get("client_id")
        with self.lock:
            mapped = self._sid_for(cid, want) if isinstance(want, str) and want else None
        if mapped is not None and mapped in own:
            obj["client_id"] = mapped
        elif own:
            obj["client_id"] = own[0]
        elif mapped is not None:
            obj["client_id"] = mapped             # not connected yet: where its socket will be
        else:
            obj.pop("client_id", None)
        extra = obj.get("extra_data")
        extra = dict(extra) if isinstance(extra, dict) else {}
        extra.pop("client_id", None)              # (ComfyUI sets it from client_id)
        extra["aihost_person"] = cid
        obj["extra_data"] = extra
        return obj, queued

    def _guest_mutation(self, path: str, obj, cid: str, card=None):
        """POST /interrupt, /queue, /history, /jobs/<id>/cancel, /jobs/cancel of another computer,
        narrowed to its own jobs (docs/gpu-sharing.md 4.3): the body to send, or a whole answer. A
        queue clear / delete (or a cancel) of its saved pictures takes them off the saved list."""
        obj = obj if isinstance(obj, dict) else {}
        dropped = 0
        if card is not None and path in ("/queue", "/jobs/cancel") or (card is not None and path.startswith("/jobs/")):
            if path == "/queue" and obj.get("clear"):
                dropped = self.app.share.drop_saved(cid, card)
            else:
                ids = obj.get("delete") if path == "/queue" else (
                    obj.get("job_ids") if path == "/jobs/cancel" else [path.split("/")[2]])
                if isinstance(ids, list):
                    dropped = self.app.share.drop_saved(cid, card, {i for i in ids if isinstance(i, str)})
        if path == "/history":
            mine = self._history_mine(cid)
            if mine is None:
                return _raw_json(503, {"error": MSG_ENGINE_GONE})
            dels = list(mine) if obj.get("clear") else []
            if isinstance(obj.get("delete"), list):
                dels += [i for i in obj["delete"] if isinstance(i, str) and i in mine and i not in dels]
            return {"delete": dels} if dels else _raw_empty(200)
        q = self._queue()
        if q is None:
            return _raw_json(503, {"error": MSG_ENGINE_GONE})
        run = [str(i[1]) for i in q[0] if _queue_tag(i) == cid]
        pend = [str(i[1]) for i in q[1] if _queue_tag(i) == cid]
        if path == "/interrupt":
            want = obj.get("prompt_id")
            pick = (want if want in run else None) if want else (run[0] if run else None)
            # (Nothing of anyone else's is ever stopped: a global interrupt stops only its own.)
            return {"prompt_id": pick} if pick else _raw_empty(200)
        if path == "/queue":
            dels = list(pend) if obj.get("clear") else []
            if isinstance(obj.get("delete"), list):
                dels += [i for i in obj["delete"] if isinstance(i, str) and i in pend and i not in dels]
            return {"delete": dels} if dels else _raw_empty(200)
        if path == "/jobs/cancel":
            ids = [i for i in obj.get("job_ids") or [] if isinstance(i, str) and (i in run or i in pend)] \
                if isinstance(obj.get("job_ids"), list) else []
            return {"job_ids": ids} if ids else _raw_json(200, {"cancelled": bool(dropped)})
        m = re.fullmatch(r"/jobs/([^/]+)/cancel", path)
        if m:
            return obj if (m.group(1) in run or m.group(1) in pend) else _raw_json(200, {"cancelled": bool(dropped)})
        return _raw_empty(200)

    # ------------------------------------------------------------------ the door's own pages (share)
    def _local(self, c, buf: bytes, lines: list, method: str, target: str, headers: dict, cid: str,
               guest: bool) -> None:
        """/__aihost/overlay.js, /__aihost/state (long-poll), /__aihost/act (header X-AIHost: 1)."""
        u = urllib.parse.urlsplit(target)
        path = u.path
        sh = self.app.share
        card = self.card()
        if path == "/__aihost/overlay.js" and method in ("GET", "HEAD"):
            try:
                with open(os.path.join(UI_DIR, "overlay.js"), "rb") as f:
                    data = f.read()
            except OSError:
                _send_and_close(c, _raw_json(404, {"error": "The overlay is missing from this host's install."}))
                return
            head = ("HTTP/1.1 200 OK\r\nContent-Type: application/javascript; charset=utf-8\r\n"
                    f"Content-Length: {len(data)}\r\nCache-Control: no-store\r\nX-Content-Type-Options: nosniff\r\n"
                    "Connection: close\r\n\r\n").encode("latin-1")
            _send_and_close(c, head + (b"" if method == "HEAD" else data))
            return
        if path == "/__aihost/state" and method == "GET":
            q = dict(urllib.parse.parse_qsl(u.query))
            c.settimeout(IDLE_TIMEOUT)
            n = self.app.poll_begin()             # (the way out waits a moment for it: the closing notice)
            try:
                view = sh.state(cid, q.get("since"), q.get("wait") or 0, owner=not guest, this_card=card)
                _send_and_close(c, _raw_json(200, view))
            finally:
                self.app.poll_end(n)
            return
        if path == "/__aihost/act" and method == "POST":
            if (headers.get("x-aihost") or "").strip() != "1":
                _send_and_close(c, _raw_json(403, {"ok": False, "error": "That request came from another web page, "
                                                                          "so it was refused."}))
                return
            head_end = buf.index(b"\r\n\r\n") + 4
            try:
                body = _Src(c, buf[head_end:]).body(headers, JSON_MAX)
                obj = json.loads(body.decode("utf-8") or "null")
            except (_TooBig, ValueError, UnicodeDecodeError, OSError):
                obj = None
            if not isinstance(obj, dict):
                _send_and_close(c, _raw_json(400, {"ok": False, "error": 'Send {"action": "leave" | "done" | '
                                                                          '"let_next_go" | "check_again" | "rejoin"}.'}))
                return
            if card is None or (sh.turns and card not in sh.cards):
                _send_and_close(c, _raw_json(200, {"ok": False, "error": "This card isn't shared right now."}))
                return
            _send_and_close(c, _raw_json(200, sh.act(cid, card, obj.get("action"))))
            return
        _send_and_close(c, _raw_json(404, {"error": "Not found."}))

    def _waiting_page(self) -> bytes:
        """host_ui/waiting.html (no-store): for someone who may not look at the card yet. A small page
        of its own when the file is missing."""
        try:
            with open(os.path.join(UI_DIR, "waiting.html"), "rb") as f:
                data = f.read()
        except OSError:
            data = _PAGE.replace("{title}", "Waiting for your turn").replace(
                "{text}", "It isn't your turn on this card yet. This page checks again by itself.").replace(
                "<head>", "<head><meta http-equiv=\"refresh\" content=\"15\">").encode("utf-8")
        head = ("HTTP/1.1 200 OK\r\nContent-Type: text/html; charset=utf-8\r\n"
                f"Content-Length: {len(data)}\r\nCache-Control: no-store\r\nX-Content-Type-Options: nosniff\r\n"
                "Connection: close\r\n\r\n").encode("latin-1")
        return head + data

    def _guest_html(self, c, up, lines: list) -> None:
        """ComfyUI's page for another computer, with the overlay's script added before </head> (else
        </body>): read whole (it is small), Content-Length fixed. Anything else - another type, a
        compressed or very big answer - is passed on as it came."""
        up.sendall(_guest_head(lines, drop=("accept-encoding", "if-none-match", "if-modified-since", "range",
                                            "if-range", "content-length", "transfer-encoding")))
        up.settimeout(OLLAMA_READ)
        got = _whole_response(up, HTML_MAX)
        if got is None:
            return
        code, hl, hdrs, body, raw, complete = got
        if not complete:
            c.sendall(raw)                        # (too big to read whole: as it came, then the rest)
            _pump(up, c)
            return
        ctype = (hdrs.get("content-type") or "").lower()
        if code == 200 and "text/html" in ctype and not (hdrs.get("content-encoding") or "").strip():
            body = _add_overlay(body)
        keep = [hl[0]] + [ln for ln in hl[1:] if ln.partition(":")[0].strip().lower() not in (
            "connection", "keep-alive", "proxy-connection", "content-length", "transfer-encoding")]
        keep += [f"Content-Length: {len(body)}", "Connection: close"]
        c.sendall(("\r\n".join(keep) + "\r\n\r\n").encode("latin-1", "replace") + body)

    def drop_guests(self) -> None:
        """Every connection on this door except the owner's key ends now (Gaming)."""
        own = None
        with self.app.state.lock:
            me = next((x for x in self.app.state.clients if x["id"] == HOST_CLIENT_ID), None)
            own = me.get("token_sha256") if me else None
        with self.lock:
            hit = [(c, up) for c, up, s in self.conns.values() if s != own]
        for c, up in hit:
            _close(c, up)

    def drop_token(self, sha: str) -> None:
        with self.lock:
            hit = [(c, up) for c, up, s in self.conns.values() if s == sha]
        for c, up in hit:
            _close(c, up)

    def close(self) -> None:
        self.closed = True
        _close(self.sock)
        with self.lock:
            conns = list(self.conns.values())
            self.conns.clear()
        for c, up, _s in conns:
            _close(c, up)


class ProxyManager:
    """The engine proxies (doors): one per running image engine this server holds (`by_engine`), plus
    doors kept open for a card's line after its engine went away (`kept`, by card; docs 4.2: "the proxy
    for a card stays open while tickets exist for it"). A kept door forwards nothing; when the card's
    engine starts again it leads there (ensure(card=...)), when the line is empty it closes."""

    def __init__(self, app: "HostServer"):
        self.app, self.lock, self.by_engine = app, threading.Lock(), {}
        self.kept: dict = {}                  # card id -> EngineProxy (down)
        self.limiter = ConnLimiter(PROXY_MAX_CONNS, PROXY_MAX_PER_IP)    # shared by every engine proxy

    def ensure(self, engine_port: int, proxy_port: int | None = None, card: str | None = None) -> int:
        """The proxy port for that engine, opening the proxy if needed (OSError if it can't). With the
        engine's card: a door kept open for that card's line leads to this engine now (same door port,
        so the waiting pages already open on it carry on)."""
        engine_port = int(engine_port)
        with self.lock:
            p = self.by_engine.get(engine_port)
            if p is not None and not p.closed:
                if card and not p.card_id:
                    p.card_id = str(card)
                return p.proxy_port
            k = self.kept.pop(str(card), None) if card else None
            if k is not None and not k.closed:
                k.go_up(engine_port)
                self.by_engine[engine_port] = k
                return k.proxy_port
            if proxy_port is None:
                proxy_port = engine_port + int(self.app.state.settings()["proxy_offset"])
            if not 0 <= int(proxy_port) <= 65535:
                raise OSError("port out of range")
            p = EngineProxy(self.app, engine_port, int(proxy_port), self.app.engine_target(), self.limiter,
                            card_id=str(card) if card else None)
            self.by_engine[engine_port] = p
            return p.proxy_port

    def keep_open(self, card_id, engine_port: int, proxy_port: int):
        """(Start-up, a line restored after a restart) a door for that card's line before any engine runs: on the
        port it had (the pages still open on it carry on), kept - forwarding nothing - until the card's engine
        starts (ensure(card=...) leads it there) or its line is empty (drop_kept). Its port, or None: the card
        already has a door, its line is gone, or the port can't be had (logged)."""
        card_id = str(card_id)
        with self.lock:
            if card_id in self.kept or any(p.card_id == card_id and not p.closed for p in self.by_engine.values()):
                return None
        try:
            p = EngineProxy(self.app, int(engine_port), int(proxy_port), self.app.engine_target(), self.limiter,
                            card_id=card_id)
        except OSError as e:
            self.app.state.log(f"door {proxy_port} for {card_id}'s restored line couldn't open: {e}")
            return None
        p.go_down()
        if not self.app.share.keep_door(card_id):
            p.close()                             # (its line emptied meanwhile)
            return None
        with self.lock:
            if card_id in self.kept:
                other = True
            else:
                other = False
                self.kept[card_id] = p
        if other:
            p.close()
            return None
        return p.proxy_port

    def port_for(self, engine_port: int):
        with self.lock:
            p = self.by_engine.get(int(engine_port))
            return p.proxy_port if p is not None and not p.closed else None

    def kept_port(self, card_id):
        """The door kept open for that card's line while its engine is away, or None."""
        with self.lock:
            p = self.kept.get(str(card_id))
            return p.proxy_port if p is not None and not p.closed else None

    def ports(self) -> dict:
        with self.lock:
            return {e: p.proxy_port for e, p in self.by_engine.items() if not p.closed}

    def get(self, engine_port):
        with self.lock:
            p = self.by_engine.get(_int(engine_port))
            return p if p is not None and not p.closed else None

    def close(self, engine_port: int) -> None:
        """That engine has gone (or isn't this server's any more): its door closes - unless its card still
        has a line, then the door stays open for it, forwarding nothing."""
        with self.lock:
            p = self.by_engine.pop(int(engine_port), None)
        if p is None:
            return
        card = p.card_id
        keep = bool(card) and not p.closed and self.app.share.keep_door(card)
        if keep:
            p.go_down()
            with self.lock:
                old = self.kept.get(card)
                self.kept[card] = p
            if old is not None and old is not p:
                old.close()
        else:
            p.close()
        self.app._door_closed(int(engine_port))
        if keep and not self.app.share.keep_door(card):
            self.drop_kept(card)              # (the line emptied as it was being kept)

    def drop_kept(self, card_id) -> None:
        """Nobody is in that card's line any more: a door kept open for it closes."""
        with self.lock:
            p = self.kept.get(str(card_id))
            if p is None or not p.down:
                return
            del self.kept[str(card_id)]
        p.close()

    def close_all(self) -> None:
        with self.lock:
            ps = list(self.by_engine.items())
            ks = list(self.kept.values())
            self.by_engine.clear()
            self.kept.clear()
        for e, p in ps:
            p.close()
            self.app._door_closed(e)
        for p in ks:
            p.close()
        self.limiter.close_all()          # connections still sending their first request, too

    def drop_token(self, sha: str) -> None:
        with self.lock:
            ps = list(self.by_engine.values()) + list(self.kept.values())
        for p in ps:
            p.drop_token(sha)


# ============================================================================ discovery
class Discovery:
    """Answers "AIHOST-DISCOVER 1" datagrams from private networks with the hello JSON."""

    def __init__(self, app: "HostServer", port: int):
        self.app, self.closed = app, False
        bind = "127.0.0.1" if _is_loopback(app.listen) else "0.0.0.0"     # broadcasts are IPv4
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            _bind_socket(self.sock, bind, port)
            self.sock.settimeout(1.0)
        except OSError:
            self.sock.close()
            raise
        self.port = self.sock.getsockname()[1]
        threading.Thread(target=self._loop, daemon=True, name="discovery").start()

    def _loop(self) -> None:
        while not self.closed:
            try:
                data, addr = self.sock.recvfrom(2048)
            except socket.timeout:
                continue
            except OSError:          # Windows reports an earlier reply's "port unreachable" here
                if self.closed:
                    break
                time.sleep(0.05)
                continue
            if data.strip() != DISCOVER_MSG or not peer_allowed(addr[0]):
                continue
            try:
                self.sock.sendto(json.dumps(self.app.hello()).encode("utf-8"), addr)
            except OSError:
                pass

    def close(self) -> None:
        self.closed = True
        try:
            self.sock.close()
        except OSError:
            pass


# ================================================================================ HTTP
class _Abort(Exception):
    """The response has been sent; stop handling this request."""


class _HTTPServer(http.server.ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = False           # _bind_socket decides (never shared ports on Windows)
    request_queue_size = 64

    def __init__(self, addr, handler, app: "HostServer"):
        self.address_family = socket.AF_INET6 if ":" in addr[0] else socket.AF_INET
        self.app = app
        self.conns = ConnLimiter(HTTP_MAX_CONNS, HTTP_MAX_PER_IP)
        super().__init__(addr, handler)

    def server_bind(self):
        _bind_socket(self.socket, self.server_address[0], self.server_address[1])
        self.server_address = self.socket.getsockname()
        # (HTTPServer.server_bind would look the name up in DNS, which can stall for seconds.)
        self.server_name, self.server_port = str(self.server_address[0]), self.server_address[1]

    def process_request(self, request, client_address):
        """Runs on the accept loop: admit the connection (or refuse it at once) and serve it on
        its own thread."""
        if self.conns.admit(request, str(client_address[0])) is None:
            self.conns.refuse(request, _raw_json(503, {"error": MSG_BUSY}))
            return
        threading.Thread(target=self.process_request_thread, args=(request, client_address), daemon=True,
                         name="http-conn (process_request)").start()

    def process_request_thread(self, request, client_address):
        conn = request
        try:
            if peer_allowed(client_address[0]):
                # TLS from another computer (plain http only from this computer itself)
                conn = _secure(self.app, request, str(client_address[0]), self.server_address[1], self.conns)
                if conn is not None:
                    self.finish_request(conn, client_address)
            else:                                     # answered here, off the accept loop
                request.settimeout(2)
                request.sendall(_raw_json(403, {"error": MSG_PRIVATE}))
        except Exception:  # noqa: BLE001
            self.handle_error(request, client_address)
        finally:
            c = conn if conn is not None else request
            # Still counted while it lingers (up to LINGER), as the first to go when room is needed.
            rec = self.conns.get(c)
            if rec is not None:
                rec.closing()
            self.shutdown_request(c)
            self.conns.release(c)

    def shutdown_request(self, request):
        _linger_close(request)                         # FIN, then drop what's still coming: no reset

    def handle_error(self, request, client_address):
        exc = sys.exc_info()[1]
        if not isinstance(exc, OSError):              # resets, time-outs, a connection closed by stop()
            self.app.state.log("http: unhandled error\n" + traceback.format_exc())


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = f"ai-host/{HOST_VERSION}"
    sys_version = ""
    timeout = IDLE_TIMEOUT                # an idle keep-alive connection is closed after this

    @property
    def app(self) -> "HostServer":
        return self.server.app

    # ------------------------------------------------------------------ plumbing
    def setup(self):
        super().setup()
        self.conn = self.server.conns.get(self.request) or _Conn(self.request, str(self.client_address[0]))
        # Read through _ConnReader (head deadline) instead of a plain socket file. The socket file
        # made by StreamRequestHandler is closed so it holds no reference: a close() from another
        # thread (stop, or making room) then really ends a blocked read.
        old, self.rfile = self.rfile, io.BufferedReader(_ConnReader(self.connection, self.conn), 65536)
        old.close()

    def handle_one_request(self):
        self.conn.waiting()
        super().handle_one_request()

    def parse_request(self):
        ok = super().parse_request()
        if ok and self.request_version == "HTTP/0.9":
            self.send_error(400)              # no HTTP/0.9 here (it would get answers without a status line)
            return False
        return ok

    def log_message(self, fmt, *args):    # no per-request log (the page would flood it)
        pass

    def log_error(self, fmt, *args):
        pass

    _ERRORS = {400: "The request couldn't be understood.", 408: "The request took too long to arrive.",
               414: "The address is too long.", 431: "The request's headers are too big.",
               501: "That kind of request isn't supported.", 505: "That HTTP version isn't supported."}

    def send_error(self, code, message=None, explain=None):
        """http.server's own errors (bad request line, headers too big, unknown method): plain
        JSON with a proper status line, never the raw request echoed back."""
        self.close_connection = True
        if getattr(self, "request_version", "HTTP/0.9") == "HTTP/0.9":
            self.request_version = "HTTP/1.0"     # so the status line and headers are written
        try:
            self._json(code, {"error": self._ERRORS.get(code, "The request couldn't be understood.")})
        except Exception:  # noqa: BLE001
            pass

    def _has_body(self) -> bool:
        h = getattr(self, "headers", None)       # not there when the request line itself was bad
        if h is None:
            return False
        te = (h.get("Transfer-Encoding") or "").lower()
        return "chunked" in te or (h.get("Content-Length") or "0").strip() not in ("", "0")

    def _send_head(self, code: int, ctype: str, length: int | None, extra: dict | None = None) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        if length is not None:
            self.send_header("Content-Length", str(length))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        if not getattr(self, "_body_read", True) and self._has_body():
            self.close_connection = True      # the body we didn't read would be taken for the next request
        if self.close_connection:
            self.send_header("Connection", "close")
        self.end_headers()

    def _json(self, code: int, obj, extra: dict | None = None) -> None:
        body = json.dumps(obj).encode("utf-8")
        self._send_head(code, "application/json; charset=utf-8", len(body), extra)
        if self.command != "HEAD":
            self.wfile.write(body)

    def _fail(self, code: int, msg: str):
        self._json(code, {"error": msg})
        raise _Abort()

    def _read_exact(self, n: int) -> bytes:
        """n bytes of body (fewer if the caller went away). Read a step at a time, so a large
        Content-Length that never arrives costs no memory up front."""
        out = bytearray()
        while len(out) < n:
            data = self.rfile.read(min(READ_STEP, n - len(out)))
            if not data:
                break
            out += data
        return bytes(out)

    def _read_body(self, limit: int) -> bytes:
        te = (self.headers.get("Transfer-Encoding") or "").lower()
        if "chunked" in te:
            out, wire = bytearray(), 0
            bad = "The request body couldn't be read."
            while True:
                line = self.rfile.readline(1024)
                size = line.split(b";")[0].strip()
                # Hex digits only: int() would also take "-1" (and read(-1) reads to the end of the
                # connection, ignoring every limit), "+5", "0x5" or "1_0".
                if not line.endswith(b"\n") or not re.fullmatch(rb"[0-9A-Fa-f]{1,8}", size):
                    self.close_connection = True
                    self._fail(400, bad)
                n = int(size, 16)
                wire += len(line)
                if n == 0:
                    for _ in range(65):           # trailers, then the empty line
                        t = self.rfile.readline(1024)
                        if t in (b"\r\n", b"\n"):
                            break
                        if not t:
                            self.close_connection = True
                            raise _Abort()        # the caller went away
                        if not t.endswith(b"\n"):
                            break                 # (a 1 KB trailer line: refused below)
                    if t not in (b"\r\n", b"\n"):
                        self.close_connection = True
                        self._fail(400, bad)
                    break
                if len(out) + n > limit or wire > limit + 65536:   # (wire: a flood of tiny chunks)
                    self.close_connection = True
                    self._fail(413, "That request is too big.")
                data = self._read_exact(n)
                if len(data) != n:
                    self.close_connection = True
                    raise _Abort()                # the caller went away mid-request
                out += data
                if self.rfile.readline(16) not in (b"\r\n", b"\n"):
                    self.close_connection = True
                    self._fail(400, bad)
                wire += n + 2
            self._body_read = True
            return bytes(out)
        lens = {v.strip() for v in (self.headers.get_all("Content-Length") or [])}
        val = lens.pop() if len(lens) == 1 else ("" if not lens else "x")
        n = int(val) if re.fullmatch(r"[0-9]{1,18}", val) else (0 if val == "" else -1)
        if n < 0:
            self.close_connection = True
            self._fail(400, "The request's Content-Length isn't valid.")
        if n > limit:
            self._fail(413, "That request is too big.")
        data = self._read_exact(n) if n else b""
        self._body_read = True
        if len(data) != n:
            self.close_connection = True
            raise _Abort()                    # the caller went away mid-request
        return data

    def _read_json(self, limit: int = JSON_MAX):
        raw = self._read_body(limit)
        try:
            return json.loads(raw.decode("utf-8") or "null")
        except (UnicodeDecodeError, ValueError):
            self._fail(400, "The request wasn't valid JSON.")

    def _peer(self) -> str:
        return str(self.client_address[0])

    def _same_origin(self) -> bool:
        origin = self.headers.get("Origin")
        if not origin:
            return True
        try:
            o = urllib.parse.urlsplit(origin)
        except ValueError:
            return False
        return (o.netloc or "").lower() == (self.headers.get("Host") or "").lower()

    def _client(self, admin: bool = False) -> dict:
        token, via = None, None
        auth = self.headers.get("Authorization") or ""
        if auth[:7].lower() == "bearer ":
            token, via = auth[7:].strip(), "bearer"
        else:
            token, via = _token_from_headers({"cookie": "; ".join(self.headers.get_all("Cookie") or [])})
        c = self.app.state.find_client(token) if token else None
        if c is None:
            self._fail(401, MSG_AUTH)
        if via == "cookie" and self.command not in ("GET", "HEAD") and not self._same_origin():
            self._fail(403, "That request came from another web page, so it was refused.")
        if admin and c["role"] != "admin":
            self._fail(403, MSG_OWNER)
        # A paired computer's request: never closed to make room, and slow readers (a long /ollama
        # answer) get the normal time-out again. (If it was chosen to make room a moment ago, it
        # is closed already: stop here.)
        if not self.server.conns.mark_busy(self.conn):
            self.close_connection = True
            raise _Abort()
        try:
            self.connection.settimeout(IDLE_TIMEOUT)
        except OSError:
            pass
        self.app.state.touch(c["id"], self._peer())
        return c

    # -------------------------------------------------------------------- routes
    def do_GET(self):
        self._route()

    def do_POST(self):
        self._route()

    def do_PUT(self):
        self._route()

    def do_DELETE(self):
        self._route()

    def do_HEAD(self):
        self._route()

    def do_OPTIONS(self):
        self._body_read = False
        self._json(405, {"error": "Not available."})

    def _host_ok(self) -> bool:
        """DNS-rebinding guard: the request must be addressed to this host by an IP address,
        localhost, a .local name, this computer's name or the host's name. (No Host header at
        all is fine: browsers always send one, so it is a program, not a web page.)"""
        hosts = self.headers.get_all("Host") or []
        if not hosts:
            return True
        return len(hosts) == 1 and self.app.host_header_ok(hosts[0])

    def _route(self) -> None:
        self._body_read = False
        # Until the caller shows a valid key (_client) this request may be closed to make room, and
        # an answer it won't read stalls a write for HEAD_DEADLINE at most.
        self.conn.anon()
        try:
            self.connection.settimeout(HEAD_DEADLINE)
        except OSError:
            pass
        try:
            if not self._host_ok():
                self._fail(421, MSG_HOST)
            self._dispatch()
        except _Abort:
            pass
        except (ConnectionError, socket.timeout):
            self.close_connection = True
        except OSError:
            self.close_connection = True
            if self.app.stop_requested.is_set() or self.conn.gone:
                return                            # stop() (or making room) closed this connection mid-request
            self.app.state.log(f"request failed: {self.command} {self.path.split('?')[0]}\n{traceback.format_exc()}")
            try:
                self._json(500, {"error": "Something unexpected went wrong on the host. Details are in "
                                          f"{self.app.state.log.path}."})
            except Exception:  # noqa: BLE001
                pass
        except Exception:  # noqa: BLE001 - never a traceback to the caller
            self.close_connection = True
            if self.conn.gone:
                return
            self.app.state.log(f"request failed: {self.command} {self.path.split('?')[0]}\n{traceback.format_exc()}")
            try:
                self._json(500, {"error": "Something unexpected went wrong on the host. Details are in "
                                          f"{self.app.state.log.path}."})
            except Exception:  # noqa: BLE001
                pass

    def _dispatch(self) -> None:
        m, app = self.command, self.app
        u = urllib.parse.urlsplit(self.path)
        path = u.path
        if path == "/v1/hello":
            return self._json(200, app.hello()) if m in ("GET", "HEAD") else self._fail(405, "Use GET.")
        if path == "/v1/pair":
            if m != "POST":
                self._fail(405, "Use POST.")
            # Anyone may send this: a small body (a code and a name), quickly.
            self.conn.deadline = time.monotonic() + BODY_DEADLINE
            body = self._read_json(PAIR_MAX)
            self.conn.deadline = None
            try:
                self.connection.settimeout(HEAD_DEADLINE)
            except OSError:
                pass
            if not isinstance(body, dict):
                self._fail(400, 'Send {"code": "123456", "client_name": "My PC"}.')
            code, ans = app.state.pair(body.get("code"), body.get("client_name"), self._peer())
            if code == 200 and app.tls is not None:
                ans["tls_pin"] = app.tls.pin      # (the key the new computer pins; it checks it saw this one)
            if code == 200:
                app.state.log(f"paired '{_clean_text(body.get('client_name'))}' from {self._peer()}")
            return self._json(code, ans)
        if path == "/":
            # (the owner, on this computer: its settings; a browser elsewhere on the network: the join page)
            peer = self._peer()
            local = peer.startswith("127.") or peer in ("::1", "::ffff:127.0.0.1")
            self._send_head(302, "text/plain", 0, {"Location": "/admin" if local else "/join"})
            return
        if path in ("/admin", "/admin/"):
            return self._admin_page()
        if path in ("/join", "/join/"):
            return self._admin_page("join.html")
        if path.startswith("/admin/"):
            return self._asset(path[len("/admin/"):])
        if path.startswith("/ollama/"):
            c = self._client()
            return self._ollama(c, path[len("/ollama/"):], u.query)
        if not path.startswith("/v1/"):
            self._fail(404, "Not found.")
        c = self._client()
        if path == "/v1/me":
            return self._json(200, app.me(c))
        if path == "/v1/settings":
            if m in ("GET", "HEAD"):
                return self._json(200, app.settings_view())
            if m == "PUT":
                if c["role"] != "admin":
                    self._fail(403, MSG_OWNER)
                code, ans = app.set_settings(self._read_json())
                return self._json(code, ans)
            self._fail(405, "Use GET or PUT.")
        if path == "/v1/open-folder":
            # (the owner, at this computer: show where ComfyUI saves pictures in the file manager. Only from
            # this computer itself - a window opening on the host's screen helps nobody elsewhere)
            if c["role"] != "admin":
                self._fail(403, MSG_OWNER)
            if m != "POST":
                self._fail(405, "Use POST.")
            peer = self._peer()
            if not (peer.startswith("127.") or peer in ("::1", "::ffff:127.0.0.1")):
                self._fail(403, "The folder can only be opened on the host computer itself.")
            res = agent.run(["config"], home=app.state.home)
            folder = res.get("output_dir") if isinstance(res, dict) else None
            if not folder or not os.path.isdir(folder):
                return self._json(404, {"error": "That folder isn't there (yet): ComfyUI makes it the first time it "
                                                 "saves a picture."})
            ok = _open_in_file_manager(folder)
            return self._json(200 if ok else 500, {"ok": ok, "folder": folder} if ok else
                              {"error": "This computer couldn't open its file manager."})
        if path == "/v1/pick-folder":
            # (the owner, at this computer: the system's folder chooser, for the models folder in Settings. Only
            # from this computer itself - the chooser opens on the host's screen)
            if c["role"] != "admin":
                self._fail(403, MSG_OWNER)
            if m != "POST":
                self._fail(405, "Use POST.")
            peer = self._peer()
            if not (peer.startswith("127.") or peer in ("::1", "::ffff:127.0.0.1")):
                self._fail(403, "The folder chooser only opens on the host computer itself.")
            body = self._read_json()
            start = str(body.get("start") or "") if isinstance(body, dict) else ""
            ok, ans = _pick_folder(start[:1000], "Choose the folder for this host's models")
            if not ok:
                return self._json(500, {"error": ans})
            return self._json(200, {"ok": True, "folder": ans, "cancelled": ans is None})
        if path == "/v1/history":
            # (the owner's "Delete all history" in Settings: what would go, with counts and sizes)
            if c["role"] != "admin":
                self._fail(403, MSG_OWNER)
            if m not in ("GET", "HEAD"):
                self._fail(405, "Use GET.")
            return self._json(200, app.history_view())
        if path == "/v1/history/delete":
            if c["role"] != "admin":
                self._fail(403, MSG_OWNER)
            if m != "POST":
                self._fail(405, "Use POST.")
            code, ans = app.history_delete(self._read_json())
            return self._json(code, ans)
        if path == "/v1/pairing-code":
            if c["role"] != "admin":
                self._fail(403, MSG_OWNER)
            if m == "POST":
                return self._json(200, app.state.new_code())
            if m in ("GET", "HEAD"):
                return self._json(200, app.state.code_view())
            if m == "DELETE":
                return self._json(200, app.state.cancel_code())
            self._fail(405, "Use POST, GET or DELETE.")
        if path == "/v1/clients":
            if c["role"] != "admin":
                self._fail(403, MSG_OWNER)
            if m not in ("GET", "HEAD"):
                self._fail(405, "Use GET.")
            return self._json(200, {"clients": app.state.clients_view(c["id"])})
        mm = re.fullmatch(r"/v1/clients/([A-Za-z0-9_-]{1,64})", path)
        if mm:
            if c["role"] != "admin":
                self._fail(403, MSG_OWNER)
            if m != "DELETE":
                self._fail(405, "Use DELETE.")
            code, ans, sha = app.state.remove_client(mm.group(1))
            if sha:
                app.proxies.drop_token(sha)       # its open engine connections end now
                app.share.forget(mm.group(1))     # its places in line and turns go (saved pictures: kept a day)
                app.state.log(f"unpaired client {mm.group(1)}")
            return self._json(code, ans)
        if path == "/v1/agent":
            if m != "POST":
                self._fail(405, "Use POST.")
            body = self._read_json()
            code, ans = app.agent_request(c, body.get("args") if isinstance(body, dict) else None)
            return self._json(code, ans)
        mm = re.fullmatch(r"/v1/store/([A-Za-z0-9_-]{1,40})", path)
        if mm:
            return self._store(mm.group(1))
        if path == "/v1/shutdown":
            if m != "POST":
                self._fail(405, "Use POST.")
            if c["role"] != "admin" or not _is_loopback(self._peer()):
                self._fail(403, "The host server can only be stopped by its owner, on this computer.")
            # (An optional {"if_idle": true}: the AI Suite restarting this server to load an update stops it
            # only while nobody uses it - checked here, at the moment of stopping, not a moment before.)
            raw = self._read_body(JSON_MAX)
            try:
                body = json.loads(raw.decode("utf-8") or "null")
            except (UnicodeDecodeError, ValueError):
                body = None
            if isinstance(body, dict) and body.get("if_idle") is True:
                why = app.stop_if_idle()
                if why:
                    app.state.log(f"shutdown if idle: not now ({why})")
                    return self._json(409, {"error": "in use"})
                return self._json(200, {"ok": True})
            self._json(200, {"ok": True})
            app.stop_requested.set()
            return None
        if path == "/v1/share/poke":
            # The agent's best-effort note after another program on this computer took or gave back
            # a lease, or stopped an engine (docs/gpu-sharing.md 4.9). Answered at once (the agent
            # waits at most 1.5 s); then one look at the agent's engines, in the background, so an
            # engine stopped from the hub isn't held (or its door left open) here any longer. Turns
            # and the line (which act on it too) come later.
            if m != "POST":
                self._fail(405, "Use POST.")
            if c["role"] != "admin" or not _is_loopback(self._peer()):
                self._fail(403, "Only the host's owner, on this computer, can send that.")
            body = self._read_json()
            if not isinstance(body, dict):
                self._fail(400, 'Send {"port": 8188, "device": "...", "change": "added" | "released" | "stopped" | '
                                '"swept"}.')
            seen = {}
            try:
                note = app.share.poke(body, seen)
            except Exception:  # noqa: BLE001 - a poke never fails the agent's call
                app.state.log(f"poke: the line couldn't take it\n{traceback.format_exc()}")
                note = None
            self._json(200, {"ok": True, "note": note})
            # (The Suite's Stop of an engine the line couldn't place - a card that also runs chat, its picture
            # engine still starting with no port here yet: the look that follows finds it in the agent's map.)
            p, dev = body.get("port"), body.get("device")
            unplaced = body.get("change") == "stopped" and seen.get("card", "") is None
            stop = (p, dev) if (unplaced and isinstance(dev, str) and isinstance(p, int)
                                and not isinstance(p, bool)) else None
            app.poked(body, stop)
            return None
        if path.startswith("/v1/share/"):
            return self._share(c, path, u.query)
        self._fail(404, "Not found.")

    # ------------------------------------------------------------------- sharing
    def _share(self, c: dict, path: str, query: str) -> None:
        """/v1/share/* (docs/gpu-sharing.md 6.1; phase 2)."""
        m, sh, cid = self.command, self.app.share, c["id"]
        admin = c["role"] == "admin"
        name = path[len("/v1/share/"):]
        if name == "state":
            if m not in ("GET", "HEAD"):
                self._fail(405, "Use GET.")
            q = dict(urllib.parse.parse_qsl(query))
            n = self.app.poll_begin()             # (the way out waits a moment for it: the closing notice)
            try:
                return self._json(200, sh.state(cid, q.get("since"), q.get("wait") or 0, owner=admin))
            finally:
                self.app.poll_end(n)
        if name == "settings":
            if m in ("GET", "HEAD"):
                return self._json(200, sh.settings_view(admin))
            if m != "PUT":
                self._fail(405, "Use GET or PUT.")
            if not admin:
                self._fail(403, MSG_OWNER)
            code, ans = sh.put_settings(self._read_json())
            return self._json(code, ans)
        if name == "people" or name.startswith("people/"):
            if not admin:
                self._fail(403, MSG_OWNER)
            if name == "people":
                if m not in ("GET", "HEAD"):
                    self._fail(405, "Use GET.")
                return self._json(200, sh.people_view())
            pid = name[len("people/"):]
            if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", pid):
                self._fail(404, "There's no such computer paired with this host.")
            if m not in ("PUT", "PATCH"):
                self._fail(405, "Use PUT.")
            code, ans = sh.put_person(pid, self._read_json())
            return self._json(code, ans)
        if name == "owner":
            if m != "POST":
                self._fail(405, "Use POST.")
            if not admin or not _is_loopback(self._peer()):
                self._fail(403, "Only on the host computer itself.")
            body = self._read_json()
            if isinstance(body, dict) and body.get("action") == "give_back":
                # (Give it back picks the next turn: an engine that went away under the hold - stopped as
                # the owner started gaming, its door not closed yet - is seen gone first, so that turn's
                # first view says its engine is starting, not running.)
                self.app.engines_fresh(body.get("card", "all"))
            code, ans = sh.owner_action(body)
            return self._json(code, ans)
        if name == "admin":
            if m != "POST":
                self._fail(405, "Use POST.")
            if not admin:
                self._fail(403, MSG_OWNER)
            code, ans = sh.admin_action(self._read_json())
            return self._json(code, ans)
        if name in ("join", "leave", "start", "done", "let-next-go", "check-again"):
            if m != "POST":
                self._fail(405, "Use POST.")
            body = self._read_json()
            body = body if isinstance(body, dict) else {}
            card, ticket = body.get("card"), body.get("ticket")
            card = card if isinstance(card, str) else None
            ticket = ticket if isinstance(ticket, str) else None
            if name == "join":
                code, ans = sh.join(cid, card, body.get("kind") or "image", body.get("app"))
            elif name == "leave":
                code, ans = sh.leave(cid, ticket, card)
            elif name == "start":
                code, ans = sh.start(cid, ticket, card)
            elif name == "done":
                code, ans = sh.done(cid, card)
            elif name == "let-next-go":
                code, ans = sh.let_next_go(cid, ticket, card)
            else:
                code, ans = sh.check_again(cid, card)
            return self._json(code, ans)
        later = {"bookings": "Bookings aren't available on this host yet.",
                 "usage": "The usage summary isn't available on this host yet.",
                 "outbox": "My pictures isn't available on this host yet."}
        if name.split("/")[0] in later:
            self._fail(404, later[name.split("/")[0]])
        self._fail(404, "Not found.")

    # ------------------------------------------------------------------- store
    def _store(self, name: str) -> None:
        if name not in STORE_NAMES:
            self._fail(404, f"Unknown store '{name}'. Names: {', '.join(STORE_NAMES)}.")
        st = self.app.state
        if self.command in ("GET", "HEAD"):
            try:
                data = st.get_store(name)
            except OSError as e:
                st.log(f"store: couldn't read {name}: {e}")
                self._fail(503, f"Couldn't read the stored {name} just now.")
            ver = store_version(data)
            tags = {"ETag": f'"{ver}"', "X-Store-Version": ver}
            if data is None:
                self._json(404, {"error": "not set"}, tags)
                raise _Abort()
            self._send_head(200, "text/plain; charset=utf-8", len(data), tags)
            if self.command != "HEAD":
                self.wfile.write(data)
            return
        if self.command != "PUT":
            self._fail(405, "Use GET or PUT.")
        data = self._read_body(STORE_MAX)
        try:
            data.decode("utf-8")
        except UnicodeDecodeError:
            self._fail(400, "The text must be UTF-8.")
        if_match = self.headers.get_all("If-Match") or []
        if_none = self.headers.get_all("If-None-Match") or []
        # The check and the write in one step - also against the agent's store-set (the AI Suite and
        # Bootleg Claude on this computer), which takes the same file lock with the same settings
        # (agent.Host._store_lock: <home>/store/<name>.lock, 15 s, stale after 60 s).
        with st.store_lock:
            try:
                os.makedirs(st.store_dir, exist_ok=True)
                fl = agent.FileLock(os.path.join(st.store_dir, name + ".lock"), owner="host.py store",
                                    timeout=15, max_age=60)
                got = fl.acquire()
            except OSError as e:
                st.log(f"store: couldn't lock {name}: {e}")
                got, fl = False, None
            if not got:
                self._fail(503, f"The stored {name} is being saved by another program on the host right now, "
                                "so this wasn't saved. Save it again in a few seconds.")
            try:
                self._store_put(st, name, data, if_match, if_none)
            finally:
                fl.release()
        ver = store_version(data)
        self._json(200, {"ok": True, "name": name, "bytes": len(data), "version": ver},
                   {"ETag": f'"{ver}"', "X-Store-Version": ver})

    def _store_put(self, st: State, name: str, data: bytes, if_match: list, if_none: list) -> None:
        """(Under both store locks) PUT's check (If-Match / If-None-Match) and write."""
        if if_match or if_none:
            try:
                cur = st.get_store(name)
            except OSError as e:
                st.log(f"store: couldn't read {name}: {e}")
                self._fail(503, f"Couldn't read the stored {name} just now, so it wasn't saved.")
            ok = True
            if if_match:
                wanted = [v for h in if_match for v in _etag_list(h)]
                ok = (cur is not None) if "*" in wanted else any(store_version_matches(v, cur) for v in wanted)
            if ok and if_none:
                unwanted = [v for h in if_none for v in _etag_list(h)]
                ok = (cur is None) if "*" in unwanted else not any(store_version_matches(v, cur) for v in unwanted)
            if not ok:
                self._json(409, {"error": f"The stored {name} changed since this computer read it (someone "
                                          "saved first), so this wasn't saved.", "conflict": True,
                                 "text": None if cur is None else cur.decode("utf-8", "replace"),
                                 "version": store_version(cur)})
                raise _Abort()
        try:
            st.put_store(name, data)
        except OSError as e:
            st.log(f"store: couldn't save {name}: {e}")
            self._fail(503, f"Couldn't save the stored {name} just now.")

    # ------------------------------------------------------------------ admin page
    def _admin_page(self, name: str = "admin.html") -> None:
        """The owner's page (admin.html), or the browser guest's (join.html: pair with a code, open
        ComfyUI on a card): the same strict headers for both."""
        if self.command not in ("GET", "HEAD"):
            self._fail(405, "Use GET.")
        try:
            with open(os.path.join(UI_DIR, name), "rb") as f:
                data = f.read()
        except OSError:
            self._fail(404, f"That page is missing from this host's install (node/host_ui/{name}).")
        self._send_head(200, "text/html; charset=utf-8", len(data), {
            "Referrer-Policy": "no-referrer", "X-Frame-Options": "DENY",
            "Content-Security-Policy": "default-src 'self'; script-src 'self' 'unsafe-inline'; "
                                       "style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
                                       "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'"})
        if self.command != "HEAD":
            self.wfile.write(data)

    def _asset(self, name: str) -> None:
        types = {".css": "text/css", ".js": "text/javascript", ".svg": "image/svg+xml", ".png": "image/png",
                 ".ico": "image/x-icon"}
        ext = os.path.splitext(name)[1].lower()
        if self.command not in ("GET", "HEAD") or not re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9_.-]{0,80}", name) \
                or ext not in types:
            self._fail(404, "Not found.")
        try:
            with open(os.path.join(UI_DIR, name), "rb") as f:
                data = f.read()
        except OSError:
            self._fail(404, "Not found.")
        self._send_head(200, types[ext], len(data))
        if self.command != "HEAD":
            self.wfile.write(data)

    # ------------------------------------------------------------------ ollama
    def _ollama(self, c: dict, sub: str, query: str) -> None:
        method = self.command
        sub = sub.strip("/")
        if not re.fullmatch(r"[A-Za-z0-9_-]+(/[A-Za-z0-9_.-]+)*", sub) or ".." in sub.split("/"):
            self._fail(404, "That isn't available through the host.")
        key = (method, sub)
        if key in OLLAMA_ADMIN:
            if c["role"] != "admin":
                self._fail(403, "Only the host's owner can download or remove chat models.")
        elif key not in OLLAMA_USER:
            self._fail(404, "That isn't available through the host.")
        if c["role"] != "admin" and method == "POST" and sub in CHAT_GATED:
            # (Blocked, chat not allowed for this computer, nobody / only VIPs, sharing paused: plain
            # words that never say "think" or "tools" - Bootleg Claude would retry without them.)
            why = self.app.share.chat_refusal(c["id"])
            if why:
                self._fail(403, why)
        body = self._read_body(OLLAMA_MAX) if method in ("POST", "PUT", "DELETE") else None
        down = "Ollama isn't running on this host (or didn't answer)."
        url, why, gen = self.app.ollama_target()
        if url is None:
            self._fail(503, why)
        model = None
        if method == "POST" and sub in CHAT_GATED and body:
            body, model = self._chat_gate(c, sub, body, url)
        for attempt in (1, 2):
            base = urllib.parse.urlsplit(url)
            https = base.scheme == "https"
            cls = http.client.HTTPSConnection if https else http.client.HTTPConnection
            conn = cls(base.hostname or "127.0.0.1", base.port or (443 if https else 80), timeout=OLLAMA_CONNECT)
            try:
                conn.connect()
                break
            except ConnectionRefusedError:
                conn.close()
                if attempt == 2 or not self.app.own_ollama():
                    self._fail(502, down)
                # The host's own chat engine has gone (stopped from the Engines tab, or it died):
                # start it again, once (requests failing together share that one start, also when it
                # comes back on the same port).
                url, why, gen = self.app.ollama_target(failed_gen=gen)
                if url is None:
                    self._fail(503, why)
            except (OSError, http.client.HTTPException):
                conn.close()
                self._fail(502, down)
        target = base.path.rstrip("/") + "/" + sub + (("?" + query) if query else "")
        headers = {"User-Agent": APP, "Accept": self.headers.get("Accept") or "*/*"}
        if body is not None:
            headers["Content-Type"] = self.headers.get("Content-Type") or "application/json"
        if model:
            self.app.chat_begin(model, c["id"])
        try:
            self._ollama_relay(conn, method, target, body, headers, down)
        finally:
            if model:
                self.app.chat_end(model, c["id"])

    def _chat_gate(self, c: dict, sub: str, body: bytes, url: str) -> tuple:
        """docs/gpu-sharing.md 4.10, steps 1 and 3-5: (the body to send, the model it uses or None).
        A request to unload a model that another computer is answering with (or used in the last
        CHAT_RECENT seconds) is answered here and never sent; another computer's warm-up for a
        model that isn't loaded, while someone else uses another model, is answered "deferred" (its
        real message loads the model); other computers' keep_alive is held to CHAT_KEEP_S.

        The body is read the way Ollama (Go) reads it: a key reaches its field whatever its case
        ("KEEP_ALIVE", "Model"), so top-level keys are judged - and sent on - in lower case, and a
        body naming one field twice is refused. Another computer's body that can't be read as one
        UTF-8 JSON object is refused too (Go would still read some of those - trailing bytes after
        the object, for one - past every rule here)."""
        app, cid = self.app, c["id"]
        guest = c["role"] != "admin"
        try:
            obj = json.loads(body.decode("utf-8"), object_pairs_hook=_JsonObj, parse_constant=_no_constant)
        except (UnicodeDecodeError, ValueError, RecursionError):
            obj = None
        if not isinstance(obj, _JsonObj):
            if guest:
                self._fail(400, "The chat request couldn't be read: send one JSON object in UTF-8.")
            return body, None
        top: dict = {}
        for k, v in obj.pairs:
            f = _go_key(k)
            if f in top:
                self._fail(400, f"The chat request names the field '{_clean_text(f, 40)}' more than once.")
            top[f] = v
        changed = list(top) != [k for k, _v in obj.pairs]       # (a key spelled in another case)
        obj = top
        model = _model_key(obj.get("model"))
        embed = sub in ("api/embed", "api/embeddings")
        if embed:
            load = False
        elif sub == "api/chat":
            load = not obj.get("messages")
        else:
            load = obj.get("prompt") in (None, "")          # (as Ollama: images alone don't make an answer)
        has_ka = "keep_alive" in obj
        ka = _dur_seconds(obj.get("keep_alive")) if has_ka else None
        if load and has_ka and ka == 0:
            if model and app.chat_others(model, cid):
                self._chat_answer(sub, obj, "unload")
            return self._chat_body(obj, body, changed), None   # (letting go of a model isn't using it)
        if guest:
            if not has_ka or ka is None or ka < 0 or ka > CHAT_KEEP_S:
                obj["keep_alive"] = _dur_text(CHAT_KEEP_S)
                changed = True
            elif ka < CHAT_RECENT and model and app.chat_others(model, cid):
                # (0, 0.9 - read as 0 - or "1ms": not unloaded from under someone)
                obj["keep_alive"] = _dur_text(CHAT_RECENT)
                changed = True
            if load and model and app.chat_other_model_busy(model, cid) and not app.chat_loaded(model, url):
                self._chat_answer(sub, obj, "load", deferred=True)
        return self._chat_body(obj, body, changed), (model or None)

    def _chat_body(self, obj: dict, body: bytes, changed: bool) -> bytes:
        """The body to send: as it came, or (changed) the checked object written out again."""
        if not changed:
            return body
        try:
            return json.dumps(obj, allow_nan=False).encode("utf-8")
        except ValueError:                        # (a number JSON can't carry, such as 1e999)
            self._fail(400, "The chat request has a number that is out of range.")

    def _chat_answer(self, sub: str, obj: dict, reason: str, deferred: bool = False) -> None:
        """Answer an unload / warm-up here, the way Ollama does (done at once), then stop."""
        ans = {"model": obj.get("model") if isinstance(obj.get("model"), str) else "", "created_at": _ollama_time()}
        if sub == "api/chat":
            ans["message"] = {"role": "assistant", "content": ""}
        else:
            ans["response"] = ""
        ans.update(done=True, done_reason=reason)
        if deferred:
            ans["aihost"] = {"deferred": True}
        self._json(200, ans)
        raise _Abort()

    def _ollama_relay(self, conn, method: str, target: str, body, headers: dict, down: str) -> None:
        try:
            conn.sock.settimeout(OLLAMA_READ)
            conn.request(method, target, body=body, headers=headers)
            resp = conn.getresponse()
        except (OSError, http.client.HTTPException):
            conn.close()
            self._fail(502, down)
        try:
            chunked = self.request_version != "HTTP/1.0"
            if not chunked:
                self.close_connection = True
            self._send_head(resp.status, resp.getheader("Content-Type") or "application/json", None,
                            {"Transfer-Encoding": "chunked", "X-Accel-Buffering": "no"} if chunked else None)
            if method == "HEAD":
                return
            read = getattr(resp, "read1", None) or resp.read
            try:
                while True:
                    data = read(65536)
                    if not data:
                        break
                    self.wfile.write((b"%x\r\n" % len(data)) + data + b"\r\n" if chunked else data)
                    self.wfile.flush()
            except (OSError, http.client.HTTPException):
                self.close_connection = True   # Ollama (or the caller) dropped mid-stream: end it here
                raise _Abort() from None
            if chunked:
                self.wfile.write(b"0\r\n\r\n")
                self.wfile.flush()
        finally:
            conn.close()


# ============================================================================== sharing
def _engine_call(host: str, port: int, method: str, path: str, obj=None):
    """One request of this server's own to an engine: (status, parsed JSON or None), (None, None)
    when it didn't answer, ("too big", None) past ENGINE_READ_MAX."""
    conn = http.client.HTTPConnection(host, int(port), timeout=ENGINE_IO)
    try:
        body = None if obj is None else json.dumps(obj).encode("utf-8")
        conn.request(method, path, body=body, headers={"User-Agent": APP, "Content-Type": "application/json"}
                     if body is not None else {"User-Agent": APP})
        r = conn.getresponse()
        raw_ = r.read(ENGINE_READ_MAX + 1)
        if len(raw_) > ENGINE_READ_MAX:
            return EngineProxy.TOO_BIG, None
        try:
            return r.status, json.loads(raw_.decode("utf-8")) if raw_ else None
        except (UnicodeDecodeError, ValueError):
            return r.status, None
    except (OSError, http.client.HTTPException):
        return None, None
    finally:
        conn.close()


class ShareEffects(share.Effects):
    """What the sharing board (share.Board) does to the world, through this server: engine calls on
    the engines it serves, cutting connections, giving an engine back. Never called under the board's
    lock."""

    def __init__(self, app: "HostServer"):
        self.app = app

    def _host(self) -> str:
        t = self.app._target
        if t is None:
            try:
                t = self.app._target = self.app.engine_target()
            except Exception:  # noqa: BLE001
                t = "127.0.0.1"
        return t

    def cards(self):
        res = agent.run(["gpus"], home=self.app.state.home)
        if not isinstance(res, dict) or not isinstance(res.get("assign"), dict):
            return None
        devs = {d.get("id"): d for d in res.get("gpus") or [] if isinstance(d, dict)}
        llm = [str(x) for x in res["assign"].get("llm") or []]
        out = []
        for i in [str(x) for x in res["assign"].get("image") or []]:
            d = devs.get(i)
            try:
                name = agent.gpumod.short_name(d) if d else None
            except Exception:  # noqa: BLE001
                name = None
            # (A card missing from this look - an eGPU that dropped - keeps its place and its known name.
            # The state the agent gives its record - "missing", "disabled", "error" - puts it in the
            # line's "error" state (2.2); no record at all says nothing either way.)
            state = d.get("state") if d else None
            out.append({"id": i, "name": name, "services": ["image"] + (["chat"] if i in llm else []),
                        "state": state if isinstance(state, str) else None})
        return out

    def names(self) -> dict:
        with self.app.state.lock:
            return {c["id"]: {"name": c.get("name"), "role": c.get("role"), "last_seen": c.get("last_seen")}
                    for c in self.app.state.clients}

    def host_name(self) -> str:
        return str(self.app.state.host.get("name") or "this host")

    def queue(self, port):
        s, q = _engine_call(self._host(), port, "GET", "/queue")
        if s != 200 or not isinstance(q, dict):
            return None
        run = [i for i in q.get("queue_running") or [] if isinstance(i, list) and len(i) > 1]
        pend = [i for i in q.get("queue_pending") or [] if isinstance(i, list) and len(i) > 1]
        return run, pend

    def delete(self, port, ids) -> bool:
        return _engine_call(self._host(), port, "POST", "/queue", {"delete": list(ids)})[0] == 200

    def interrupt(self, port, prompt_id) -> bool:
        return _engine_call(self._host(), port, "POST", "/interrupt", {"prompt_id": prompt_id})[0] == 200

    def submit(self, port, body) -> tuple:
        return _engine_call(self._host(), port, "POST", "/prompt", body)

    def ws_ids(self, port, person) -> list:
        p = self.app.proxies.get(port)
        return p.ws_of(person) if p is not None else []

    def next_number(self, port) -> int:
        return self.app.guest_number(port)

    def cut(self, person, port=None) -> None:
        with self.app.state.lock:
            c = next((x for x in self.app.state.clients if x["id"] == person), None)
            sha = c.get("token_sha256") if c else None
        if not sha:
            return
        if port is None:
            self.app.proxies.drop_token(sha)
        else:
            p = self.app.proxies.get(port)
            if p is not None:
                p.drop_token(sha)

    def release_engine(self, port) -> None:
        # (Gaming - or the card gone offline, or pictures on it failing with a card error though the card is there,
        # when the line says so: the same give-back, its own words in the log)
        reason = self.app.share.release_reason(port)
        self.app.gaming_release(port, RELEASE_WHY.get(reason, RELEASE_WHY["gaming"]), reason=reason)

    def engine_changed(self, port) -> None:
        self.app.holds.recheck(port)

    def line_empty(self, card_id) -> None:
        self.app.proxies.drop_kept(card_id)

    def start_for_turn(self, card_id, person, turn_id) -> None:
        self.app.start_for_turn(card_id, person, turn_id)

    def game_up(self):
        # (fullscreen_app, through the holds' own reference to it - the keep-warm asks the same question)
        return self.app.holds.fullscreen()

    def engines_look(self) -> None:
        # (one look at the agent's engines on the poke thread - _sync_engines -, shared with any poke meanwhile)
        self.app.poked({})

    def log(self, text: str) -> None:
        self.app.state.log(text)


# ============================================================================== server
class HostServer:
    def __init__(self, state: State, listen: str = "127.0.0.1", port: int = DEFAULT_PORT,
                 discovery_port: int | None = DISCOVERY_PORT, parent_pid: int | None = None, turns: bool = True):
        self.state, self.listen, self.port = state, listen, int(port)
        self.discovery_port, self.parent_pid = discovery_port, parent_pid
        self.proxies = ProxyManager(self)
        # Sharing (share.py): the line, turns and the owner's holds. `turns` False lets every computer
        # in at once (the phase-1 rules; kept for the proxy's own tests).
        self._target = None
        self.share = share.Board(ShareEffects(self), home=state.home, turns=turns)
        self.share_clock = share.Clock(self.share)
        self._watch_lock = threading.Lock()
        self._watchers: dict = {}             # engine port -> share.EngineWatch
        # The engines this server serves: one agent lease each, plus a ref per computer using it
        # (docs/gpu-sharing.md 5.2). On the way out the leases are given back (no keep-warm).
        self.holds = Holds(self)
        self._eng_lock = threading.Lock()
        self._starts = 0                      # engine starts under way (stop() waits for them)
        self._starts_cond = threading.Condition(self._eng_lock)
        self._guest_seq: dict = {}            # engine port -> other computers' prompts numbered so far
        self._chat_lock = threading.Lock()
        self._chat: dict = {}                 # model -> {"active": {client id: answers}, "last": {client id: t}}
        self._ollama_gen = 0                  # +1 each time the host's own chat engine is (re)started
        self._rename_lock = threading.Lock()  # host.json name + the agent's node.json name change together
        self.stop_requested = threading.Event()
        self.stopped = threading.Event()
        self._stop_lock = threading.Lock()
        self._stopping = False
        self._refreshed: dict = {}
        self.httpd = None
        self.tls = None                       # tlsconn.ServerTLS: made in start()
        self.discovery = None
        self.discovery_error = None
        self._os = agent._os_name()
        self._mac = sys.platform == "darwin"  # (default ollama_url: the Ollama app there, our own engine elsewhere)
        self._ollama_lock = threading.Lock()  # one start of the host's own chat engine at a time
        self._ollama_url = None               # ... its address once it answered
        self._ollama_port = None
        self._ollama_err = None               # (time.monotonic(), message) of its last failed start
        self._poke_lock = threading.Lock()    # one look at the agent's engines after pokes at a time
        self._poke_busy = False
        self._poke_again = False
        self._poke_stops: list = []           # (port, device) of "stopped" pokes the line couldn't place
        self._polls_cond = threading.Condition()
        self._polls: set = set()              # long-polls of the share state being answered now
        self._poll_seq = 0
        self._turn_starts: set = set()        # cards whose engine is being started for someone's turn
        self._turn_again: dict = {}           # card -> (person, turn) asked for while its start was under way
        me = (socket.gethostname() or "").strip().lower().rstrip(".")
        self._my_names = {n for n in (me, me[:-6] if me.endswith(".local") else me) if n}

    # --------------------------------------------------------------- lifecycle
    def start(self) -> None:
        try:
            self.tls = tlsconn.ServerTLS(self.state.home, self.state.host.get("name"))
            self.state.log(f"encryption: TLS, security code {tlsconn.short_code(self.tls.pin)}")
        except Exception:  # noqa: BLE001 - without a key only this computer can use the host
            self.tls = None
            self.state.log("encryption couldn't be set up, so other computers can't use this host:\n"
                           + traceback.format_exc())
        self.httpd = _HTTPServer((self.listen, self.port), Handler, self)
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.5}, daemon=True,
                         name="http").start()
        if self.discovery_port:
            try:
                self.discovery = Discovery(self, self.discovery_port)
            except OSError as e:
                self.discovery_error = f"UDP port {self.discovery_port}: {e}"
                self.state.log(f"discovery is off ({self.discovery_error})")
        if self.parent_pid:
            threading.Thread(target=self._watch_parent, daemon=True, name="parent").start()
        self.share_clock.start()              # (sleeps until the line's next deadline; none: no time-out)
        self._open_restored_doors()
        self._owner_kept_at_start()
        with self.state.lock:
            self.state.host.update(port=self.port, listen=self.listen, pid=os.getpid(), started=round(time.time()),
                                   version=HOST_VERSION)
            self.state.host.pop("stopped", None)
            self.state.save_host()
        self.state.log(f"started on {self.listen}:{self.port} (pid {os.getpid()})")

    def _open_restored_doors(self) -> None:
        """(Start-up) a line restored after a restart gets its card's door back at once - on the port it had, kept for
        the line (forwarding nothing until an engine starts there): the waiting pages and apps still open on it reach
        /__aihost/state and read who the card is held for, instead of finding nothing until an engine runs."""
        try:
            doors = self.share.restored_doors()
        except Exception:  # noqa: BLE001 - never stops the server starting
            self.state.log(f"restored doors: couldn't read them\n{traceback.format_exc()}")
            return
        for card, engine_port, door_port in doors:
            try:
                got = self.proxies.keep_open(card, engine_port, door_port)
                if got is not None:
                    self.state.log(f"door {got} for {card} open again for its restored line")
            except Exception:  # noqa: BLE001
                self.state.log(f"door for {card}: couldn't open it again\n{traceback.format_exc()}")

    def _owner_kept_at_start(self) -> None:
        """(Start-up) a broken ComfyUI the owner's window held as the host stopped is read back with the line
        (share.owner_kept_ports): one look at the agent's engines - the poke thread's, once - tells whether that process
        has gone meanwhile (the card is shared again) or his window still holds it (the card stays "error")."""
        try:
            if self.share.owner_kept_ports():
                self.state.log("a broken ComfyUI the owner's window held came back with the line; looking at the "
                               "engines once")
                self.poked({})
        except Exception:  # noqa: BLE001 - never stops the server starting
            self.state.log(f"owner-kept look at start failed\n{traceback.format_exc()}")

    def _parent_alive(self) -> bool:
        """Is the program that started this server still running? (No zombie check: a parent that has
        exited is collected by its own parent almost at once, and on a Mac that check runs `ps`.)"""
        try:
            import inspect
            plain = "zombie_check" not in inspect.signature(agent.pid_alive).parameters
        except (TypeError, ValueError):
            plain = True
        if plain:
            return agent.pid_alive(self.parent_pid)
        return agent.pid_alive(self.parent_pid, zombie_check=False)

    def _watch_parent(self) -> None:
        while not self.stop_requested.is_set() and not self.stopped.is_set():
            if not self._parent_alive():
                self.state.log(f"the program that started this server (pid {self.parent_pid}) has exited")
                self.stop_requested.set()
                return
            time.sleep(2)

    def stop(self, why: str = "") -> None:
        """Stop serving, close engine proxies, stop the engines this process started. Idempotent."""
        with self._stop_lock:
            if self._stopping:
                self.stopped.wait(30)
                return
            self._stopping = True
        self.stop_requested.set()
        self.state.log("stopping" + (f" ({why})" if why else ""))
        # (First, while connections are still open: everyone in line hears it, docs 8.10.)
        steps = [("closing notice", self._closing_notice),
                 ("http", lambda: (self.httpd.shutdown(), self.httpd.server_close()) if self.httpd else None),
                 # open keep-alive / in-progress connections end now, not when the process exits
                 ("connections", lambda: self.httpd.conns.close_all() if self.httpd else None),
                 ("discovery", lambda: self.discovery.close() if self.discovery else None),
                 # every turn ends with its leftovers saved; the line is written down (docs 5.2)
                 ("sharing", self._share_stop),
                 ("proxies", self.proxies.close_all),     # (other computers' connections end here)
                 ("engines", self._release_engines),
                 ("clients", self.state.flush)]
        for name, fn in steps:
            try:
                fn()
            except Exception:  # noqa: BLE001 - keep stopping the rest
                self.state.log(f"stop: {name} failed\n{traceback.format_exc()}")
        try:
            with self.state.lock:
                # (The pid ON DISK: a new server started meanwhile - a restart that didn't wait for this
                # one to finish handing back - has written its own; that record isn't this one's to clear.)
                disk = agent._load(self.state.host_path, {})
                if isinstance(disk, dict) and disk.get("pid") == os.getpid():
                    self.state.host.update(pid=None, stopped=round(time.time()))
                    self.state.save_host()
        except Exception:  # noqa: BLE001
            pass
        self.state.log("stopped")
        self.stopped.set()

    def in_use(self) -> str | None:
        """Why this server is in use now (an engine-start under way, another computer holding an engine, a
        place in a line or a turn), or None."""
        with self._starts_cond:
            return self._in_use()

    def _in_use(self) -> str | None:
        """(Under _starts_cond) in_use."""
        if self._starts > 0:
            return f"{self._starts} engine start(s) under way"
        for p in self.holds.ports():
            users = [u for u in self.holds.users(p) if self._role_of(u) != "admin"]     # (other computers)
            if users:
                return f"the engine on port {p} is used by {len(users)} other computer(s)"
        if self.share.in_use():
            return "people are in line or have a turn"
        return None

    def stop_if_idle(self) -> str | None:
        """POST /v1/shutdown {"if_idle": true}: stop only when nothing is in use - decided under the lock
        every engine-start through this server takes first (_start_begin), so none slips in between the
        look and the stop (one that begins after it finds the server shutting down). The reason it is in
        use, or None (stopping)."""
        with self._starts_cond:
            why = self._in_use()
            if why is None:
                self.stop_requested.set()
            return why

    # ------------------------------------------------------------------ sharing
    def poll_begin(self) -> int:
        """A long-poll of the share state is being answered (the way out waits a moment for it)."""
        with self._polls_cond:
            self._poll_seq += 1
            self._polls.add(self._poll_seq)
            return self._poll_seq

    def poll_end(self, n: int) -> None:
        with self._polls_cond:
            self._polls.discard(n)
            self._polls_cond.notify_all()

    def _closing_notice(self) -> None:
        """The first step on the way out: everyone with a place in line or a turn is told the host stopped
        sharing (share.closing_notice), and the long-polls open now get up to CLOSING_WAIT to carry it
        (later ones, a page's next look, aren't waited for)."""
        if not self.share.closing_notice():
            return
        end = time.monotonic() + CLOSING_WAIT
        with self._polls_cond:
            open_now = set(self._polls)
            while open_now & self._polls:
                left = end - time.monotonic()
                if left <= 0:
                    break
                self._polls_cond.wait(left)

    def start_for_turn(self, card_id, person, turn_id) -> None:
        """(share's Effects, on a short-lived thread) a turn needs its card's engine, which isn't running
        (docs 8.13: Done gaming, a crash): it is started for that computer as its own engine-start would
        (this server's lease, the computer's ref; the card's kept door leads to it); a start that fails
        is the line's engine_failed. One start per card at a time; nothing on the way out."""
        card_id = str(card_id)
        while True:
            with self._eng_lock:
                if self.stop_requested.is_set():
                    return
                if card_id in self._turn_starts:
                    # (A start for this card is under way - for an earlier turn, maybe one that is over: this
                    # turn's is asked for once it has finished, never dropped. turn_wants_engine then says
                    # whether it still needs one.)
                    self._turn_again[card_id] = (person, turn_id)
                    return
                self._turn_starts.add(card_id)
            failed = None
            try:
                failed = self._turn_start(card_id, person, turn_id)
            finally:
                with self._eng_lock:
                    self._turn_starts.discard(card_id)
                    again = self._turn_again.pop(card_id, None)
            if failed is not None:
                # (Only now, with the card free for a new start: the line's retry of this turn - 8.12 "retried
                # once" - may ask for one at once.)
                why, count = failed
                self.share.engine_failed(person, card_id, why, count=count, auto=count)
            if again is None:
                return
            person, turn_id = again

    def _turn_start(self, card_id, person, turn_id):
        """start_for_turn's one start: None (started, or nothing to do), or (why, count) for engine_failed."""
        # (A decision point: the cards are read again first, so a USB4 eGPU that dropped reads "disconnected" -
        # the card goes to "error" - instead of an engine-start that can only fail.)
        try:
            self.share.ensure_cards(force=True)
        except Exception:  # noqa: BLE001 - the start is still tried
            self.state.log(f"engine for {card_id}: couldn't read the cards\n{traceback.format_exc()}")
        with self.state.lock:
            cl = next((x for x in self.state.clients if x["id"] == person), None)
        if cl is None or not self.share.turn_wants_engine(card_id, person, turn_id):
            # (unpaired meanwhile, or the turn ended / no longer needs it: nothing starts)
            return "", False
        self.state.log(f"engine for {card_id}: starting it for {person}'s turn")
        try:
            res = self._engine_start({"id": person, "role": cl.get("role") or "user"},
                                     ["engine-start", "--kind", IMAGE_KIND, "--device", card_id], IMAGE_KIND)
        except Exception:  # noqa: BLE001 - a failed start is the line's to handle, never the server's
            self.state.log(f"engine for {card_id}: the start for the turn failed\n{traceback.format_exc()}")
            res = {"error": "The host couldn't start the picture engine."}
        if res.get("ok") and res.get("port") and not res.get("error"):
            return None                           # (its door opened: the line's engine_up came with it)
        if self.stop_requested.is_set() or res.get("error") == MSG_SHUTTING:
            return None
        if res.get("_status") is not None:
            # (it started, but the line took it back at once - the owner pressed Gaming meanwhile: not a failure)
            return "", False
        self.state.log(f"engine for {card_id}: couldn't start for the turn: {str(res.get('error'))[:300]}")
        return res.get("error"), True

    def _share_stop(self) -> None:
        self.share_clock.close()
        try:
            self.share.shutdown()
        finally:
            with self._watch_lock:
                ws, self._watchers = list(self._watchers.values()), {}
            for w in ws:
                w.close()

    def share_needs(self, port) -> bool:
        """(Holds, under their lock) does the line still need that engine?"""
        return self.share.needs_engine(_int(port))

    def _door_opened(self, device, port: int, proxy_port, by=None) -> None:
        """An image engine's door is up (its engine-start through this server; `by`: the computer that
        started it, share.OWNER_ID for the owner's key): the line knows the card's engine, and (in Take
        turns) a watcher listens to its queue."""
        if not device:
            return
        p = self.proxies.get(port)
        if p is not None and not p.card_id:
            p.card_id = str(device)
        self.share.engine_up(str(device), int(port), proxy_port, by=by)
        if not self.share.turns or self.stop_requested.is_set():
            return
        with self._watch_lock:
            w = self._watchers.get(int(port))
            if w is not None and not w.closed and w.thread.is_alive():
                return
            self._watchers[int(port)] = share.EngineWatch(self.engine_target(), int(port), self._watch_change,
                                                          self.share.watch_state, self.state.log,
                                                          on_error=self.share.engine_error)

    def _door_closed(self, port: int) -> None:
        with self._watch_lock:
            w = self._watchers.pop(int(port), None)
        if w is not None:
            w.close()
        self.share.engine_down(int(port))

    def _watch_change(self, port: int) -> None:
        """(The watcher's thread) ComfyUI broadcast a queue change: one GET /queue, seen by the line. While
        the card has a turn or a line, a picture that has just left the queue gets one look at its history
        entry: one that failed with a CUDA / device error - a USB4 eGPU that dropped while ComfyUI stayed up
        - has the line read the cards again (share.engine_error). (ComfyUI sends its execution_error only to
        the window that queued the picture, so the watcher's own socket seldom hears it.)"""
        q = self.share.eff.queue(port)
        if q is None:
            return
        gone = self.share.queue_seen(port, q[0], q[1])
        if gone:
            self._error_look(port, gone[-1])

    def _error_look(self, port: int, prompt_id: str) -> None:
        """One GET /history/<prompt id> of a picture that has just left the queue (see _watch_change)."""
        s, h = _engine_call(self.share.eff._host(), port, "GET",
                            "/history/" + urllib.parse.quote(str(prompt_id), safe=""))
        if s != 200 or not isinstance(h, dict):
            return
        text = share.history_error(h.get(str(prompt_id)))
        if text:
            self.share.engine_error(port, text, prompt_id)

    def gaming_release(self, port, why: str = "the owner is gaming", reason: str = "gaming") -> None:
        """Gaming (docs 4.8) - or the card gone offline (share's _release_offline), or its pictures failing with a
        card error though the card is there (share's _blip_release; `reason` "offline" / "blip"): every other
        computer's connection to that engine ends, their refs go, and this server's lease goes back with no
        keep-warm - the agent stops the engine unless the owner's own program holds it too. For a broken engine
        (offline, blip) that the owner's own window still holds, the owner is told to close it (the next turn
        would get that same process): share.engine_kept_by_owner - from the look made before its door closes, so the
        line never starts (adopts) that process for a turn meanwhile -, and share.owner_kept_gone once it has gone."""
        port = _int(port)
        broken = reason in ("offline", "blip")
        row = self._image_row(port) if broken else None
        if self._held_by_others(row):
            # (his window holds it: the line knows before the door closes - no restart, no next turn on it)
            self.share.engine_kept_by_owner(port, reason, pid=row.get("pid"))
        p = self.proxies.get(port)
        if p is not None:
            p.drop_guests()
        with self.holds.cond:
            h = self.holds.by_port.get(port)
            if h is not None and not h["releasing"]:
                h["refs"].clear()
        lease = self.holds.give_back(port)
        res = self._release_hold(port, lease, why) if lease else None
        if res is None or port not in [_int(x) for x in res.get("stopped") or []]:
            held = self._gaming_warm_stop(port)
            if broken and held:
                self.share.engine_kept_by_owner(port, reason)
            elif broken:
                self.share.owner_kept_gone(port)
        elif broken:
            self.share.owner_kept_gone(port)       # (the agent stopped it: nothing of his held it after all)

    def _image_row(self, port):
        """One look at the agent's engines: that port's picture engine row while it runs (not stopping), or None."""
        if port is None or self.stop_requested.is_set():
            return None
        lst = agent.run(["engines"], home=self.state.home)
        rows = lst.get("engines") if isinstance(lst, dict) else None
        row = next((r for r in rows or [] if isinstance(r, dict) and r.get("port") == port), None)
        if row is None or not row.get("alive") or row.get("stopping") or (row.get("kind") or IMAGE_KIND) != IMAGE_KIND:
            return None
        return row

    @staticmethod
    def _held_by_others(row) -> bool:
        """Does a live program other than this server - the owner's own window - hold that engine row's process?
        (This server's own lease, when the agent couldn't take it back yet, isn't his window; keep-warms aren't
        users.)"""
        if not isinstance(row, dict):
            return False
        live = [u for u in row.get("users") or [] if isinstance(u, dict) and u.get("live", True) is not False]
        return any(u.get("role") != "host" for u in live)

    def _gaming_warm_stop(self, port) -> bool:
        """Gaming (docs 4.8 step 3), after this server's lease went back: an engine still running only for a
        keep-warm (the owner's window closed a few minutes ago - its models would stay in the card's memory
        into the game) is stopped now. One look at the agent's engines; an engine any live program still
        holds (the owner's open window: the board asks "Close your ComfyUI on this card too?") is left. True
        when a live program other than this server - the owner's own window - still holds it (it keeps
        running)."""
        row = self._image_row(port)
        if row is None:
            return False
        live = [u for u in row.get("users") or [] if isinstance(u, dict) and u.get("live", True) is not False]
        if live:
            # (this server's own lease, when the agent couldn't take it back yet, isn't the owner's window)
            return self._held_by_others(row)
        if not row.get("warm_until"):
            return False
        res = agent.run(["engine-stop", "--port", str(port)], home=self.state.home)
        self.state.log(f"engine on port {port}: only a keep-warm held it as the owner started gaming; stopped: "
                       f"{json.dumps(res)[:300]}")
        if isinstance(res, dict) and port in [_int(x) for x in res.get("stopped") or []]:
            self.proxies.close(port)
            self.holds.forget(port)
            self._forget_chat(port)
        return False

    def _owner_kept_look(self, rows: list) -> None:
        """(A look at the agent's engines) the broken processes the owner's windows held (share.owner_kept_ports): one
        that has gone - or that only a keep-warm still holds, now stopped (it lost its card or is broken: never
        adopted for a turn) - lets the card be shared again (share.owner_kept_gone)."""
        kept = self.share.owner_kept_ports()
        if not kept or self.stop_requested.is_set():
            return
        alive = {r.get("port"): r for r in rows if isinstance(r, dict) and r.get("alive") and not r.get("stopping")
                 and (r.get("kind") or IMAGE_KIND) == IMAGE_KIND}
        for p, pid in kept.items():
            row = alive.get(p)
            if row is not None and pid is not None and row.get("pid") is not None and not _same_pid(row.get("pid"), pid):
                row = None                         # (another process on that port now: the broken one has gone)
            if row is not None:
                if self._held_by_others(row):
                    continue                       # (his window still holds it)
                res = agent.run(["engine-stop", "--port", str(p)], home=self.state.home)
                self.state.log(f"engine on port {p}: the owner's window let go of the ComfyUI that lost its card (or "
                               f"kept failing with a card error); stopped: {json.dumps(res)[:300]}")
                if not (isinstance(res, dict) and p in [_int(x) for x in res.get("stopped") or []]):
                    continue                       # (couldn't be stopped now: the next look tries again)
                self.proxies.close(p)
                self.holds.forget(p)
                self._forget_chat(p)
            self.share.owner_kept_gone(p)

    # ------------------------------------------------------------- engine holds
    @property
    def started_engines(self) -> dict:
        """The engines this server holds a lease on: {port: {"pid", "lease", "kind", "by", "users",
        "chat"}} ("by": the first computer using it, or "host" for the host's own chat engine). A
        copy, for views and tests."""
        out = {}
        for p in self.holds.ports():
            h = self.holds.get(p)
            if h is None or h["releasing"]:
                continue
            users = self.holds.users(p)
            out[p] = {"pid": h["pid"], "lease": h["lease"], "kind": h["kind"], "chat": h["chat"],
                      "by": HOST_CLIENT_ID if h["chat"] or not users else users[0], "users": users,
                      "role": "admin" if h["chat"] or not users else self._role_of(users[0])}
        return out

    def _role_of(self, cid: str) -> str:
        with self.state.lock:
            c = next((c for c in self.state.clients if c["id"] == cid), None)
        return c["role"] if c else "user"

    def _start_begin(self) -> None:
        with self._starts_cond:
            self._starts += 1

    def _start_end(self) -> None:
        with self._starts_cond:
            self._starts -= 1
            self._starts_cond.notify_all()

    def _host_lease_args(self, label: str = HOST_LEASE_LABEL) -> list:
        return ["--lease-pid", str(os.getpid()), "--lease-role", "host", "--lease-by", "host", "--lease-label", label]

    def _start_leased(self, args: list, hold) -> tuple:
        """engine-start with this server's lease, and the hold noted (counted as a start under way,
        so stop() waits for it). `hold(answer)` -> (port, answer to note, computer id or None, chat)
        or None (nothing to note). (answer, taken): taken is True (held), False (the server had let
        go of everything meanwhile: the caller gives the lease back) or None (no engine). The agent
        renews ONE lease per process, so a start can meet a release of that very lease: when one was
        under way, or finished after this start read its mark, the start waits for it and asks the
        agent again - the release may have stopped the engine under it."""
        self._start_begin()
        try:
            for attempt in range(3):
                mark = self.holds.release_mark()
                res = agent.run(args, home=self.state.home)
                if not isinstance(res, dict):
                    return {"error": "The host agent gave no answer."}, None
                if not (res.get("ok") and res.get("port")):
                    return res, None
                h = hold(res)
                if h is None:
                    return res, None
                port, ans, cid, chat = h
                took = self.holds.take(port, ans, cid=cid, chat=chat, mark=mark if attempt < 2 else None)
                if took is not None:
                    return res, took
                self.state.log(f"engine on port {port}: its lease {res.get('lease')} was being given back as this "
                               "start renewed it; asking again once that is done")
                self.holds.wait_released(res.get("lease"), START_WAIT)
            return res, None                      # (not reached: the last try takes it as it is)
        finally:
            self._start_end()

    def _release_hold(self, port, lease, why: str = "") -> dict:
        """Give this server's lease on one engine back (engine-release --lease; the agent stops the
        engine only when no other live lease is left), then forget the engine here (and close its
        door: other computers start it again to use it) unless a start took it again meanwhile.
        When the agent couldn't give it back - it couldn't stop the engine and holds the lease again
        (kept_lease), or it failed - the hold stays and the release is tried again later (60 s,
        doubling up to 15 min); on the way out it is only forgotten. Ends with holds.release_done."""
        res = {"ok": True, "released": False, "stopped": []}
        try:
            if lease:
                res = agent.run(["engine-release", "--lease", str(lease)], home=self.state.home)
                if not isinstance(res, dict):
                    res = {"error": "The host agent gave no answer."}
            self.state.log(f"engine on port {port}: lease {lease} given back ({why or 'done'}): "
                           f"{json.dumps(res)[:300]}")
            kept = any(isinstance(e, dict) and e.get("port") == _int(port) and e.get("kept_lease")
                       for e in res.get("engines") or [])
            failed = bool(res.get("error")) and not res.get("ok")
            with self.holds.cond:
                h = self.holds.by_port.get(_int(port))
                again = h is not None and not h["releasing"]
                if (kept or failed) and h is not None and not again and not self.holds.closed:
                    # The lease is still held (the agent holds it for us again, or never let go): the
                    # hold stays, and the release is tried again later.
                    n = h.get("fails", 0) + 1
                    h["releasing"], h["fails"] = False, n
                    h["warm_until"] = self.holds.now() + min(RELEASE_RETRY * 2 ** (n - 1), RELEASE_RETRY_MAX)
                    self.holds._wake()
                    return res
                if not again:
                    # (Under the lock, so a start that takes this port again after it opens its own door.)
                    self.holds.by_port.pop(_int(port), None)
                    self.proxies.close(_int(port))
                    self._forget_chat(port)
            return res
        finally:
            self.holds.release_done(lease)

    def _forget_chat(self, port) -> None:
        """That port's engine is gone: if it was the host's own chat engine, the next /ollama
        request starts it again."""
        if _int(port) == self._ollama_port:
            self._ollama_url = self._ollama_port = None

    def _release_engines(self) -> None:
        """On the way out: wait (at most START_WAIT) for engine starts still under way, then give
        back every lease this server holds, with no keep-warm. Engines someone else still holds a
        lease on (the owner's open windows, Bootleg Claude) keep running; the rest stop."""
        end = time.monotonic() + START_WAIT
        with self._starts_cond:
            while self._starts > 0:
                left = end - time.monotonic()
                if left <= 0:
                    self.state.log(f"{self._starts} engine start(s) still under way; they give their lease back "
                                   "when they finish")
                    break
                self._starts_cond.wait(min(left, 1.0))
        for port, lease in self.holds.release_all():
            try:
                self._release_hold(port, lease, "the host server is stopping")
            except Exception:  # noqa: BLE001 - keep giving the rest back
                self.state.log(f"engine on port {port}: giving it back failed\n{traceback.format_exc()}")

    def _late_start(self, port, res: dict) -> None:
        """A start that finished after stop() gave everything back: its lease goes back too."""
        lease = res.get("lease")
        self.state.log(f"engine on port {port} started as the server stopped; giving its lease back")
        if lease:
            r = agent.run(["engine-release", "--lease", str(lease)], home=self.state.home)
            self.state.log(f"engine on port {port}: {json.dumps(r)[:300]}")

    def _note_engines(self, rows: list) -> None:
        """Forget held engines that `engines` shows dead, gone, or replaced by another process (their
        leases went with them)."""
        alive = {r.get("port"): r.get("pid") for r in rows if isinstance(r, dict) and r.get("alive")}
        for p in self.holds.ports():
            h = self.holds.get(p)
            if h is None or h["releasing"]:
                continue
            if p not in alive or not _same_pid(h.get("pid"), alive[p]):
                self.holds.forget(p)
                self._forget_chat(p)

    def _sync_engines(self, rows: list) -> None:
        """The agent's `engines` rows, seen: held engines that are gone are forgotten, and the door
        of every image engine that isn't running any more closes."""
        self._note_engines(rows)
        alive = {r.get("port") for r in rows if isinstance(r, dict) and r.get("alive")
                 and (r.get("kind") or IMAGE_KIND) == IMAGE_KIND}
        for p in list(self.proxies.ports()):
            # Its image engine has gone (or a chat engine has that port now): close the door too.
            if p not in alive:
                self.proxies.close(p)
        # The owner's own programs (a Suite window, through their leases) on each card's picture
        # engine: their presence there (docs/gpu-sharing.md 4.8, owner_take).
        owner = {str(r.get("device")) for r in rows if isinstance(r, dict) and r.get("alive") and r.get("device")
                 and (r.get("kind") or IMAGE_KIND) == IMAGE_KIND
                 and any(isinstance(x, dict) and x.get("role") == "owner" and x.get("live", True) is not False
                         for x in r.get("users") or [])}
        self.share.lease_presence(owner)
        # (A broken ComfyUI his window held - an eGPU drop, a blip: once that window has let go, the card is shared
        # again with a fresh one.)
        self._owner_kept_look(rows)

    def engines_fresh(self, card_id="all") -> None:
        """(Give it back, a decision point) when the line takes an engine to be up on a card the owner holds:
        one look at the agent's engines, so one that has gone meanwhile has its door closed (and the line
        knows) before the next turn is offered. Nothing when no held card has an engine."""
        if self.stop_requested.is_set() or not self.share.held_engine_ports(card_id):
            return
        try:
            lst = agent.run(["engines"], home=self.state.home)
            if isinstance(lst, dict) and isinstance(lst.get("engines"), list):
                self._sync_engines(lst["engines"])
        except Exception:  # noqa: BLE001 - Give it back goes ahead either way
            self.state.log(f"give back: looking at the engines failed\n{traceback.format_exc()}")

    def poked(self, note: dict, stop=None) -> None:
        """The agent's poke (another program on this computer took or gave back a lease, or stopped
        an engine - the owner's Stop in the AI Suite): one look at the agent's engines on a short-lived
        thread (pokes arriving meanwhile share it), so an engine that stopped isn't held here, nor
        its door left open, any longer. `stop`: (port, device) of a "stopped" poke the line couldn't
        place - that look also reads the agent's port map: the card's picture engine port (not its chat
        engine's) is the owner's Stop of that card's picture engine (share.owner_stopped)."""
        with self._poke_lock:
            if stop is not None:
                self._poke_stops.append(stop)
            if self._poke_busy:
                self._poke_again = True
                return
            self._poke_busy, self._poke_again = True, False
        threading.Thread(target=self._poke_look, daemon=True, name="poke").start()

    def _poke_look(self) -> None:
        while True:
            try:
                with self._poke_lock:
                    stops, self._poke_stops = self._poke_stops, []
                if not self.stop_requested.is_set():
                    lst = agent.run(["engines"], home=self.state.home)
                    ports = lst.get("ports") if isinstance(lst, dict) and isinstance(lst.get("ports"), dict) else {}
                    for p, dev in stops:
                        if _int(ports.get(IMAGE_KIND + "|" + dev)) == p:
                            self.share.owner_stopped(port=p, card_id=dev)
                    if isinstance(lst, dict) and isinstance(lst.get("engines"), list):
                        self._sync_engines(lst["engines"])
            except Exception:  # noqa: BLE001 - a poke never takes the server down
                self.state.log(f"poke: looking at the engines failed\n{traceback.format_exc()}")
            with self._poke_lock:
                if not self._poke_again or self.stop_requested.is_set():
                    self._poke_busy = self._poke_again = False
                    return
                self._poke_again = False

    def keep_warm_s(self) -> float:
        """How long an engine nobody uses any more is kept ready: the owner's keep_warm_minutes
        (0-30) from <home>/share.json - the same setting the AI Suite reads - else KEEP_WARM_S."""
        try:
            with open(os.path.join(self.state.home, "share.json"), encoding="utf-8") as f:
                v = ((json.load(f) or {}).get("settings") or {}).get("keep_warm_minutes")
            if isinstance(v, (int, float)) and not isinstance(v, bool) and 0 <= v <= 30:
                return float(v) * 60
        except (OSError, ValueError, AttributeError, TypeError):
            pass
        return KEEP_WARM_S

    def _user_engine(self, row: dict, cid: str | None = None) -> bool:
        """Is this (alive) engine one that computer uses through this server (it holds a ref on it:
        its own engine-start, or a request through the engine's proxy)? Only then may that computer
        "stop" it - which lets go of its own use only (G1)."""
        h = self.holds.get(row.get("port")) if cid else None
        return bool(h and self.holds.has_ref(row.get("port"), cid) and _same_pid(h.get("pid"), row.get("pid")))

    def guest_number(self, port: int) -> int:
        """The queue number of another computer's next prompt on that engine: 10^9 and up, so the
        owner's own prompts (ComfyUI numbers them from 0) always run first."""
        with self._eng_lock:
            n = self._guest_seq.get(int(port), 0) + 1
            self._guest_seq[int(port)] = n
        return GUEST_NUMBER + n

    def host_header_ok(self, value: str) -> bool:
        name = _host_name_part(value)
        if not name:
            return False
        if _is_ip(name) or name == "localhost" or (name.endswith(".local") and len(name) > 6):
            return True
        bare = name[:-6] if name.endswith(".local") else name
        own = _clean_text(self.state.host.get("name")).lower()
        return name in self._my_names or bare in self._my_names or (bool(own) and name == own)

    # ------------------------------------------------------------------ views
    def hello(self) -> dict:
        return {"app": APP, "version": HOST_VERSION, "host_id": self.state.host["host_id"],
                "name": self.state.host["name"], "os": self._os, "port": self.port, "code": CODE_STAMP,
                "features": list(HOST_FEATURES), "tls": self.tls.info() if self.tls else None}

    def settings_view(self) -> dict:
        s = self.state.settings()
        res = {"host_id": self.state.host["host_id"], "name": self.state.host["name"], "version": HOST_VERSION,
               "port": self.port, "listen": self.listen,
               "shared_on_network": not _is_loopback(self.listen),
               "discovery": bool(self.discovery), "os": self._os, "code": CODE_STAMP}
        res.update(s)
        res["ollama_own"] = self.own_ollama()     # /ollama goes to the host's own chat engine (not ollama_url)
        res["tls"] = self.tls.info() if self.tls else None
        return res

    def me(self, c: dict) -> dict:
        s = self.state.settings()
        admin = c["role"] == "admin"
        return {"client_id": c["id"], "name": c.get("name"), "role": c["role"], "host_id": self.state.host["host_id"],
                "host_name": self.state.host["name"], "version": HOST_VERSION,
                "allow_client_downloads": bool(s["allow_client_downloads"]),
                "can_download": admin or bool(s["allow_client_downloads"]), "is_owner": admin,
                "share": self.share.me(c["id"])}

    def set_settings(self, upd) -> tuple:
        """PUT /v1/settings (and --name). A new name is saved in the agent's node.json first (its
        info/config answers) and only then in host.json, one rename at a time, so the two never
        disagree; if the agent can't save it, nothing changes."""
        code, clean = self.state.check_settings(upd)
        if code != 200:
            return code, clean
        if "name" not in clean:
            self.state.apply_settings(clean)
        else:
            with self._rename_lock:
                res = agent.run(["config-set", "name", json.dumps(clean["name"])], home=self.state.home)
                if not (isinstance(res, dict) and res.get("ok")):
                    why = res.get("error") if isinstance(res, dict) else None
                    return 503, {"error": "The new name couldn't be saved" + (f": {why}" if why else ".")}
                self.state.apply_settings(clean)
        ans = {"ok": True}
        ans.update(self.settings_view())
        return 200, ans

    def _config_set_name(self, value: str) -> dict:
        """The owner's `config-set name VALUE` through /v1/agent: the same cleaning and checks as a
        rename in Settings, and host.json follows the agent's answer (one rename at a time)."""
        try:
            v = json.loads(value)
        except ValueError:
            v = value                              # the agent takes a plain text name too
        if v is None:
            arg = "null"                           # back to the computer's own name
        else:
            ok, name = _check_setting("name", str(v))
            if not ok:
                return {"error": name}
            arg = json.dumps(name)
        with self._rename_lock:
            res = agent.run(["config-set", "name", arg], home=self.state.home)
            if isinstance(res, dict) and res.get("ok"):
                name = _clean_text(res.get("name")) or self.state.host["name"]
                self.state.apply_settings({"name": name})
        return res if isinstance(res, dict) else {"error": "The host agent gave no answer."}

    def engine_target(self) -> str:
        cfg = agent.run(["config"], home=self.state.home)
        return _listen_host(str(cfg.get("listen") or "127.0.0.1"))

    # ------------------------------------------------------------------ history
    def _history_targets(self) -> tuple:
        """([{group, what, unit, path, how, keep}], skipped, picture engine ports, agent config). how:
        "chats" (a chat folder), "file" (one file), "contents" (everything inside a folder)."""
        try:
            cfg = agent.run(["config"], home=self.state.home)
        except Exception:  # noqa: BLE001 - no ComfyUI folders then, chats still
            cfg = {}
        cfg = cfg if isinstance(cfg, dict) and not cfg.get("error") else {}
        targets, skipped = [], []
        app_dir = os.path.dirname(HERE)
        ollama_dir = os.path.join(os.path.expanduser("~"), ".ollama")
        root = str(cfg.get("comfy_root") or "")
        has_comfy = bool(root) and os.path.isfile(os.path.join(root, "main.py"))
        extra = [str(a) for a in cfg.get("extra_args") or []]
        base = _flag_value(extra, "--base-directory")
        base = os.path.abspath(os.path.expanduser(base)) if base else root
        protect = [("ComfyUI itself", root if has_comfy else ""),
                   ("ComfyUI's models", os.path.join(root, "models") if has_comfy else ""),
                   ("the AI Suite's own files", app_dir if os.path.isfile(os.path.join(app_dir, "gui.py")) else ""),
                   ("this host's own data", self.state.home), ("this host's program", HERE),
                   ("Ollama's models", ollama_dir),
                   # (the owner's models folder, Settings > Where models are kept, and what it holds)
                   ("this host's models", str(cfg.get("models_folder") or "")),
                   ("this host's image models", str(cfg.get("image_models") or "")),
                   ("this host's chat models", str(cfg.get("chat_models") or ""))]

        cd = _chats_dir()
        if cd:
            targets.append({"group": "chats", "what": "Bootleg Claude chats", "unit": "chat", "path": cd,
                            "how": "chats"})
        hist = os.path.join(ollama_dir, "history")
        if os.path.isfile(hist):
            targets.append({"group": "chats", "what": "Ollama's command-line chat history", "unit": "file",
                            "path": hist, "how": "file"})

        engines = []
        if has_comfy:
            out = str(cfg.get("output_dir") or "")
            if not cfg.get("output_custom") and base != root:
                out = os.path.join(base, "output")
            places = [("made", "Pictures, videos and sounds ComfyUI made", out),
                      ("made", "ComfyUI's temporary files", os.path.join(base, "temp"))]
            try:
                for e in sorted(os.scandir(self.state.home), key=lambda e: e.name):
                    if re.fullmatch(r"engine-\d{2,5}", e.name) and e.is_dir(follow_symlinks=False):
                        places.append(("made", "Temporary files of another card's ComfyUI", e.path))
            except OSError:
                pass
            inp = _flag_value(extra, "--input-directory") or os.path.join(base, "input")
            places.append(("uploads", "Pictures people uploaded to work from", os.path.abspath(os.path.expanduser(inp))))
            for group, what, path in places:
                if not path or not os.path.isdir(path):
                    continue
                why = _history_problem(path, protect)
                if why:
                    skipped.append({"group": group, "what": what, "path": path, "why": why})
                    continue
                targets.append({"group": group, "what": what, "unit": "file", "path": path, "how": "contents",
                                "keep": True})
            try:
                lst = agent.run(["engines"], home=self.state.home)
                for r in (lst.get("engines") if isinstance(lst, dict) else None) or []:
                    if isinstance(r, dict) and r.get("kind", "comfy") == "comfy" and r.get("port"):
                        engines.append(int(r["port"]))
            except Exception:  # noqa: BLE001 - the job lists just aren't cleared then
                pass
        return targets, skipped, engines, cfg

    @staticmethod
    def _history_count(t: dict) -> tuple:
        """(count, bytes) of one place: chats for a chat folder, files otherwise."""
        if t["how"] == "file":
            try:
                return 1, os.path.getsize(t["path"])
            except OSError:
                return 0, 0
        if t["how"] == "chats":
            chats = _chat_files(t["path"])
            n = sum(1 for e in chats if e.name.endswith(".json"))
            size = 0
            for e in chats:
                try:
                    size += e.stat(follow_symlinks=False).st_size
                except OSError:
                    pass
            files_dir = os.path.join(t["path"], "files")
            if os.path.isdir(files_dir) and not os.path.islink(files_dir):
                size += _empty_dir(files_dir, False)[1]
            return n, size
        return _empty_dir(t["path"], False, keep=_MARKER_RE.match if t.get("keep") else None)

    @staticmethod
    def _history_remove(t: dict, errors: list) -> tuple:
        """Empty one place for good: (files removed, bytes)."""
        if t["how"] == "file":
            try:
                n = os.path.getsize(t["path"])
                _rm_file(t["path"])
                return 1, n
            except FileNotFoundError:
                return 0, 0
            except OSError as e:
                errors.append(f"{t['path']}: {e.strerror or e}")
                return 0, 0
        if t["how"] == "chats":                                  # (counted in chats, like the view)
            chats = size = 0
            for e in _chat_files(t["path"]):
                try:
                    n = e.stat(follow_symlinks=False).st_size
                    _rm_file(e.path)
                    chats += e.name.endswith(".json")
                    size += n
                except OSError as ex:
                    errors.append(f"{e.path}: {ex.strerror or ex}")
            files_dir = os.path.join(t["path"], "files")       # the pictures attached in chats
            if os.path.islink(files_dir):
                try:
                    _rm_link(files_dir)
                except OSError:
                    pass
            elif os.path.isdir(files_dir):
                size += _empty_dir(files_dir, True, errors)[1]
                try:
                    os.rmdir(files_dir)
                except OSError:
                    pass
            return chats, size
        return _empty_dir(t["path"], True, errors, keep=_MARKER_RE.match if t.get("keep") else None)

    def history_view(self) -> dict:
        """GET /v1/history: what "Delete all history" would delete on this computer."""
        targets, skipped, engines, _cfg = self._history_targets()
        groups = {
            "chats": {"key": "chats", "title": "Chats", "default": HISTORY_DEFAULT["chats"], "items": [],
                      "engines": 0, "note": None if _chats_dir() else
                      "Bootleg Claude doesn't run from this computer's AI Suite folder, so its chats aren't kept "
                      "here: they stay on the computer that runs it."},
            "made": {"key": "made", "title": "Pictures, videos and sounds made here",
                     "default": HISTORY_DEFAULT["made"], "items": [], "engines": len(engines),
                     "note": None if (_cfg.get("comfy_root") and os.path.isfile(os.path.join(str(_cfg.get("comfy_root")), "main.py")))
                     else "ComfyUI isn't set up on this computer, so nothing is made here."},
            "uploads": {"key": "uploads", "title": "Pictures uploaded to work from",
                        "default": HISTORY_DEFAULT["uploads"], "items": [], "engines": 0,
                        "note": "Off unless you tick it: ComfyUI keeps the pictures people start from here, and "
                                "masks or reference pictures you put there yourself."},
        }
        for t in targets:
            n, size = self._history_count(t)
            groups[t["group"]]["items"].append({"what": t["what"], "path": t["path"], "count": n,
                                                "unit": t["unit"], "bytes": size})
        return {"groups": [groups[g] for g in HISTORY_GROUPS], "skipped": skipped}

    def history_delete(self, body) -> tuple:
        """POST /v1/history/delete {groups: [...], confirm: "delete"}."""
        if not isinstance(body, dict) or body.get("confirm") != "delete":
            return 400, {"error": 'Send {"groups": ["chats", "made"], "confirm": "delete"}.'}
        picked = body.get("groups")
        if (not isinstance(picked, list) or not picked
                or any(not isinstance(g, str) or g not in HISTORY_GROUPS for g in picked)):
            return 400, {"error": "Say what to delete: chats, made and/or uploads."}
        if not HISTORY_LOCK.acquire(blocking=False):
            return 409, {"error": "History is already being deleted from another window. Open Settings again "
                                  "when that's done to see what's left."}
        try:
            targets, _skipped, engines, cfg = self._history_targets()
            removed = {g: {"chats": 0, "files": 0, "bytes": 0} for g in picked}
            errors: list = []
            for t in targets:
                if t["group"] not in picked:
                    continue
                f, n = self._history_remove(t, errors)
                removed[t["group"]]["chats" if t["unit"] == "chat" else "files"] += f
                removed[t["group"]]["bytes"] += n
            cleared = 0
            if "made" in picked and engines:
                target = _listen_host(str(cfg.get("listen") or "127.0.0.1"))
                for port in engines:
                    st, _ans = _engine_call(target, port, "POST", "/history", {"clear": True})
                    if st == 200:
                        cleared += 1
            self.state.log("history deleted by the owner: " + ", ".join(
                f"{g} {v['chats']} chats {v['files']} files ({v['bytes']} bytes)" for g, v in removed.items())
                + (f"; {cleared} job list(s) cleared" if cleared else "")
                + (f"; {len(errors)} couldn't be deleted" if errors else ""))
            return 200, {"ok": True, "removed": removed, "engines_cleared": cleared,
                         "errors": errors[:20], "error_count": len(errors), "view": self.history_view()}
        finally:
            HISTORY_LOCK.release()

    # ------------------------------------------------------------------ agent
    def agent_request(self, c: dict, args) -> tuple:
        """(HTTP status, answer) for POST /v1/agent. Agent failures are 200 + {"error"} (as on
        the command line); refusals by role are 403."""
        if not isinstance(args, list) or not args or len(args) > 64:
            return 400, {"error": 'Send {"args": ["command", ...]}.'}
        clean = []
        for a in args:
            if isinstance(a, bool) or not isinstance(a, (str, int, float)):
                return 400, {"error": "Every argument must be text or a number."}
            a = str(a)
            if len(a) > 8192 or "\x00" in a:
                return 400, {"error": "An argument is too long."}
            clean.append(a)
        cmd = clean[0]
        if cmd.startswith("_") or cmd.startswith("-") or any(a == "--home" or a.startswith("--home=") for a in clean):
            return 403, {"error": "That isn't available through the host."}
        admin = c["role"] == "admin"
        try:
            opts, pos = _agent_opts(clean[1:], lenient=admin)
        except agent.AgentError as e:
            return 200, {"error": str(e)}
        port = opts.get("--port")
        if port is not None:
            # ASCII digits only ("²".isdigit() is True, but int("²") fails).
            if not re.fullmatch(r"[0-9]{1,5}", str(port)):
                return 200, {"error": "--port must be a number."}
            port = int(port)
        if opts.get("--b64") == "-":
            # The agent would read the text from standard input: this server's own.
            return 200, {"error": "Send the text itself with --b64 (base64), or use PUT /v1/store/<name>; "
                                  "'-' (standard input) isn't available through the host."}
        kind = opts.get("--kind") or IMAGE_KIND
        offset = int(self.state.settings()["proxy_offset"])
        if not admin:
            downloads = bool(self.state.settings()["allow_client_downloads"])
            if cmd in DOWNLOAD_CMDS and not downloads:
                return 403, {"error": "The host's owner has turned off downloads from other computers."}
            if cmd not in USER_CMDS and cmd not in DOWNLOAD_CMDS:
                return 403, {"error": MSG_OWNER}
            if any(k in opts for k in LEASE_OPTS):
                # Leases tie an engine to a process on the host itself: this server holds one for
                # every other computer (and their own use is a ref, kept here).
                return 403, {"error": MSG_OWNER}
            if cmd in ("engine-start", "engine-stop", "engine-release") and kind != IMAGE_KIND:
                # A chat engine would get a raw door past /ollama's owner-only model downloads and
                # removals (on a Mac it is the Ollama app itself).
                return 403, {"error": MSG_CHAT_ENGINE}
            if cmd in ("add", "install"):
                # The host would fetch the address itself: never a LAN or loopback one for a guest.
                links = ([pos[0]] if cmd == "add" and pos else []) + [p for p in pos if "://" in p or p.startswith("//")]
                if any(not download_url_ok(u) for u in links):
                    return 403, {"error": MSG_DL_SITE}
            if cmd in ("engine-stop", "engine-release"):
                return self._user_engine_stop(c, opts, port, release=cmd == "engine-release")
            if "--refresh" in opts and cmd in USER_REFRESH:
                now = time.time()
                if now - self._refreshed.get(cmd, 0) < USER_REFRESH[cmd]:
                    clean = [a for a in clean if a != "--refresh"]      # just re-checked: use that
                else:
                    self._refreshed[cmd] = now
        if cmd == "engine-start":
            if kind == IMAGE_KIND and port is not None and not 1024 <= port <= 65535 - offset:
                return 200, {"error": f"--port must be between 1024 and {65535 - offset}."}
            # (Counted as a start under way from here - the line's look at the cards included -, so the
            # engines answer's starts_under_way shows it and a restart of this server waits for it.)
            self._start_begin()
            try:
                if not admin and kind == IMAGE_KIND:
                    # The line first (docs/gpu-sharing.md 5.2): a place in line for that card; the engine
                    # starts (or is adopted) only when the card is free or theirs, or already running.
                    code, ans = self.share.engine_start_check(c["id"], opts.get("--device"))
                    if code is not None:
                        return code, ans
                    if ans and not opts.get("--device"):
                        clean = clean + ["--device", str(ans)]
                    res = self._engine_start(c, clean, kind, any(k in opts for k in LEASE_OPTS))
                    if res.get("_status") is not None:
                        status = res.pop("_status")
                        return status, res        # (409 "sharing": the owner is gaming on that card)
                    if not res.get("ok") and res.get("error") and not self.stop_requested.is_set():
                        # (docs 8.12: the engine failing to start for the person whose turn it is - twice in
                        # a row - puts the card in "error"; their time is owed. A start on a port of the
                        # computer's own choosing that fails isn't the card's fault: not counted.)
                        self.share.engine_failed(c["id"], opts.get("--device") or ans, res.get("error"),
                                                 count=res.get("error") != MSG_SHUTTING and port is None)
                    return 200, res
                return 200, self._engine_start(c, clean, kind, any(k in opts for k in LEASE_OPTS))
            finally:
                self._start_end()
        if cmd == "config-set" and len(pos) == 2 and pos[0] == "name":
            return 200, self._config_set_name(pos[1])
        if cmd == "engine-release" and not opts.get("--lease") and not opts.get("--lease-name") and (
                port is not None or opts.get("--device")):
            # The owner's key letting go of an engine by --port / --device (a window closed on a computer
            # that uses the owner's key over the network): only that use (its ref) ends, like another
            # computer's - never a forced stop of everyone's work.
            return self._user_engine_stop(c, opts, port, release=True)
        if cmd in ("engine-release", "engine-sweep") and opts.get("--lease") and \
                str(opts.get("--lease")) in {h for h in (self.holds.lease_of(p) for p in self.holds.ports()) if h}:
            # (The owner giving back this server's own lease: done the way the server does it.)
            p = next(p for p in self.holds.ports() if self.holds.lease_of(p) == str(opts.get("--lease")))
            lease = self.holds.give_back(p)
            return 200, self._release_hold(p, lease, "the owner gave it back") if lease else {
                "ok": True, "released": True, "stopped": [], "still_used_by": [], "warm_until": None}
        res = agent.run(clean, home=self.state.home)
        if not isinstance(res, dict):
            res = {"error": "The host agent gave no answer."}
        if cmd in ("engine-stop", "engine-release", "engine-sweep"):
            self._after_stop(res, cmd, opts.get("--device") if kind == IMAGE_KIND else None)
        elif cmd == "engines" and isinstance(res.get("engines"), list):
            self._sync_engines(res["engines"])
            names = None
            for r in res["engines"]:
                if not isinstance(r, dict):
                    continue
                image = (r.get("kind") or IMAGE_KIND) == IMAGE_KIND
                r["proxy_port"] = self.proxies.port_for(r.get("port")) if (image and r.get("port")) else None
                # (An adopted chat engine is the Mac's Ollama app: the agent never stops it.)
                r["can_stop"] = (admin and not (not image and r.get("adopted"))) or bool(
                    image and r.get("alive") and self._user_engine(r, c["id"]))
                # Which computers use it through this server (the agent's users[] says which
                # programs on this computer hold it): the owner sees their names, others only
                # themselves.
                ids = self.holds.users(r.get("port")) if r.get("port") is not None else []
                if names is None:
                    with self.state.lock:
                        names = {x["id"]: (x.get("name"), x.get("role")) for x in self.state.clients}
                # ("owner": the host owner's key, used through the door from some computer)
                r["guests"] = [{"id": i if admin else None,
                                "name": names.get(i, (None,))[0] if (admin or i == c["id"]) else None,
                                "you": i == c["id"], "owner": names.get(i, (None, None))[1] == "admin"} for i in ids]
                if not admin and isinstance(r.get("users"), list):
                    # (other computers see which kinds of program hold it, not the owner's window titles)
                    r["users"] = [{k: u.get(k) for k in ("role", "by", "live") if k in u}
                                  for u in r["users"] if isinstance(u, dict)]
                r["host_holds"] = self.holds.held(r.get("port"))
                r["host_warm_until"] = self.holds.warm_until(r.get("port"))
            # (Engine-starts through this server still under way - one may not have reached the agent's
            # records yet: whoever wants to restart this server knows it is in use.)
            with self._starts_cond:
                res["starts_under_way"] = self._starts
        elif cmd in ("info", "config") and "error" not in res:
            res["host"] = self.me(c)
        return 200, res

    def _after_stop(self, res: dict, cmd: str = "engine-stop", device=None) -> None:
        """Engines a stop / release / sweep ended (the owner's, through /v1/agent): their doors close and
        this server forgets them. The line never starts one the owner stopped (or let go of) again by
        itself - by its port, and with `device` (engine-stop --device, a picture engine) every engine of
        that card, one still starting too (its port isn't the card's yet). An engine-stop by --port (or
        --all) of a port no card has here - an engine still starting that is the card's first this session,
        so the line can't know its port yet - has its card found by one look at the agent's port map (the
        "comfy|<device>" ports, which the agent writes as it starts one). A sweep isn't his Stop: it ends
        engines nobody held any more, and a turn that needs one gets it started again, as after a crash."""
        mine = cmd != "engine-sweep"
        if mine and cmd == "engine-stop" and device and not res.get("error"):
            self.share.owner_stopped(card_id=str(device))
        devs = None
        for p in res.get("stopped") or []:
            try:
                p = int(p)
            except (TypeError, ValueError):
                continue
            if mine:
                dev = None
                if cmd == "engine-stop" and not device and self.share.card_of_port(p) is None:
                    if devs is None:
                        devs = self._image_port_devices()
                    dev = devs.get(p)
                self.share.owner_stopped(port=p, card_id=dev)
            self.proxies.close(p)
            self.holds.forget(p)
            self._forget_chat(p)

    def _image_port_devices(self) -> dict:
        """{port: device} of the picture engines' ports in the agent's records (`engines` "ports": the port
        each card's engine has - or is being started on). One look; {} when it can't be read."""
        try:
            lst = agent.run(["engines"], home=self.state.home)
        except Exception:  # noqa: BLE001 - the Stop itself is done; only its card isn't known
            self.state.log(f"engine stop: couldn't look at the engines\n{traceback.format_exc()}")
            return {}
        ports = lst.get("ports") if isinstance(lst, dict) and isinstance(lst.get("ports"), dict) else {}
        out = {}
        for k, v in ports.items():
            if isinstance(k, str) and k.startswith(IMAGE_KIND + "|") and isinstance(_int(v), int):
                out[_int(v)] = k.split("|", 1)[1]
        return out

    # ------------------------------------------------------------------ chat use
    def chat_begin(self, model: str, cid: str) -> None:
        with self._chat_lock:
            u = self._chat.setdefault(model, {"active": {}, "last": {}})
            u["active"][cid] = u["active"].get(cid, 0) + 1
            u["last"][cid] = time.monotonic()

    def chat_end(self, model: str, cid: str) -> None:
        with self._chat_lock:
            u = self._chat.setdefault(model, {"active": {}, "last": {}})
            n = u["active"].get(cid, 0) - 1
            if n > 0:
                u["active"][cid] = n
            else:
                u["active"].pop(cid, None)
            now = u["last"][cid] = time.monotonic()
            for m in list(self._chat):            # (forget models nobody used for a long time)
                v = self._chat[m]
                v["last"] = {k: t for k, t in v["last"].items() if now - t < 3600 or v["active"].get(k)}
                if not v["last"] and not v["active"]:
                    del self._chat[m]

    def _chat_busy(self, u: dict, cid: str, now: float) -> bool:
        return any(n > 0 for k, n in u["active"].items() if k != cid) or any(
            now - t < CHAT_RECENT for k, t in u["last"].items() if k != cid)

    def chat_others(self, model: str, cid: str) -> bool:
        """Is another computer answering with this model, or did it use it in the last CHAT_RECENT s?"""
        with self._chat_lock:
            u = self._chat.get(model)
            return bool(u) and self._chat_busy(u, cid, time.monotonic())

    def chat_other_model_busy(self, model: str, cid: str) -> bool:
        """Is another computer answering with (or did it just use) a DIFFERENT model?"""
        with self._chat_lock:
            now = time.monotonic()
            return any(m != model and self._chat_busy(u, cid, now) for m, u in self._chat.items())

    def chat_loaded(self, model: str, url: str) -> bool:
        """Is that model loaded in Ollama now? One GET /api/ps (False when it can't be told)."""
        try:
            base = urllib.parse.urlsplit(url)
            https = base.scheme == "https"
            cls = http.client.HTTPSConnection if https else http.client.HTTPConnection
            conn = cls(base.hostname or "127.0.0.1", base.port or (443 if https else 80), timeout=OLLAMA_CONNECT)
            try:
                conn.request("GET", base.path.rstrip("/") + "/api/ps", headers={"User-Agent": APP})
                r = conn.getresponse()
                data = json.loads(r.read(1024 * 1024).decode("utf-8")) if r.status == 200 else {}
            finally:
                conn.close()
            names = {_model_key(m.get("name") or m.get("model")) for m in (data.get("models") or [])
                     if isinstance(m, dict)}
            return model in names
        except (OSError, http.client.HTTPException, ValueError, AttributeError, UnicodeDecodeError):
            return False

    # ------------------------------------------------------------------ chat engine
    def own_ollama(self) -> bool:
        """Does /ollama go to this host's own chat engine? On Windows and Linux while ollama_url is
        the default (the Ollama app's 11434 isn't used there: chat runs on the card the host's
        settings give it). On macOS the default is the Ollama app (the agent adopts it); an address
        the owner set is used as it is."""
        return not self._mac and self.state.settings()["ollama_url"] == DEFAULT_SETTINGS["ollama_url"]

    def ollama_base(self, failed: str | None = None) -> tuple:
        """(base URL, None) for /ollama, or (None, plain-English reason); see ollama_target.
        `failed`: that address refused the connection."""
        gen = self._ollama_gen if (failed is not None and failed == self._ollama_url) else None
        url, why, _gen = self.ollama_target(gen if failed is not None else None)
        return url, why

    def ollama_target(self, failed_gen: int | None = None) -> tuple:
        """(base URL, None, generation) for /ollama, or (None, plain-English reason, generation).
        The ollama_url setting, unless own_ollama(): then the host's own chat engine - started
        through the agent once (engine-start --kind ollama with this server's lease: --lease-pid
        <this process> --lease-role host --lease-by host; one start at a time) and held while the
        server runs; on the way out the lease is given back (the engine stops unless another program,
        such as Bootleg Claude, holds a lease on it too). `failed_gen`: the engine of that generation
        refused the connection (stopped, or died): it is started again ONCE for all the requests
        that failed with it - also when it comes back on the same port."""
        if not self.own_ollama():
            return self.state.settings()["ollama_url"], None, 0
        with self._ollama_lock:
            if self._ollama_url and (failed_gen is None or failed_gen != self._ollama_gen):
                return self._ollama_url, None, self._ollama_gen   # running (or started again just now)
            if self._ollama_url and failed_gen == self._ollama_gen:
                self.holds.forget(self._ollama_port)          # (its lease went with it)
            self._ollama_url = self._ollama_port = None
            err = self._ollama_err
            if err and time.monotonic() - err[0] < OLLAMA_RETRY:
                return None, err[1], self._ollama_gen         # it just failed: don't start one per request
            if self.stop_requested.is_set():
                return None, MSG_SHUTTING, self._ollama_gen
            def hold(r):
                p = r.get("port")
                if type(p) is not int or not 0 < p < 65536:
                    return None
                return p, dict(r, kind=r.get("kind") or "ollama"), None, True
            res, took = self._start_leased(["engine-start", "--kind", "ollama"] + self._host_lease_args(CHAT_LEASE_LABEL),
                                           hold)
            port = res.get("port")
            if not (res.get("ok") and type(port) is int and 0 < port < 65536):
                why = res.get("error") or "The host agent gave no answer."
                self.state.log(f"chat engine: couldn't start: {str(why)[:300]}")
                msg = f"This host's chat engine couldn't start. {why}"
                self._ollama_err = (time.monotonic(), msg)
                return None, msg, self._ollama_gen
            ok, url = _check_setting("ollama_url", str(res.get("url") or ""))
            if not ok:
                url = f"http://127.0.0.1:{port}"  # (where the agent's chat engines always listen)
            self.proxies.close(port)              # (no door for a chat engine: a stale image one goes)
            if not took:
                self._late_start(port, res)       # the server let go of everything while it started
                return None, MSG_SHUTTING, self._ollama_gen
            self._ollama_gen += 1
            self._ollama_url, self._ollama_port, self._ollama_err = url, port, None
            self.state.log(f"chat engine for /ollama: {url} (pid {res.get('pid')}, device {res.get('device')}"
                           f"{', already running' if res.get('already') or res.get('adopted') else ''}, "
                           f"lease {res.get('lease')})")
            return url, None, self._ollama_gen

    def _user_engine_stop(self, c: dict, opts: dict, port, release: bool = False) -> tuple:
        """engine-stop from a computer that isn't the owner: --port and/or --device (never --all).
        It only lets go of that computer's own use (its ref, docs/gpu-sharing.md 5.2): other
        computers' work and the owner's windows carry on, and the engine stops only once nobody
        holds it (after the keep-warm). Only engines that computer uses through this server (G1).
        Answer: {"ok", "stopped": [ports], "released": true, "still_running": bool, "others_using":
        bool (other computers still use it through this server)} - no "message", so a client from
        before leases reads it as stopped.

        `release` (engine-release --port / --device, from any computer, the owner's key too): the
        same letting go, answered the agent's way - {"ok", "released", "count", "stopped": [ports
        that really stopped], "still_running", "others_using"}; an engine that computer doesn't use
        (any more) is no error: {"ok": true, "released": false, "count": 0, "stopped": [], "note"}."""
        verb = "let go of" if release else "stop"
        if "--all" in opts:
            if release:
                return 200, {"error": "Say which engine to let go of: --port N or --device ID (--all goes with "
                                      "--lease-name)."}
            return 403, {"error": "Only the host's owner can stop every engine at once."}
        device = opts.get("--device")
        if port is None and not device:
            return 200, {"error": f"Say which engine to {verb}: --device ID or --port N."}
        cid = c["id"]
        kind = opts.get("--kind") or IMAGE_KIND
        not_held = {"ok": True, "released": False, "count": 0, "stopped": [],
                    "note": "This computer isn't using that engine through this host (any more)."}
        # Every engine the request names (by --port, or by --device) must be one this computer uses.
        matches = []
        for p in self.holds.ports():
            h = self.holds.get(p)
            if h is None or h["releasing"] or (h["kind"] or IMAGE_KIND) != IMAGE_KIND:
                continue
            if (port is not None and p == port) or (device and h["device"] == device and kind == IMAGE_KIND):
                matches.append(p)
        if release:
            # (Letting go never touches anyone else's use: engines it doesn't hold are passed over.)
            mine = [p for p in matches if self.holds.has_ref(p, cid)]
            if not mine:
                return 200, not_held
            return 200, self._let_go(cid, mine, release=True)
        if any(not self.holds.has_ref(p, cid) for p in matches):
            return 403, {"error": MSG_OWNER_ENGINE}
        mine = list(matches)
        if not mine or (port is not None and port not in mine):
            lst = agent.run(["engines"], home=self.state.home)
            rows = lst.get("engines") if isinstance(lst, dict) else None
            if not isinstance(rows, list):
                return 200, {"error": (lst.get("error") if isinstance(lst, dict) else None)
                             or "The host agent gave no answer."}
            self._note_engines(rows)
            if any(isinstance(r, dict) and r.get("alive") and r.get("port") not in mine and (
                    (port is not None and r.get("port") == port)
                    or (device and r.get("device") == device and (r.get("kind") or IMAGE_KIND) == kind))
                   for r in rows):
                return 403, {"error": MSG_OWNER_ENGINE}       # (one it names isn't this computer's to stop)
            mine = [p for p in mine if self.holds.has_ref(p, cid)]
            if not mine:
                return 200, {"error": f"There's no engine running {f'on port {port}' if port is not None else 'on that card'} "
                                      "on this host."}
        return 200, self._let_go(cid, mine)

    def _let_go(self, cid: str, ports: list, release: bool = False) -> dict:
        """That computer is done with these engines (it holds a ref on each): its refs go; an engine
        nobody holds any more is kept ready (keep-warm) or given back at once. The answer of
        _user_engine_stop. (Not _after_stop: the door stays open for whoever still uses the engine.)"""
        still, others, stopped = True, False, []
        for p in ports:
            # (The line first: a waiting place is given up, a turn with nothing left of it ends - so
            # the engine's hold sees whether the line still needs it.)
            self.share.engine_let_go(cid, p)
            had, now, lease = self.holds.drop_ref(p, cid)
            self.state.log(f"engine on port {p}: {cid} is done with it"
                           + ("; nobody else uses it" if now else ""))
            if had and now:
                res = self._release_hold(p, lease, "its last user let go")
                if p in [_int(x) for x in res.get("stopped") or []]:
                    still = False
                    stopped.append(p)
            elif any(u != cid for u in self.holds.users(p)):
                others = True                     # (another computer - not this one's own open tab)
        if release:
            return {"ok": True, "released": True, "count": len(ports), "stopped": sorted(stopped),
                    "still_running": still, "others_using": others}
        return {"ok": True, "stopped": sorted(ports), "released": True, "still_running": still, "others_using": others}

    def _engine_start(self, c: dict, args: list, kind: str = IMAGE_KIND, owned: bool = False) -> dict:
        """engine-start through the agent. Unless the owner names a lease of their own (`owned`:
        --lease-* / --owner-pid, passed on as given), the start carries this server's lease, and
        the computer asking gets a ref on the engine (its use, kept here; docs/gpu-sharing.md
        5.2) - also on an engine that was already running. An image engine gets its engine proxy;
        a chat engine (owner only) never does: it is used through /ollama, and is held while the
        server runs. An image engine whose proxy can't open is let go of again at once (nobody
        could reach it; the agent stops it unless someone else holds it)."""
        if self.stop_requested.is_set():
            return {"error": MSG_SHUTTING}
        mine = not owned

        def is_image(r) -> bool:
            return kind == IMAGE_KIND and (r.get("kind") or IMAGE_KIND) == IMAGE_KIND

        took = None
        if mine:
            res, took = self._start_leased(
                list(args) + self._host_lease_args(HOST_LEASE_LABEL if kind == IMAGE_KIND else CHAT_LEASE_LABEL),
                lambda r: (int(r["port"]), dict(r, kind=r.get("kind") or kind), c["id"] if is_image(r) else None,
                           not is_image(r)))
        else:
            res = agent.run(args, home=self.state.home)
            res = res if isinstance(res, dict) else {"error": "The host agent gave no answer."}
        if not (res.get("ok") and res.get("port")):
            return res
        port = int(res["port"])
        image = is_image(res)
        if mine:
            if not took:
                self._late_start(port, res)
                return {"error": MSG_SHUTTING}
            res = {k: v for k, v in res.items() if k != "lease"}   # (this server's; never the caller's to give back)
            if c["role"] != "admin" and isinstance(res.get("users"), list):
                res["users"] = [{k: u.get(k) for k in ("role", "by") if k in u} for u in res["users"] if isinstance(u, dict)]
        if not image:
            self.proxies.close(port)              # (a door left from an image engine that had this port)
            return res
        if not mine:
            # The owner's own program, under its own lease: it reaches the engine directly. A door
            # opens only for engines this server holds (other computers get one through their own start).
            return res
        try:
            # (By its card too: a door kept open for that card's line leads to this engine now.)
            res["proxy_port"] = self.proxies.ensure(port, card=res.get("device"))
        except OSError as e:
            offset = int(self.state.settings()["proxy_offset"])
            self.state.log(f"engine proxy for port {port} failed: {e}")
            why = f"this host couldn't open network port {port + offset} for it ({getattr(e, 'strerror', None) or e})"
            busy = "Another program may be using that port."
            if not mine:
                return {"error": f"ComfyUI is running, but {why}. {busy}", "port": port}
            had, now, lease = self.holds.drop_ref(port, c["id"])
            if not now:
                h = self.holds.get(port)
                if h is not None and (h["refs"] or any(h["conns"].values()) or h["chat"]):
                    return {"error": f"ComfyUI is running, but {why}. {busy}", "port": port}   # (others use it)
                lease = self.holds.give_back(port)        # (no keep-warm: nobody could reach it)
            stop = self._release_hold(port, lease, "its door couldn't open")
            stopped = port in [_int(x) for x in stop.get("stopped") or []]
            self.state.log(f"engine on port {port} {'stopped again' if stopped else 'let go of'} (no proxy)")
            if res.get("already"):                # running before this call: whoever else holds it keeps it
                return {"error": f"ComfyUI is running, but {why}. {busy}", "port": port}
            if stopped:
                return {"error": f"ComfyUI started, but {why}, so it was stopped again. {busy}", "port": port,
                        "stopped": True}
            if stop.get("error") or stop.get("message"):
                return {"error": f"ComfyUI started, but {why}. {busy} It couldn't be stopped just now; it stops when "
                                 "the host server stops.", "port": port, "stopped": False}
            return {"error": f"ComfyUI started, but {why}. {busy} It keeps running for the other programs using it.",
                    "port": port, "stopped": False}
        try:
            # (Who started it: the owner's own start - his key, a "counts as me" computer - during Gaming or
            # after his own Stop is his; anyone else's is given back at once, share.engine_up.)
            self._door_opened(res.get("device"), port, res["proxy_port"],
                              by=share.OWNER_ID if c["role"] == "admin" else c["id"])
        except Exception:  # noqa: BLE001 - the line not knowing the engine never fails the start
            self.state.log(f"engine on port {port}: the line couldn't take it\n{traceback.format_exc()}")
        if not self.share.turns or c["role"] == "admin":
            return res
        refused = self.share.gaming_refusal(c["id"], res.get("device"))
        if refused is not None:
            # (The owner pressed Gaming while this start was under way: the line gives the engine back at
            # once - engine_up - and this computer waits in line, as a start asked during Gaming would.)
            self.state.log(f"engine on port {port}: started as the owner pressed Gaming; given back")
            return dict(refused, _status=409)
        sharing = self.share.ticket_brief(c["id"], res.get("device"))
        if sharing is not None:
            res["sharing"] = sharing
        return res


# ================================================================================= main
def _already_running(st: State):
    pid, port = st.host.get("pid"), st.host.get("port")
    if not pid or pid == os.getpid() or not port or not agent.pid_alive(pid):
        return None
    addr = _listen_host(str(st.host.get("listen") or "127.0.0.1"))
    addr = f"[{addr}]" if ":" in addr else addr
    ans = agent._local_json(f"http://{addr}:{port}/v1/hello", 2.0)
    if isinstance(ans, dict) and ans.get("host_id") == st.host.get("host_id"):
        return {"pid": pid, "port": port}
    return None


def _say(obj: dict) -> None:
    try:
        sys.stdout.write(json.dumps(obj) + "\n")
        sys.stdout.flush()
    except Exception:  # noqa: BLE001 - no console (pythonw, closed pipe): nothing to tell
        pass


def _install_stop_handlers(server: HostServer):
    def on_signal(signum, frame):
        server.stop_requested.set()

    for name in ("SIGINT", "SIGTERM", "SIGBREAK"):
        sig = getattr(signal, name, None)
        if sig is not None:
            try:
                signal.signal(sig, on_signal)
            except (OSError, ValueError):
                pass
    if not IS_WIN:
        return None
    try:                                   # closing the console window, logging off, shutting down
        import ctypes
        from ctypes import wintypes
        proto = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.DWORD)

        def on_console(event):
            if event in (2, 5, 6):         # CTRL_CLOSE_EVENT, CTRL_LOGOFF_EVENT, CTRL_SHUTDOWN_EVENT
                server.stop("window closed")
                return True
            return False                   # Ctrl+C / Ctrl+Break: Python's own handler → on_signal

        cb = proto(on_console)
        ctypes.windll.kernel32.SetConsoleCtrlHandler(cb, True)
        return cb                          # keep a reference, or the callback is freed
    except Exception:  # noqa: BLE001
        return None


class _ArgParser(argparse.ArgumentParser):
    """Bad command-line arguments give the usual one JSON line on stdout and exit 1."""

    def error(self, message):
        _say({"error": f"Bad command line for host.py: {message}."})
        sys.exit(1)


def main(argv=None) -> int:
    ap = _ArgParser(prog="host.py", description="AI host server (LAN).")
    ap.add_argument("--home", default=None, help="host state folder (default ~/ai-host)")
    ap.add_argument("--port", type=int, default=DEFAULT_PORT)
    ap.add_argument("--listen", default="127.0.0.1", help="address to listen on (0.0.0.0 = the network)")
    ap.add_argument("--name", default=None, help="this host's name as clients see it")
    ap.add_argument("--discovery-port", type=int, default=DISCOVERY_PORT, help="UDP port for discovery (0 = off)")
    ap.add_argument("--parent-pid", type=int, default=None, help="stop when this process exits")
    ap.add_argument("--print-admin-token", action="store_true", help="print the owner key as JSON and exit")
    a = ap.parse_args(argv)
    try:
        st = State(a.home)
    except Exception as e:  # noqa: BLE001
        _say({"error": f"The host's folder couldn't be set up ({e})."})
        return 1
    if a.print_admin_token:
        _say({"token": st.admin_token, "host_id": st.host["host_id"], "name": st.host["name"],
              "port": int(st.host.get("port") or a.port), "home": st.home})
        return 0
    try:
        listen = str(ipaddress.ip_address(a.listen.strip("[]")))
    except ValueError:
        _say({"error": "--listen must be an IP address such as 127.0.0.1 or 0.0.0.0."})
        return 1
    if not 0 <= a.port <= 65535 or not 0 <= a.discovery_port <= 65535:
        _say({"error": "Ports must be between 0 and 65535."})
        return 1
    if a.name is not None:                 # checked now, applied only once this server is running
        code, ans = st.check_settings({"name": a.name})
        if code != 200:
            _say(ans)
            return 1
    running = _already_running(st)
    if running:
        _say({"error": f"This host server is already running (port {running['port']}).", "already_running": True,
              "port": running["port"], "pid": running["pid"]})
        return 1
    server = HostServer(st, listen, a.port, a.discovery_port or None, a.parent_pid)
    try:
        server.start()
    except OSError as e:
        _say({"error": f"Port {a.port} is already in use on this computer (or can't be used), so the host server "
                       f"couldn't start ({getattr(e, 'strerror', None) or e})."})
        return 1
    keep = _install_stop_handlers(server)  # noqa: F841 - must stay referenced
    warning = None
    if a.name is not None:
        code, ans = server.set_settings({"name": a.name})
        if code != 200:
            warning = ans.get("error")
            st.log(f"--name: {warning}")
    local = _listen_host(listen)
    ready = {"ok": True, "app": APP, "version": HOST_VERSION, "code": CODE_STAMP, "host_id": st.host["host_id"],
             "name": st.host["name"], "listen": listen, "port": server.port, "pid": os.getpid(), "home": st.home,
             "discovery_port": server.discovery.port if server.discovery else None,
             "discovery_error": server.discovery_error,
             "admin_url": f"http://{f'[{local}]' if ':' in local else local}:{server.port}/admin"}
    if warning:
        ready["warning"] = warning
    _say(ready)
    try:
        while not server.stopped.wait(0.5):
            if server.stop_requested.is_set():
                server.stop()
    except KeyboardInterrupt:
        server.stop("Ctrl+C")
    return 0


if __name__ == "__main__":
    sys.exit(main())
