# AI Suite: network encryption audit (2026-11-23)

**Question:** can anyone on the network see what computers send each other (chat, pictures, keys,
pairing codes) by capturing packets, instead of only through the app with the right key?

**Answer after today's changes:** no. Every connection between two computers is now either TLS
(the host server and its card doors) or SSH (the PC ↔ Mac Studio link). Plain http is left only
inside one computer (127.0.0.1), where no packet crosses the network. Tested with a recording
"sniffer" placed between a client and a host (results below).

## Every connection, before and after

| # | Connection | Who uses it | Before | Now |
|---|---|---|---|---|
| 1 | Host API, TCP 47800 (pairing, settings, chat via `/ollama`, stored texts) | AI Suite, Bootleg Claude, browsers | **plain http** on the network | **TLS** from other computers; plain http from the network is redirected (GET) or refused |
| 2 | Card doors, TCP 9188+ (ComfyUI pages, pictures, uploads, WebSockets) | AI Suite windows, browsers | **plain http/ws** on the network | **TLS** from other computers; same redirect/refusal |
| 3 | Host API and doors from the host computer itself (127.0.0.1 / ::1) | the owner's own windows | plain, never leaves the computer | unchanged (plain, local only) |
| 4 | PC → Mac Studio (agent commands, file copy, tunnels to the host, ComfyUI, Ollama) | AI Suite, Bootleg Claude | SSH (encrypted, key only) | unchanged |
| 5 | Bootleg Claude → Mac Ollama | Bootleg Claude | SSH tunnel | unchanged |
| 6 | UDP 47801 discovery ("who's a host?") | AI Suite | plain | plain: carries only the host's name, OS, version and public security code (nothing secret) |
| 7 | ComfyUI engines and the hosts' own chat engines | the host server | 127.0.0.1 only | unchanged: only reachable through the encrypted doors / `/ollama` |
| 8 | Model downloads (Hugging Face, Civitai) | hosts | https (guests may only use https sources) | unchanged |

Checked live today: on the Mac Studio the host server (47800) and Ollama (11434) listen on
127.0.0.1 only. The PC exposes no AI Suite port to the network while it isn't sharing.

## What was built

- **`node/tlsconn.py`** (standard library only, Windows / macOS / Linux, Python 3.9+):
  - Each host makes its own **ECDSA P-256 key** on first start (OS random generator), kept in
    `<host home>/tls/key.pem` (owner-only on macOS/Linux; on Windows protected by the user
    profile's permissions). It also makes a **self-signed certificate**: valid 397 days, renewed
    in its last month with the same key, naming the computer and its addresses, server-auth only,
    not a CA.
  - **TLS settings:** TLS 1.2 minimum, TLS 1.3 preferred. TLS 1.2 is limited to forward-secret
    ECDHE with AES-GCM or ChaCha20. Compression and renegotiation are off.
  - **A thread-safe TLS connection.** A card door reads and writes at the same time (WebSockets),
    and Python's own TLS socket isn't safe for that. The TLS state sits in memory under a lock,
    and the network I/O happens outside it.
- **Host server (`node/host.py`):** each new connection is told apart by its first byte. A TLS
  handshake gets the host's certificate. Plain http is served only to the computer itself. A
  browser that typed `http://` is sent to `https://`, and anything else gets a 400. The host's
  hello and Settings show a **security code** (a short form of the key's pin) and the
  **certificate fingerprint** as browsers display it. The doors' key cookie is marked **Secure**
  for browsers, so it can never travel in plain http.
- **Clients (`compute_nodes.py`; the AI Suite and Bootleg Claude):** a host on the network is
  never spoken to in plain http. Each of its ports is reached through a **pinned TLS relay** on
  the client's own 127.0.0.1, so windows, WebSockets and chat keep working unchanged.
  - **Pinning:** at pairing, the client pins the SHA-256 of the host's public key and checks it
    matches the key the host reports.
  - **A changed key:** every later connection with a different key is refused before anything is
    sent, with a plain message saying so.

## Test results (throwaway host on the PC's network address; nothing real touched)

| Check | Result |
|---|---|
| Plain GET from the network | 302 → `https://…` (nothing served) |
| Plain POST from the network | 400 "use https://" |
| Old client following that redirect | stops: the certificate isn't from an authority |
| Pairing through a recording sniffer | works; key pinned; matches the host's |
| Sniffer recording (8.9 KB) | only TLS records. **Not found:** pairing code, client key, computer name, HTTP verbs, JSON fields, `Authorization` header, host name |
| Wrong pinned key | refused before sending: "security key changed…" |
| Card door, plain http from the network | 302 → https |
| Card door over TLS (owner, piped) | works; a 10 KB picture arrived intact |
| Card door over TLS (guest) | works, under the line's rules |
| Door cookie | Secure for browsers; not Secure for the Suite's own relay windows (TLS on the wire either way) |
| TLS versions | TLS 1.3 (AES-256-GCM) and TLS 1.2 (ECDHE-ECDSA-AES256-GCM) accepted; TLS 1.1 refused |
| 2 MB both ways at once on one connection | intact |
| Certificate | OpenSSL reads it as v3, ecdsa-with-SHA256, P-256, CA:FALSE, serverAuth, SAN names and IPs; the key passes OpenSSL's check |

## Remaining risks, most important first

1. **First pairing is trust-on-first-use.** The network can't be sniffed, but someone *actively*
   in the middle of your network at the exact moment you pair could impersonate the host. A
   6-digit code is too short to prevent that cryptographically. Later connections are protected
   by the pin.
   - **Fix to do:** show the host's security code in the AI Suite's pairing step, to compare with
     Host settings › Settings.
   - **Browsers:** compare the certificate fingerprint the first time (both are on the host's
     Settings page).
2. **Guests can read more than their own pictures.** This is about who is allowed to see what,
   not about encryption: any paired guest can open ComfyUI's history and fetch any finished
   picture on a card. Encryption doesn't change that. The fix is to narrow history and picture
   reads to the guest's own jobs.
3. **An owner can expose ComfyUI directly.** Changing the agent's advanced `listen` setting to a
   network address would make ComfyUI reachable without a password or encryption, bypassing the
   doors. It warns when set. Leave it at 127.0.0.1.
4. **Ollama exposed by hand.** Setting `OLLAMA_HOST=0.0.0.0` on a host by hand would do the same
   for chat. Not the case on either machine today.
5. **Discovery names the host in plain text** on the local network: its name, OS, version and
   security code. Turn discovery off if the computer's name is sensitive.
6. **Keys at rest:**
   - each client's `nodes.json` holds its pairing keys;
   - each host's `admin_token` and `tls/key.pem` hold the owner key and the TLS key;
   - the key file named by `MAC_SSH_KEY` in `.env` holds the SSH key.

   Anyone who can read your user account's files can use them. Keep those accounts private.
7. **Inside one computer**, connections to 127.0.0.1 are plain by design. Reading them needs
   control of that computer, and a key is still required.
8. **Old copies of the AI Suite can't talk to new ones** across the network. There is no plain
   fallback, by design, so update every computer from the new zip.

## Rolling it out

- **This PC:** restart the AI Suite to load the new host code.
- **The Mac Studio** gets it automatically the next time the AI Suite connects (the host code is
  copied when its fingerprint changes).
- **Other computers:** they need the new zip (`dist\AI-Suite-*.zip`), which includes
  `node/tlsconn.py`. A browser guest sees a certificate warning once per host address and once
  per card. START HERE explains what to check.
