# GPU sharing: the line, turns, bookings, VIPs and owner override (final spec)

Status: design, not built yet. Written 2026-11-13. It combines three competing designs ("fairness", "owner-ux",
"creative"). The appendix scores each one and says what was taken from it. Every fact about the code below was
re-checked against the files as they are today. Line numbers refer to today's files. ComfyUI facts were checked
against the installed ComfyUI 0.45.0 (`D:\ComfyUI_windows_portable\ComfyUI\server.py`).

The user asked for this (paraphrased):
- A queue system, so people can get in line for a card or reserve it.
- A VIP list.
- The owner can take over any time they want to use a card themselves.
- A good number of creative options in the GPU sharing settings.
- Every setting applies to every card.

Who uses it: the owner is not a programmer. Every label is plain English. The basics are shown first, and
everything else sits under **More options**.

---

## 0. Grounding: what the code does today

### 0.1 Facts this spec relies on

| Fact | Where | What it means here |
|---|---|---|
| The engine proxy reads only the **first** request head. It authenticates by cookie or bearer, then pipes the connection raw both ways. | `host.py` `EngineProxy._serve` L1023–1128 (pipe L1114–1118) | The host can admit, refuse or cut a whole connection. It can't see the prompts that come later on a kept-alive connection. §4.2 fixes this with one request per connection. |
| `drop_token(sha)` closes all connections that carry one key. | `host.py` L1130, `ProxyManager.drop_token` L1189 | Already used when a computer is unpaired. Becomes `cut(person, card)`. |
| `/ollama` reads the whole body before forwarding it. | `Handler._ollama` L1721, `_read_body` L1732 | The host can read and rewrite `model`, `keep_alive`, `options.num_ctx` and `stream` on every chat request, and can hold the request in a queue. |
| One chat engine serves `/ollama`: the first usable card in `assign.llm`, started with `--owner-pid <host pid>`. | `HostServer.ollama_base` L2108 | Chat is gated per card. |
| `/v1/shutdown` is accepted only with the owner key **and** a loopback peer. | `host.py` L1646–1653 | The same rule protects the new owner-only endpoints (`/v1/share/poke`, `/v1/share/owner`). |
| Roles: the owner key is `role:"admin"`. Paired computers are `role:"user"`. | `State.find_client`, `Handler._client` L1469 | "Guest" in this spec means `role:"user"`. |
| The HTTP server is a `ThreadingHTTPServer` with 256 connections (64 per address). | L116–117, L1244 | Long-polls are affordable. |
| Engines listen on `127.0.0.1` (node.json `listen` default). | `agent.py` `_engine_cfg` L795 | Guests can reach ComfyUI **only** through the proxy, and the owner's own windows go straight to `127.0.0.1:<port>`. So any queue item without our tag is the owner's. |
| `engines.json` is shared by every process that uses the home `~/ai-host`: the Suite (`LocalTransport`, home None means `~/ai-host`), Bootleg Claude, and host.py (agent in-process). It is protected by a `FileLock`. | `agent.py` `_engines_lock` L889, `DEFAULT_HOME` L69 | Leases recorded there are seen by every process (§5). |
| `--owner-pid` keeps **one** owner per chat engine, and a newer caller overwrites it. | `agent._ollama_start` L1280–1282 | Gap G3. |
| ComfyUI `POST /prompt`:<br>- `number` (float) sets the queue order; lower runs first.<br>- `front` negates the number.<br>- `prompt_id` may be chosen by the caller (canonical UUID).<br>- `extra_data` is stored in `/queue` and `/history`. | server.py L1164–1234 | The host can tag ownership (`extra_data.aihost_person`), keep the owner first (guest numbers start at 10⁹), and re-submit saved pictures under the same id. |
| ComfyUI's `/queue` endpoints: `GET /queue` returns running and pending items (`[number, prompt_id, prompt, extra_data, outputs]`); `POST /queue {"clear"}` / `{"delete":[ids]}`. | L1156, L1248 | |
| `POST /interrupt {"prompt_id"}` stops that prompt only if it is the one running. With no id, it stops whatever is running. | L1262–1290 | |
| `POST /free {"unload_models","free_memory"}`; `POST /history {"clear"\|"delete"}`; `POST /api/jobs/{id}/cancel`; `POST /api/jobs/cancel`. | L1294, L1305, L1063, L1081 | |
| Every route is also served under `/api/...`. | L1341–1347 | The proxy strips a leading `/api` before deciding what a request is. |
| `queue_updated()` broadcasts `status` to **every** socket. Progress and previews go only to the submitting `client_id`. A new `/ws` with an existing `clientId` replaces the old socket. | L1522, L336–395 | A host-side watcher socket sees every queue change without polling (§4.5). |
| ComfyUI-Manager is **not** installed on this PC (`custom_nodes` holds only examples). | `custom_nodes/` | Its routes are blocked for guests anyway, in case it is installed later. |
| Bootleg Claude's `_consume` skips stream lines whose content is empty and raises on `{"error"}` lines. `step()` retries without `think`/`tools` **only** when `_post` fails **and** the error text contains "think" or "tools". Read timeout is 900 s. | `brains/ollama_brain.py` L221–232, L266–301, `_TIMEOUT` L49 | Waiting lines are safe for it. A host refusal must **never** contain "think" or "tools". A later error inside the stream skips the retry unless the client is changed (§4.10). |
| Bootleg Claude warms the model on a **keystroke** (`keep_alive` "30m") and evicts older warmed models with `keep_alive: 0`. | `gui.prepare_model` L739, `model_manager.warm` L540, `_evict_for` L516, `unload` L579 | Gap G4. |
| Visual Builder retries `open_app` for 3 minutes while the answer matches `/busy\|try again in a moment/i`. | `vb_ui/index.html` L301, L777–788 | Host refusal messages must not match that, or the window retries for 3 minutes. |
| `vb_app.js` starts with `if (window.VB) return;`, and the Suite injects it again on every `loaded` event. | `vb_app.js` L10, `suite._open_template_app` L746 | A waiting page that later turns into ComfyUI still gets its app injected. |
| `_TOAST_JS` / `_BANNER_JS` exist for messages inside a window. | `suite.py` L112–128 | Reused for turn messages. |
| Cards on this PC:<br>- `nvidia:GPU-aaaa…` = RTX 5070 Ti, 16 GB, eGPU, also the gaming card.<br>- `nvidia:GPU-bbbb…` = RTX 4050 Laptop, 6 GB.<br>- `node.json`: `image=[5070 Ti]`, `llm=[4050, 5070 Ti]`. | `~/ai-host/gpus.json`, `node.json` | The user's goal ("4050 for AI, 5070 Ti for games") would put pictures **and** chat on the 6 GB 4050. The memory referee (§4.11) is for that case. |

### 0.2 Gaps this design must close

- **G1. Any guest can stop any guest's engine.** `_user_engine` (L1913–1917) checks only `role == "user"`, not who started it. Guest B's job dies when guest A closes their window.
- **G2. The owner's Suite stops engines that guests are using.** Local `Engine._start` sets `started_here = True` even when the agent answered `already` (`compute_nodes.py` L998). The owner closes their last window, `engine-stop --device` runs, and the guest's job dies.
- **G3. Closing Bootleg Claude kills the shared chat engine.** `LlmEngine._start` sets `started_here = not adopted` and ignores `already` (L1212–1213). On top of that, `--owner-pid` is overwritten. Guests' answers die in the middle of the stream.
- **G4. Guests swap and unload each other's chat models.** Causes: warm on keystroke, eviction with `keep_alive:0`, unbounded `keep_alive`, and a different `num_ctx` per client (which makes Ollama reload the same model).
- **G5. A guest can wreck others' ComfyUI work through the raw pipe:**
  - `POST /queue {"clear":true}` wipes everyone's queue.
  - A global `/interrupt` stops whatever is running.
  - `front` jumps the queue.
  - `/free` unloads models from under someone.
  - `GET /queue` and `/history` read other people's prompts, and `/view` shows their pictures.
- **G6. Guests overwrite the owner's ComfyUI settings and saved workflows.** There is one ComfyUI user (`user/default`).
- **G7. The host can't see prompts after the first request on a connection.** It can't tell whose job is running, or stop someone queuing more work exactly when their turn ends.
- **G8. The owner's own use never reaches host.py.** It goes through `LocalTransport` or straight to `127.0.0.1`.
- **G9. Host refusal messages must avoid two traps:** the words "think"/"tools" (Bootleg Claude) and the pattern `busy|try again in a moment` (Visual Builder).

### 0.3 Rules this design keeps

- **The host server stays stdlib only.** New code: `node/share.py` (and `node/share_ctl.py`).
- **Nothing is always on.**
  - The host server runs only while the Suite is open and sharing is on (or the Host settings window is open). It stops with the Suite (`--parent-pid`).
  - No background GPU polling. `nvidia-smi` is run once at a decision point, and at most once per 30 s per card.
  - There is a sharing clock thread, but it sleeps on a condition variable until the next deadline. When nothing is scheduled it waits with no timeout.
- **Never touch a process that isn't ours.** Games are only ever *read*: a full-screen flag and nvidia-smi numbers. Enforcement only refuses or holds HTTP, closes **proxy** sockets, calls ComfyUI's own `/queue`, `/interrupt` and `/free` **on our engines**, and stops engines through the agent's existing safety checks.
- **LAN only**, using the existing private-network checks.
- **After the Suite closes, nothing keeps running on the PC.** The Suite's exit sweep stays a forced stop.

---

## 1. Design decisions

1. **Picture cards default to Take turns.** One person holds a card at a time, and everyone else waits in a line.
   - **Why:**
     - People who use different models on a 6–16 GB card would otherwise force a 10–60 s model reload on every job.
     - App Mode work is interactive: tweak, run, look.
     - Turns can be enforced per connection and per request.
     - A turn is easy to say: "Dad's turn, 6 min left".
   - **Turns are timed only while someone is waiting.** On a quiet evening nobody is ever cut off.
   - The second mode, **All at once**, mixes everyone's pictures in rounds by rewriting ComfyUI's own `number` (§4.7).
2. **The owner's pictures always go first, for free.**
   - Guest prompts get `number = 10⁹ + n`.
   - The owner's own windows talk to ComfyUI directly and get ComfyUI's small built-in counter, so in the heap they always sort ahead of every guest prompt.
   - The owner therefore never waits behind more than the one guest picture that is already running. Overrides only add exclusivity on top of that.
3. **Chat is gated per request, never by turns.** In `/ollama`:
   - one answer at a time per chat card, by default
   - round-robin between people
   - the loaded model is preferred, for up to N seconds
   - no model switch in the middle of an agent task
   - warm-ups are put off until the person's turn
   - unload requests are ignored while someone else is using that model
4. **The proxy handles one request per connection for HTTP** (`Connection: close`), so every guest request is seen. WebSockets are still piped raw. Each `POST /prompt` is tagged with `extra_data.aihost_person`, so ComfyUI itself records who owns each job.
5. **Leases live in the agent's `engines.json`.** This fixes G1–G3 for every process at once, whether or not the host server is running. An engine stops only when no live lease is left. Keep-warm is a lease that runs out.
6. **The owner's local use reaches the host through those leases.** After an owner lease changes, the agent sends one best-effort "poke" to the local host server. The owner's chat goes through host.py's own `/ollama` (the "door") whenever the host server is running.
7. **Fixed order of who goes next:**
   1. owner (and computers marked "Counts as me")
   2. the person the owner chose with "Give turn"
   3. a booking that is due
   4. a person bumped by the owner, who comes back first
   5. VIPs, limited by a pass counter
   6. everyone else
8. **VIPs can't starve anyone.** Nobody can be passed by VIPs more than N times (default 2). This is deterministic and easy to test.
9. **Settings are universal.** One set applies to every card. The *live* controls (Use it now, Gaming, End turn) act on one card, plus an "all cards" button.
10. **No polling.**
    - The scheduler sleeps until its next deadline.
    - A host-side watcher socket listens to ComfyUI's `status` broadcasts while an engine has guests.
    - Clients long-poll only while they have a place in line, a turn, or a booking within the hour.
    - The owner long-polls only while sharing is on.

---

## 2. Concepts and states

### 2.1 Words (as the UI uses them)

- **Card**: one device in `assign.image` or `assign.llm`.
- **Line**: the people waiting for one card. A place in line can name one card, or "any card".
- **Turn**: one person's time-boxed right to run pictures on a card.
- **Booking**: a reserved clock time (for example "8:00–8:30 pm today"). It becomes a turn when it starts.
- **Saved pictures**: pictures the host keeps for a person and sends to ComfyUI at the start of their next turn. They come from two places:
  - pictures still waiting when a turn ended
  - pictures set up while waiting ("get ready while you wait")
- **Hold**: the owner has taken the card. Kinds: Use it now, Gaming, and the short hold after the owner's last window closes.
- **Hand-back**: someone bumped by the owner or by a booking goes back to the front of the line with the minutes they had left.
- **Lease** (internal): an `engines.json` record meaning "this process needs this engine".
- **Ref** (internal, host.py memory): "this guest needs this engine".

### 2.2 Card states (one per card; the same list for every card)

| State | What guests see | What the owner sees | How it is left |
|---|---|---|---|
| `off` | (not listed) | "Not shared" | The card is added to a service in Graphics cards. |
| `free` | "Free" | "Free" | Someone is picked → `ready`. |
| `ready` | "Held for Sara (starts within 2:00)" | same | First admitted connection, `start`, or saved pictures → `in_use`; timeout → `missed`. |
| `in_use` | "Sara's turn · 12 min left · 2 waiting" | same, plus buttons | Deadline minus warning → `ending`; done, idle, bump or owner hold → `draining`. |
| `ending` | "Sara's turn · 2 min left" | same | Deadline → `draining`. |
| `draining` | "Finishing Sara's last picture" | same | Drain complete → `free` → next pick. |
| `owner` | "The owner is using it" | "Yours (Use it now / your window)" | Give it back, or the owner's last window closes plus the hold time. |
| `gaming` | "The owner is using it" (or "…is gaming" if allowed) | "Gaming" | "Done gaming", or a later check finds no game. |
| `paused` | "Paused by the owner" plus a reason (sharing hours, "Nobody right now", owner present while "only when I'm away" is on) | "Paused (why)" | Resume, or the time window ends. |
| `error` | "Not working right now" | The reason (e.g. "RTX 5070 Ti disconnected") | Owner presses Check again. Waiting people are offered the other card. |

In All at once mode, `ready`, `ending` and `draining` aren't used: a card is `free`, or `in_use` (busy) with jobs from several people.

### 2.3 A person's states on a card (their ticket)

```
asking   --owner allows-->  waiting | ready      (Ask me first; VIPs skip it)
         --owner says not now / 10 min no answer--> gone
waiting  --picked-->        ready
         --no contact 3 min--> away --back within 10 min--> waiting | --> gone
ready    --connect / start / saved picture sent--> active
         --show-up time runs out--> missed --(first time) moved back one place--> waiting | (second time) gone
active   --2 min before the deadline--> ending --deadline--> draining --> done
active   --idle while someone waits / "I'm done"--> draining --> done
active   --owner hold or booking--> bumped --> waiting at the FRONT with the minutes left
done     --(still has saved pictures)--> waiting at the back, automatically
```

- A person has at most one ticket per card. `join` can be repeated safely.
- A ticket for "any card" is a single record that stands in several lines. When it is picked on one card, it leaves the others in the same locked step.

### 2.4 Records (host.py memory; snapshot persisted, §6.2)

```
Ticket   {id, person, cards: [ids] | "any", app_label, joined, state, passes, bumped_at, saved_minutes,
          missed, last_seen}
Turn     {turn_id (monotonic), card, person, kind: line|given|booking|until_booker|hand_back,
          started, deadline|null, warned, paused_s, drain: {started, how: graceful|now}|null, inflight_submits}
Booking  {id, card, person, start, end (epoch), state: pending|confirmed|active|done|no_show|cancelled, note}
Ref      {person, engine_port, role: guest|owner_like, last_contact}       # owner_like = "Counts as me"
Saved    {prompt_id, person, card, body (POST /prompt JSON, re-built), source: carry|ready, created, attempts}
ChatReq  {req_id, person, card, model, op: chat|generate|load|unload|embed, enqueued, stream, passes}
```

Every operation that does I/O carries a `turn_id`. It applies its result only if the card still has that turn
(compare-and-set). A late answer from an old turn can therefore never change a newer one.

### 2.5 Who goes next: `pick_next(card)`

It runs under the share lock and does no I/O.

```
if card.state in (off, error, gaming, owner, paused) or card.turn: return
due = booking active now on this card
if card.give_to: start turn(kind=given) for that person; return
if due:
    if due.person present (heartbeat or window) -> booking turn, ends at due.end
    else -> hold the booking for noshow_minutes; meanwhile the head of the line gets an
            "until_booker" turn that ends when the booker shows up (warned, then drained)
cands = waiting tickets for this card (and "any"), minus blocked people, people Access excludes,
        and (one_card_each) people holding another card while anyone waits
if not cands: card.state = free; arm keep-warm; return
1. hand-back first: bumped tickets, oldest bump first
2. if vip_ahead:
     starving = regular tickets with passes >= vip_max_pass  -> the earliest of these wins
     else the earliest VIP wins; every regular who joined before that VIP gets passes += 1
3. otherwise line_order: first come (joined) | least used today (contended minutes today, then joined)
4. people over their daily limit sort last (soft limit)
ties: joined, then ticket id
```

How long a regular person waits is bounded:

- at most `vip_max_pass` VIP turns
- plus bumps and bookings, which are limited in number and length and shown on the board

Only the owner can hold a card for an unlimited time, and the waiting room then says so honestly: "The owner is
using it — no estimate."

### 2.6 Turn clock

- **When the deadline exists:**
  - A turn gets a deadline only while someone is waiting.
  - Length: `turn_minutes`, times `vip_turn_x` for VIPs.
  - Exceptions: a hand-back turn uses its `saved_minutes`, and a booking turn ends at the booking's end.
  - When the first person joins a turn that has no deadline yet: `deadline = max(start + length, now + max(warn,1) min)`. Someone who has already used their length gets a short grace, not an instant cut.
- **When the clock pauses:**
  - The clock starts when the engine answers, not while it is loading.
  - It pauses while one of the owner's own pictures runs on the card (seen by the watcher, §4.5). Those minutes are added back.
- **Idle hand-on** (only while someone waits): the holder has nothing running, waiting or saved, and their last submit was at least `idle_minutes` ago. One `GET /queue` confirms it, then the turn ends with no grace.
- **Warning:** at `deadline - warn_minutes`.

### 2.7 Wait estimates (always shown as a range rounded to 5 minutes, e.g. "about 10–20 min")

```
holder_max = deadline - now (or the drain grace left)
holder_min = 0 if the holder could go idle, else min(holder_max, typical rest of their turn)
for each ticket j ahead: typ_j = clamp(their usual contended turn length on this card, 3 min, len_j)
                         max_j = len_j + showup
plus bookings that start before the running total
ETA = [holder_min + Σ typ_j , holder_max + Σ max_j]
```

- **Chat:** Σ (typical answer seconds for each request ahead) + typical load seconds for each model switch.
- **All at once:** Σ typical job seconds of the items ahead of yours.
- **Where the "typical" times come from:** they are learned from the start and end times of finished items in `/history` and from Ollama's `total_duration` / `load_duration` on the final `done` line.

---

## 3. Modes and settings (universal: one set for every card)

The settings are schema-driven:

- `GET /v1/share/settings` returns `{settings, schema:[{key,label,help,group,type,default,min,max,step,choices}]}`.
- The admin page builds itself from the schema.
- Validation works like `_check_setting`: a bad value falls back to its default.
- A value that would open the host up more falls back to the safe choice (as `BAD_SETTING_FALLBACK` does today). For example, an unreadable `access` reads as "Everyone, but ask me first", and an unreadable VIP list reads as empty.

### 3.1 Live controls (always one click away: top of the Sharing tab and the owner's hub strip)

| Control | Acts on | Effect |
|---|---|---|
| **Sharing: On / Paused ▾** (for 1 hour / until tonight 3 am / until I resume) | all cards | Paused: nobody new starts, current turns finish normally, bookings are kept, chat is closed to guests. |
| **Use it now ▾** (after their current picture / right away) | one card, or **Take all my cards back** | Owner hold (§4.8). The current guest is bumped with their minutes saved and comes back first. |
| **Gaming ▾** (until I'm done / for 2 hours) | one card (defaults to the card a game was found on, else the 5070 Ti, i.e. the biggest NVIDIA card driving a display) | Owner hold, plus: guests' jobs are stopped and saved right away, guest leases go, and the AI engines on that card stop if you aren't using them yourself (memory freed). Notifications go quiet. |
| **Give it back** | one card / all | Ends the hold. The bumped person is offered the card first. |
| **End turn** · **+10 min** | the current turn | |
| Per person **⋯**: Give turn now · Move up · Move down · Remove from line | a ticket | |
| **Allow · Allow for today · Not now** | an "Ask me first" request | |

### 3.2 Basics (shown first)

| Key | Label (plain English) | Default | Choices / range |
|---|---|---|---|
| `access` | **Who can use my cards** | Everyone | Everyone · Everyone, but ask me first · Only my VIPs · Nobody right now (bookings still count) |
| `mode` | **How people share a picture card** | Take turns | **Take turns** (one person at a time, others wait in line) · **All at once** (everyone's pictures take turns) |
| `turn_minutes` | **Each turn lasts** (only counts while someone is waiting) | 15 min | 5–120, step 5 |
| `owner_take` | **When I use a card someone else is on** | My pictures go first (they keep the card between mine) | My pictures go first · After their current picture, the card is mine · Right away — stop their picture (it runs again on their turn) |
| `game_guard` | **Wait while a game is using a card** | On | on/off (§4.12) |
| `bookings` | **Let people book a time** | On | on/off |
| `message` | **Message for people using my cards** | (empty) | ≤ 200 characters, e.g. "Gaming after 9 pm — use the 4050" |

### 3.3 People and the VIP list

**Sharing › People** lists every paired computer (`clients.json`). The host's own key is not listed.

| Column | Values | Notes |
|---|---|---|
| Name | editable nickname (default: the computer's name) | Used in the line, the board and messages. |
| ★ VIP | on/off | The VIP rules are universal (§3.4 › VIPs). |
| Counts as me | on/off | For the owner's other computers (laptop, Mac Studio as a client): owner priority, never wait, they bump guests like the owner does. Gives **no** admin rights. |
| Can use | Pictures & chat · Pictures only · Chat only | Enforced at join, at `engine-start`, and in `/ollama`. |
| Block | off · 1 hour · until tomorrow · until I unblock | A blocked person keeps their place but nothing of theirs runs: "The owner paused your use until 9:00 pm." |
| Guest pass | "until Sat 3:00 am" or — | Set by **Make a guest pass** (§3.6 #13). |
| Today | "34 min · 12 answers" | Contended minutes are counted separately. |
| Last seen | from `clients.json` | |

### 3.4 More options (folded; every group starts closed)

**Turns**

| Key | Label | Default | Range |
|---|---|---|---|
| `warn_minutes` | Warn before a turn ends | 2 min | 0–10 |
| `finish` | When a turn ends in the middle of a picture | Let it finish | Let it finish · Stop it right away (saved for their next turn) |
| `finish_max_minutes` | …but stop it after | 3 min | 1–30 |
| `leftovers` | Pictures still waiting when a turn ends | Save them for their next turn | Save · Cancel them |
| `idle_minutes` | Pass the card on if its user hasn't run anything for (only while someone waits) | 3 min | off, 1–30 |
| `showup_minutes` | When it's someone's turn, time they have to start | 2 min | 1–10 |
| `missed` | If someone misses their turn | Move them back one place (once) | that · Take them out of the line |
| `line_order` | Who goes next | First come, first served | that · Least used today first |
| `get_ready` | Let people set up a picture while they wait (it starts by itself on their turn) | On | on/off |
| `any_card` | Let people wait for whichever card frees first | On | on/off |
| `one_card_each` | One card per person while others are waiting | On | on/off |
| `max_line` | Most people waiting per card | 10 | 1–30 |

**Pictures**

| Key | Label | Default | Range |
|---|---|---|---|
| `jobs_per_person` | Pictures each person can have waiting (in ComfyUI or saved) | 5 | 1–20 |
| `fair_batch` | All at once: pictures per person before the next person's | 2 | 1–10 (VIPs: twice that if `vip_ahead`) |
| `long_jobs` | Videos and other long jobs | Allowed | Allowed · Let quick pictures go first (All at once) · Not allowed |
| `max_job_minutes` | Stop any one guest job that runs longer than | off | off, 5–240 |

**VIPs**

| Key | Label | Default | Range |
|---|---|---|---|
| `vip_ahead` | VIPs go ahead in the line | On | on/off |
| `vip_max_pass` | Nobody can be passed by VIPs more than | 2 times | 0–10 (0 = VIPs only win ties) |
| `vip_turn_x` | VIP turns are | Twice as long | Same · 1.5× · 2× · 3× |
| `vip_skip_ask` | VIPs don't need my OK ("Ask me first") | On | on/off |
| `vip_no_limits` | Daily limits don't apply to VIPs | On | on/off |
| `vip_any_model` | VIPs may use any chat model (when only the house model is allowed) | On | on/off |

**When I use a card myself**

| Key | Label | Default | Range |
|---|---|---|---|
| `owner_hold_minutes` | Keep the card for me after I close my last window | 2 min | 0–30 |
| `owner_chat_first` | My chat messages go first | On | on/off |
| `game_action` | When a game is found on a card someone is using | Stop their picture right away (saved for later) | that · Let their current picture finish |
| `game_guard_gb` | A game means another program using more than this much extra memory on the card | 3 GB | 1–16 |
| `away_only` | Only share while I'm away from this computer for at least | off | off, 5–60 min |
| `tell_gaming` | Tell people when I'm gaming (instead of "The owner is using it") | Off | on/off |

**Schedule**

| Key | Label | Default | Range |
|---|---|---|---|
| `hours` | Others can use the cards | Any time | Any time · Only between [HH:MM] and [HH:MM] (15-min grid) |

**Bookings** (shown when `bookings` is on)

| Key | Label | Default | Range |
|---|---|---|---|
| `book_who` | Who can book | Everyone | Everyone · Only VIPs |
| `book_approval` | Bookings need my OK | Off | on/off |
| `book_max_minutes` | Longest booking | 60 min | 15–240, step 15 |
| `book_days_ahead` | How far ahead people can book | 7 days | 1–30 |
| `book_per_day` | Bookings per person per day | 1 | 1–5 |
| `noshow_minutes` | Free a booking nobody showed up for after | 10 min | 5–30 |

**Fair use**

| Key | Label | Default | Range |
|---|---|---|---|
| `daily_minutes` | Daily card time per person (only time while others were waiting counts) | off | off, 15–480, step 15 |
| `over_limit` | When someone uses up their daily time | They go to the back of the line | that · They can't join until tomorrow |
| `chat_per_hour` | Chat answers per person per hour | off | off, 10–500 |
| `chat_max_answer_minutes` | Longest chat answer while others are waiting | 5 min | off, 1–30 |

**Chat**

| Key | Label | Default | Range |
|---|---|---|---|
| `chat_parallel` | Chat answers at the same time (same model) | 1 | 1–4 (also sets `OLLAMA_NUM_PARALLEL` on the host's own chat engine) |
| `swap_wait_seconds` | Before switching to someone else's chat model, let the loaded model keep answering for up to | 45 s | 0–300 |
| `chat_hold_seconds` | Don't switch models in the middle of someone's task (between its steps) for | 30 s | 0–120 |
| `chat_keep_minutes` | Keep guests' chat models loaded after use for at most | 10 min | 0–120 |
| `same_ctx` | Same memory size for everyone on a model (avoids reloading) | On | on/off |
| `chat_models` | Chat models others may use | Any model | Any · Only the house model |
| `house_model` | House chat model | (none) | installed models (from `/api/tags`) |
| `multi_chat_cards` | Use every chat card (different models on different cards) | Off | on/off |

**Memory and engines**

| Key | Label | Default | Range |
|---|---|---|---|
| `keep_warm_minutes` | Keep a picture engine ready after the last person leaves (while sharing) | 3 min | 0–30 (skipped when a full-screen app is up) |
| `prewarm` | Get the card ready for the next person | On | on/off |
| `one_card_both` | When one card does both pictures and chat | Take turns — free its memory between them | that · Both at once (big cards) |

**Privacy and safety**

| Key | Label | Default | Range |
|---|---|---|---|
| `show_names` | People waiting can see | Names | Names · Just positions |
| `private_pictures` | Keep each person's pictures private | On | on/off |
| `guest_comfy_settings` | Let others change ComfyUI's settings and saved workflows on this host | Off | on/off |

### 3.5 Fixed rules (not settings)

**Always enforced for guests:**
- Add-on manager routes are blocked.
- A global `/interrupt` or `/queue clear` is narrowed to the guest's own jobs.
- Guest `/free` is ignored.
- Unload requests are ignored while someone else is using that model.
- Warm-ups are put off until the person's turn.

**Fixed limits and timers:**
- **Presence:** a long-poll or an open proxy connection within 60 s. Away after 3 min. A waiting ticket is dropped after 10 min away.
- **Guest refs** lapse after 5 min without contact.
- **Ask me first** requests expire after 10 min.
- **Rate limits per person:** 6 joins per minute, and "let the next person go first" at most 3 times per hour.
- **Old chat clients** (no wait lines) are held silently for at most 600 s, then get a 503. (Bootleg Claude's read timeout is 900 s.)
- **Size caps:**
  - a `POST /prompt` body: 16 MB
  - a rewritten JSON response: 8 MB (larger ones are passed through unfiltered only to the owner and refused to guests with a plain message)
  - saved pictures: 20 per person per card and 64 MB in total
- **Line snapshot:** restored only if it is less than 10 minutes old.

**Wording rules:**
- **Refusal wording:** no host message to `/ollama` callers may contain "think" or "tools". No message to Visual Builder may match `busy|try again in a moment`. A unit test greps every message string (§9).

### 3.6 Creative options: what each one does and how it is built

1. **Owner first, for free.** Guest prompts are numbered from 10⁹, so the owner's direct prompts (ComfyUI's small counter) always run next (§4.4).
2. **Get ready while you wait.**
   - While the card's engine runs, a waiting person's window loads ComfyUI or their app straight away, with a "2nd in line" pill.
   - When they press Run, the host keeps the prompt as a *saved picture*. It answers `200 {prompt_id, number:-1}` with the caller's own canonical UUID, or one the host makes.
   - At the start of their turn the host submits it under the **same** `prompt_id` and their newest WebSocket `clientId`, so their window shows its progress.
3. **Bumped, not booted.** At an owner hold or a booking, the guest's waiting jobs are taken out of ComfyUI and saved. The running one finishes or is stopped and saved, depending on the setting. The guest comes back first with their minutes left (hand-back).
4. **Saved pictures carry over.** Leftovers at the end of a turn are re-submitted first thing on the person's next turn. A picture that ComfyUI now refuses (model deleted, node missing) is dropped, and the person is told why.
5. **Gaming button + game guard + launch-shortcut hook** (§4.12).
   - `node/share_ctl.py gaming --card 5070 --run "<exe>" [args]` wraps a game launch, the way a desktop shortcut that starts a game would:
     1. It tells the local host server "Gaming" over loopback.
     2. It runs the game and waits on that process (no polling).
     3. It sends "Done gaming" when the game exits.
   - If the Suite isn't open, it just starts the game. Nothing is ever done to the game itself.
6. **Ask me first.**
   - A new turn waits for the owner's Allow, unless the person is a VIP and `vip_skip_ask` is on.
   - The owner answers: **Allow** (this turn) · **Allow for today** · **Not now**.
   - The request shows on the admin board and in the owner's hub strip. It never steals focus, and it is held back while gaming.
7. **Only share while I'm away.** At decision points only, one call: `GetLastInputInfo` on Windows (ctypes) or `ioreg -c IOHIDSystem` HIDIdleTime on macOS. While the owner is active, cards are `paused`. (A game controller may not count as activity; game guard covers gaming.)
8. **Bookings with a stand-in.** If the booker hasn't shown up yet, the head of the line gets an "until the booker arrives" turn, so a booked slot isn't wasted.
9. **Any free card.** One ticket waits in several lines. If another allowed card is free now, the waiting room offers "Use the RTX 4050 instead (free now)".
10. **Let the next person go first.** Swap places with the person behind you, at most 3 times per hour.
11. **Soft daily allowance that counts only contended time.** Using a card while nobody waits never counts. Going over sends you to the back; it doesn't block you, unless the owner chose "can't join until tomorrow".
12. **Least used today goes first.** An alternative line order for families.
13. **Guest passes.**
    - **Make a guest pass** offers 2 hours · tonight until 3 am · 1 day · 1 week, plus a label.
    - It makes a pairing code whose client gets `expires` in `clients.json`. `find_client` treats an expired key as unknown: "Your guest pass for STUDIO-PC has ended."
    - One timer, set for the earliest expiry, cuts the guest's connections and removes their tickets and saved pictures.
14. **Private pictures** (§4.3):
    - `filename_prefix` is rewritten to `shared/<slug>/…`
    - `/view` is limited to the person's own subfolder
    - `/queue`, `/history` and `/api/jobs` are filtered to the person's own items
    - other computers' ComfyUI settings writes are ignored (G6)
15. **My pictures.**
    - Outputs of guest jobs are recorded from `/history/<id>` when each job ends.
    - A guest who closed their window (or whose saved pictures ran on a later turn) finds them in the hub's **My pictures (3 new)**.
    - Files are served from ComfyUI's `output/shared/<slug>/` with a realpath check.
16. **House model and swap avoidance** (§4.10).
17. **Model-aware chat cards** (`multi_chat_cards`). A request goes to the chat card that has that model loaded, else to an empty chat card, else waits. A card in `gaming` or `owner` hold is never used for guests.
18. **Memory referee for a card that does both** (§4.11). This is aimed at the 6 GB 4050 and the Mac's single memory pool.
19. **Long-job sorting.**
    - A job is "long" if it has a video, animation or 3D output node (`SaveVideo`, `CreateVideo`, `SaveWEBM`, `SaveAnimatedWEBP`, `SaveAnimatedPNG`, `VHS_VideoCombine`, `SaveGLB`), or if the same workflow shape took 2 minutes or more before.
    - Under "Let quick pictures go first", in All at once mode a long job is numbered 2 rounds later.
    - Under "Not allowed", it is refused with a plain message.
20. **Prewarm.** If the card's engine is stopped and someone is next, the host starts it during the holder's last minutes, or as soon as someone joins a free card.
21. **Auto-open with a chime.** On "your turn" the Suite brings the waiting window forward, plays a short chime, flashes the taskbar button (`FlashWindowEx`), starts the engine and loads the app.
22. **Usage summary.** "This week: Dad 3 h 10 m (1 h 05 m while others waited), Sara 45 m, 212 chat answers." Built from `share_usage.jsonl`.
23. **Owner's message** in every waiting room, the overlay, the hub, and Bootleg Claude's wait line.

---

## 4. Enforcement

### 4.1 Principles

- **host.py is the referee.** Clients only show what it says; they can't skip the gate. Checks happen at:
  - `engine-start` from a guest
  - every proxy request
  - every `/ollama` request
- **Enforcement may only:**
  - refuse, hold or rewrite HTTP requests from guests
  - close **proxy** sockets
  - call ComfyUI's own `/queue`, `/interrupt`, `/free` and `/history` on **our** engines
  - release leases, or force-stop engines through the agent's existing safety checks (which only ever stop the recorded pid or a verified ComfyUI `main.py`)
- Game processes are never touched.

### 4.2 The engine proxy in per-request mode (`EngineProxy._serve`)

```
for each accepted connection (as today: private-network check, limiter):
  read the first head (as today); /__aihost_auth (as today)
  person = find_client(cookie | bearer)                     # 5 s cache token-sha -> client
  if person is the owner key: raw-pipe exactly as today (no gating, no tagging)
  path = target path with a leading "/api" removed
  if path starts with "/__aihost/": answer locally (overlay.js, state long-poll, act)   (§7.5)
  cls  = ws (Upgrade: websocket) | submit (POST /prompt) | mutate (POST /queue|/interrupt|/free|/history|
         /jobs/*/cancel|/jobs/cancel) | blocked (manager/customnode/snapshot/externalmodel/internal writes) |
         userdata (POST|DELETE /settings*|/userdata*) | filtered (GET /queue|/history*|/jobs*|/view*) |
         html (GET / with Accept text/html) | read (anything else)
  decision = share.admit(person, card, cls)   # under the share lock:
             allow | view_only | save | wait_page | refuse(code, plain message)
  ws allowed: if the target has no clientId, add one (clientId=aihost-<person8>-<rand>); register
             (person, card, clientId, sock); then raw-pipe as today
  otherwise: rewrite the head: drop Connection / Keep-Alive / Proxy-Connection (and Accept-Encoding on
             filtered/html), add "Connection: close"; forward; pipe the answer back; close.
             One request per connection, so nothing after it slips past the gate.
  html: read the whole (small) response and insert
        <script src="/__aihost/overlay.js" defer></script> before </body> (Content-Length fixed)
  filtered: read the whole response (≤ 8 MB), keep only the person's items (§4.3), re-send with a fixed length
```

- **Counts as me** computers: their submits are tagged but **not** renumbered, so they go first, like the owner. Their WebSocket counts as owner presence on that card.
- **TCP keepalive:** proxy sockets get short keepalive (Windows `SIO_KEEPALIVE_VALS (1, 30000, 5000)`; POSIX `TCP_KEEPIDLE/INTVL/CNT`), so a client that vanished is noticed in about a minute.
- **Cost:** a WebView2 page opens a new TCP connection per request. On a LAN that costs well under a millisecond. Connections in TIME_WAIT don't count against the limiter.
- **Proxy lifetime:** the proxy for a card stays open while tickets exist for it. If its engine is down, the `html` class gets the waiting page instead of a 502.

### 4.3 What guests may do (`role:"user"`, not "Counts as me")

| Request | Rule |
|---|---|
| `POST /prompt` | §4.4 |
| `POST /interrupt` | One `GET /queue`. If the running prompt is theirs: forward as `{"prompt_id": id}`. Otherwise answer `200` without forwarding, and the overlay notes "That would have stopped someone else's picture, so nothing was stopped." |
| `POST /queue {"clear":true}` | Becomes `{"delete": [their pending ids]}`, and their saved pictures for this card are dropped. |
| `POST /queue {"delete":[…]}`, `/jobs/{id}/cancel`, `/jobs/cancel` | Narrowed to their own ids. A saved id is removed from the saved list. |
| `POST /free` | `200` without forwarding. |
| `POST /history {"clear"\|"delete"}` | Narrowed to deleting their own items. |
| manager / customnode / snapshot / externalmodel routes, `POST /internal/*` | `403` "Only the host's owner can change ComfyUI's add-ons." |
| `POST\|DELETE /settings*`, `/userdata*` | `200` without forwarding, unless `guest_comfy_settings` is on. (Guests can still export workflows; saving them on the host is the owner's.) |
| `POST /upload/image\|mask` | Allowed. Counts as activity. Known gap: ComfyUI's `input/` folder is shared. |
| `GET /queue`, `/history*`, `/jobs*` (with `private_pictures`) | Only items whose `extra_data.aihost_person` is theirs, plus their saved pictures shown as pending `[number, prompt_id, prompt, extra_data, []]`. |
| `GET /view*` (with `private_pictures`) | `type=output` only with a `subfolder` under `shared/<their slug>`. `temp` is allowed (previews go only to their own socket anyway). |
| everything else (`/object_info`, `/system_stats`, `/models`, templates, static files) | pass through |

**Admission for Take turns** (`share.admit`):

| Caller \ card | `free` | their `ready`/`active`/`ending` | their `draining` | someone else's turn | `owner` / `gaming` / `paused` |
|---|---|---|---|---|---|
| has a ticket or turn | allow (picks them; the first connection starts the turn) | allow | view_only (submits are saved) | view_only + submits saved (`get_ready` on) · else wait_page | view_only + submits saved · else wait_page |
| no ticket (old client, walk-in) | as above, after an automatic join | — | — | automatic join, then as above | automatic join, then as above |
| blocked, guest pass ended, Access excludes, over a hard limit | refuse (plain page / 403) | | | | |

- In **All at once** mode, everyone allowed by Access gets `allow`, within `jobs_per_person`.
- `view_only` means reads and WebSocket are allowed and nothing runs.
- A save beyond `jobs_per_person` gets a refusal in ComfyUI's error shape.

### 4.4 `POST /prompt` from a guest

1. **Read the body** (Content-Length, or de-chunked with the logic in `Handler._read_body`; at most 16 MB) and parse it.
2. **Clean it:**
   - Remove `number` and `front`.
   - Keep `prompt_id` if it is a canonical UUID not already in the queue or in the person's saved list; otherwise make a `uuid4`.
   - Keep `client_id` only if it is one of this person's registered WebSocket ids; otherwise use their newest one.
   - Set `extra_data.aihost_person = <client id>` (overwriting anything the caller sent).
   - With `private_pictures` on: every node whose `inputs.filename_prefix` is text gets `shared/<slug>/` put in front of it. The slug is the nickname plus 4 characters of the client id, e.g. `sara-a1b2`.
3. **Classify** the job as `long` or not (§3.6 #19). Refuse it if `long_jobs` is "Not allowed".
4. **Under the share lock**, ask `admit()` again:
   - **allow:**
     - `number = 10⁹ + card.seq++` (Take turns), or the round number (All at once, §4.7)
     - `turn.inflight_submits += 1`
     - forward with a fixed `Content-Length`, return ComfyUI's answer unchanged (validation errors reach the guest at once), then `inflight_submits -= 1`
     - only a 200 counts as a job
   - **save:** store it as a Saved picture and answer:
     `200 {"prompt_id": X, "number": -1, "node_errors": {}, "aihost": {"saved": true, "position": 2, "eta": [5, 15], "text": "Saved — it starts by itself on your turn (2nd in line)."}}`
   - **refuse:** answer `400` in ComfyUI's own error shape, so the frontend shows its normal error dialog:
     `{"error": {"type": "aihost_not_now", "message": "It isn't your turn on the RTX 5070 Ti yet.", "details": "You're 2nd in line, about 5–15 min. Your picture wasn't run.", "extra_info": {}}, "node_errors": {}}`
5. **Every submit:**
   - sets `last_submit[person, card] = now`
   - counts as presence
   - prewarm: if a referee unload of chat is needed first (§4.11), it is done before forwarding

### 4.5 EngineWatch: event-driven, no polling

- **When it exists:** while an image engine runs **and** host.py is up **and** (the engine has a guest ref, a turn, a line, or saved pictures). At those times host.py keeps one loopback WebSocket to the engine: `ws://127.0.0.1:<port>/ws?clientId=aihost-watch-<port>`.
- **What it is:** a stdlib client of about 100 lines. It does the handshake, reads unmasked server frames, answers pings with masked pongs, and ignores binary frames.
- **What it reacts to:** ComfyUI broadcasts `status` on every queue change. On each one the watcher does a single `GET /queue` and compares it with the last snapshot:
  - **Job started:** a tagged id appears in `queue_running`. Record its start, and start the `max_job_minutes` timer if that is set.
  - **Job ended:** a tagged id that was there is now gone. One `GET /history/<id>` gives the status (success, error or interrupted) and the output files. Then update the usage log, the learned job times, My pictures, and the person's notices.
  - **Owner job:** an untagged id. Its presence pauses the holder's turn clock (§2.6) and counts as owner activity.
- **After every change:** wake the scheduler (drain waits, idle checks, chat referee, game re-check).
- **If the socket drops:** reconnect once. If that fails, the decision points fall back to a one-shot `GET /queue`. A drain falls back to re-checking every 5 s, bounded by `finish_max_minutes`.

### 4.6 Ending a turn or bumping someone: the exact sequence

```python
def end_turn(card, turn_id, reason, how):            # how: "graceful" | "now"
    with L:
        if not card.turn or card.turn.id != turn_id: return
        card.state = "draining"; card.turn.drain = {"started": now, "how": how}; bump_rev()
        # From this instant admit() says view_only for the holder: their new submits are saved, not run.
    wait_until(lambda: card.turn.inflight_submits == 0, 10)   # submits admitted just before land first
    q = GET /queue
    mine = [it for it in q.pending if tag(it) == holder]
    if settings.leftovers == "save" or reason in ("bumped", "booking", "gaming"): stash(mine)  # re-built bodies
    POST /queue {"delete": [it.prompt_id for it in mine]}
    run = next((it for it in q.running if tag(it) == holder), None)
    while run and how == "graceful" and elapsed < finish_max and still_running(run):
        wait_event(card)                  # EngineWatch wakes this; an owner "right away" flips how to "now"
    if run and still_running(run):
        stash([run]); POST /interrupt {"prompt_id": run.prompt_id}
    with L:
        if not card.turn or card.turn.id != turn_id: return
        card.turn = None; card.state = "free"; bump_rev()
        ticket = done | bumped (front, saved_minutes) | waiting at the back (has saved pictures)
        notify(holder, "turn_ended" | "bumped", saved=len(stashed))
    q2 = GET /queue; delete and stash any straggler tagged holder         # should be empty
    pick_next(card)
```

- **Rebuilding a saved body** from a queue item:
  - `prompt` = item[2]
  - `extra_data` = item[3], without `create_time` / `workflow_metadata`
  - `partial_execution_targets` = item[4]
  - same `prompt_id` for a pending item; a fresh UUID for an interrupted one, which ComfyUI's history already holds
- **Why it is safe:**
  - Once draining starts, nobody else is admitted to run, so the queue holds only the holder's items plus the owner's untagged ones. Untagged items are never touched.
  - `/interrupt {prompt_id}` can't hit the wrong job.
  - Submits admitted just before draining are counted (`inflight_submits`), and the snapshot waits for them.
  - All I/O is guarded by `turn_id`.
  - An owner "right away" arriving during a graceful drain only sets `how = "now"`.
- **The holder's connections stay open.** Their window keeps showing results, but new submits are only saved. Connections are **cut** only when:
  - they are blocked or unpaired
  - their guest pass ends
  - sharing is turned off
  - Gaming stops the engine

### 4.7 All at once: rounds through ComfyUI's own `number`

`number = 10⁹ + 1000·round + 10·seat + idx`

- `round` = the larger of the round currently running (read from the running item's `number` in the one `GET /queue` done per submit) and the person's next free round.
- `seat` = the order in which people entered that round.
- `idx` = 0 … `fair_batch` − 1. VIPs get twice that.
- A long job under "quick first" gets `round + 2`.

ComfyUI keeps pending items sorted by the lowest number, so each round runs A's batch, then B's, then C's. The
owner's direct prompts, numbered from ComfyUI's small counter, always run first. Guest mutations are narrowed
exactly as in §4.3.

### 4.8 Owner override: the mechanics

The owner's **presence** on a card is any of:

- a live owner lease (a Suite window, through the poke in §4.9)
- a WebSocket from a "Counts as me" computer
- an untagged job in the queue (seen by the watcher)

What happens depends on `owner_take` when presence appears on a card a guest holds:

- **My pictures go first** (default)
  - Nothing is cut.
  - The owner's prompts sort first (§4.4), so the owner waits for at most the one guest picture already running.
  - The guest's turn clock pauses while owner jobs run.
- **After their current picture, the card is mine**
  1. `end_turn(how="graceful", reason="bumped")`. The guest becomes hand-back (first, with saved minutes).
  2. The card goes to `owner` until the owner's last presence ends, plus `owner_hold_minutes`.
- **Right away**
  - The same, with `how="now"`. Their running picture is stopped and saved.

The explicit buttons work no matter what `owner_take` says:

- **Use it now ▾** (after their current picture / right away): hold until **Give it back**.
  - If the owner chose "until I close my apps", the hold ends `owner_hold_minutes` after the last owner lease goes.
  - With no owner lease ever appearing, the hold ends after 60 minutes, with an owner notice: "Sam has waited 10 min for the RTX 5070 Ti you're holding. Give it back?"
- **Gaming ▾**
  1. `end_turn(how = game_action)` for any guest on the card.
  2. Guest chat on that card: in-flight guest answers end with an error line ("The owner needed this card. Send it again in a little while."). Waiting ones are routed to another chat card, or keep waiting.
  3. All guest refs on the card are dropped, and host.py releases its lease **with no keep-warm**. If no owner lease remains, the agent stops that ComfyUI and the host's chat engine on that card, so the memory is freed.
  4. Notifications go quiet.
  5. If the owner's own ComfyUI window is open on that card, the board asks: "Close your ComfyUI on this card too?" Nothing of the owner's is ever closed automatically.

### 4.9 How the owner's local use reaches the host

1. **Leases plus the poke (pictures, and anything that goes through the agent).**
   - The Suite's `Engine` and Bootleg Claude's `LlmEngine` start engines with owner leases (§5).
   - After any lease change made by a process that isn't the host server itself, the agent does one best-effort poke:
     1. read `<home>/host.json` (pid, port) and check the pid is alive and isn't this process
     2. read `<home>/admin_token`
     3. send `POST http://127.0.0.1:<port>/v1/share/poke {"port":P,"device":D,"change":"added"|"released"}` with the bearer token and a 1.5 s timeout, ignoring any failure
   - host.py re-reads the leases (`engines`, in-process), updates owner presence per card, applies §4.8, and answers `{"note": "Sara's picture finishes first (about 20 s)."}`.
   - The agent copies that into its own answer as `"sharing": {...}`, and the Suite shows it as a toast in the new window.
2. **The chat door.**
   - `compute_nodes.local_host_door(node)` checks for a local host server:
     1. read `~/ai-host/host.json` and `admin_token`
     2. check `GET /v1/hello` gives the same `host_id`
   - It is called at `ensure_llm` and after any connection failure, never on a timer.
   - When it answers, the local `LlmEngine.base_url` becomes `http://127.0.0.1:<host port>/ollama`, with the owner bearer token.
   - Every owner chat request is then visible and goes first (`owner_chat_first`). The chat engine has one gatekeeper.
   - Bootleg Claude still holds its own lease on that engine. If sharing turns off in the middle of a chat, the engine stays and `host_link` falls back to the direct port on the next request.
3. **What the host still can't see.** Owner chat over the ssh tunnel straight to the Mac's Ollama app bypasses the Mac's host.py. This is documented. It is routed through the Mac's door once its host server runs on the LAN.

### 4.10 Chat: the gate inside `/ollama`

After `_read_body` (L1732), for `POST api/chat|api/generate|api/embed|api/embeddings`:

1. **Classify the request:**
   - `chat` (messages) or `generate` (prompt)
   - `load`: no prompt and no messages
   - `unload`: `load` with `keep_alive` 0, "0" or "0s"
   - `embed`
   - `read` (tags, ps, show, version), which is never gated
2. **Check access.** These get refused at once with plain text (no "think"/"tools"):
   - access `nobody`, or sharing paused
   - `vip_only` and the person isn't a VIP
   - the person can't use chat, or is blocked
   - over `chat_per_hour` → `429` "You've reached this host's limit of 60 chat answers an hour. More are available in 12 minutes."
   - `chat_models = only house` and the model isn't the house model (unless the person is a VIP with `vip_any_model`) → `403` "This host only serves qwen3:8b to other computers right now."
3. **Rewrite guest requests** (the owner's are passed as-is):
   - `keep_alive`: missing, -1, or longer than `chat_keep_minutes` becomes `chat_keep_minutes`.
   - With `same_ctx`: `options.num_ctx` becomes the value pinned for (card, model). The first value seen since the model loaded wins, and the owner can pin one.
4. **Unload:** if anyone else used that model in the last 2 minutes, or has a request waiting or answering for it, answer at once and don't forward:
   `{"model":m,"created_at":…,"response":"","done":true,"done_reason":"unload"}`
5. **Load (warm-up):**
   - Forward it if it would be admitted right now and its model is already loaded or fits.
   - Otherwise answer at once with `{"model":m,"done":true,"done_reason":"load","aihost":{"deferred":true}}`.
   - The person's real message then loads the model in its turn. So Bootleg Claude's warm-up on a keystroke can never swap out someone's model.
6. **Pick the card:** the first usable card in `assign.llm`, as today. With `multi_chat_cards`:
   1. a card that has the model loaded
   2. a card with nothing loaded
   3. the card whose loaded model was used longest ago

   A card in `gaming` or an owner hold is never used for guests.
7. **Enter the card's chat line. `next()` picks in this order:**
   1. owner and "Counts as me" requests, first come first served (`owner_chat_first`)
   2. round-robin by person (whoever was served longest ago goes first), with the VIP pass rule
   3. **Prefer the loaded model:** if the next request needs a model that isn't loaded and doesn't fit beside the loaded ones, a later request for the loaded model goes first, until the next request has waited `swap_wait_seconds`. "Fits" means: the loaded models' `size_vram` (one `/api/ps` at the decision point) + the requested model's `/api/tags` size × 1.15 + other programs' memory ≤ 90% of the card.
   4. **Don't switch mid-task:** for `chat_hold_seconds` after a person's answer ends, requests for *other* models wait. Same-model requests from anyone keep their round-robin order. A Bootleg Claude agent task (many `/api/chat` steps with tool calls between them) is never interrupted by a model swap, and it never gets ahead of anyone.
   5. Up to `chat_parallel` answers on one card at once, all for the same model.
8. **While waiting:**
   - **Clients that opt in** (request header `X-AIHost-Wait: lines`, sent by the new Bootleg Claude):
     - `200` is sent at once with chunked NDJSON.
     - A status line is sent every 10 s and whenever the position changes:
       `{"model":"gemma3:12b","created_at":"…","message":{"role":"assistant","content":""},"done":false,"aihost":{"state":"waiting","card":"RTX 4050","position":2,"eta":[20,60],"why":"model_switch","text":"qwen3:8b is answering Sam; yours loads next (about 1 min).","note":"<owner message>"}}`
       (For `generate`, `"response": ""` is used in place of `message`.)
     - On admission, one `{"aihost":{"state":"admitted"}}` line is sent, then Ollama's stream unchanged.
     - If Ollama then refuses, the host sends one line, `{"error":"<Ollama's text>","aihost":{"status":400}}`.
     - A failed write means the person pressed Stop, and the request leaves the line.
   - **Older clients:** nothing is sent until admission, for up to 600 s. Then `503` with `Retry-After` and `{"error":"The chat card is in use. You're 2nd in line — send it again in about a minute.","aihost":{...}}`.
9. **While answering:**
   - **A guest answer runs past the limit:** if it is longer than `chat_max_answer_minutes` while others wait, it ends with the error line "This host's time limit for one answer ran out while others were waiting."
   - **When an answer ends:**
     - record the model as last used
     - record the answer for usage and typical times (from the final `done` line)
     - start the "don't switch mid-task" window
     - wake the line
10. **The host's own chat engine:**
    - It is started with `OLLAMA_NUM_PARALLEL = chat_parallel`. This needs a new `node.json` key, `ollama_env` (added to `CONFIG_KEYS`, merged by `_ollama_spawn`).
    - On cards under 12 GB it is also started with `OLLAMA_MAX_LOADED_MODELS = 1`.

### 4.11 Pictures and chat on one card (`one_card_both`)

This applies to cards in both `assign.image` and `assign.llm`: the 4050 if pictures move there, and the Mac.

With **Take turns** (the default here), the card is in either a picture phase or a chat phase:

- **Moving from pictures to chat:**
  - A guest chat request waits for a running guest picture to finish, not for the whole turn.
  - If ComfyUI is idle, the host sends `POST /free {"unload_models":true,"free_memory":true}` before admitting chat.
- **Moving from chat to pictures:**
  - Before a guest picture is forwarded, the idle chat models on that card are unloaded (`keep_alive: 0`, sent by the host).
  - The owner's own model is not unloaded within 2 minutes of the owner's last message.
- **Taking turns between the two:**
  - While pictures are waiting, chat can keep the card for at most 3 minutes in a row. Then one picture runs.
  - While chat is waiting, at most 2 pictures run before chat gets a turn.

The owner's direct use is not refereed (the host can't hold it). ComfyUI and Ollama both fall back to system RAM
when memory is short, so this costs speed, not crashes.

**Both at once:** no unloading and no phases.

### 4.12 Game guard and the away check (read-only, one-shot)

**Decision points** (at most one nvidia-smi run per card every 30 s):

- before offering a turn or starting the engine for one
- when someone joins
- a guest `engine-start`
- when the watcher sees a guest job start or end
- `keep_warm` at release
- "Check again" from a waiting person (at most once a minute)

**Detection, on Windows:**

1. **The full-screen check.** One call to `shell32.SHQueryUserNotificationState` through ctypes, with no GPU access. Results 2 (busy), 3 (D3D full-screen) or 4 (presentation) mean a full-screen app is up.
2. **Which card.**
   - If a full-screen app is up, run one `nvidia-smi --query-gpu=uuid,memory.used,utilization.gpu --format=csv,noheader`.
   - For each card: other programs' memory = `memory.used` − (ComfyUI `torch_vram_total` from `/system_stats`, if our engine runs there) − (Σ Ollama `size_vram` from `/api/ps` on that card).
   - Per-process memory shows as N/A on Windows (WDDM), so this card-level number is the reliable form.
   - **A card counts as gaming if** other programs' memory ≥ its **idle baseline** + `game_guard_gb`, or utilization ≥ 50% while our engines on it are idle.
   - The **idle baseline** is the lowest "other programs" figure recorded at a decision point with no full-screen app this session. On the eGPU the desktop itself uses memory, so the figure is never absolute.
   - If nvidia-smi fails, every card that drives a display counts as gaming. The safe side is the game's.
3. **No full-screen app:** no nvidia-smi run, and no game. A windowed game is missed; the **Gaming** button or the launch shortcut covers it.

**On macOS:** there is no game guard. The Gaming button is hidden.

**When a game is found:**

- The card goes to `gaming` (automatically).
- `game_action` is applied, as in §4.8 Gaming.
- Automatic gaming ends at the next decision point where the check finds no game.

**Honest limit:** a guest picture that started before the game can run into the first moments of play, until its next job event. The Gaming button and `share_ctl.py` stop it at once.

**Away check:** `GetLastInputInfo` (Windows) or `ioreg -c IOHIDSystem` (macOS), once, at the same decision points.

### 4.13 Bookings, Ask me first, and sharing hours

- **Booking rules:**
  - Bookings use epoch times and are shown in each computer's local time.
  - Each must fit within `hours`, `book_max_minutes`, `book_days_ahead` and `book_per_day`, and must not overlap another booking on the same card.
  - A clash is refused with `409 {"error": "Sara has 7:00–7:30 booked."}`.
  - With `book_approval` on, a booking stays `pending` until the owner presses Approve.
- **When a booking starts:**
  - 5 minutes before: a reminder to the booker, and a "turn ends at 8:00 (booked)" warning to the holder.
  - At the start: the holder is drained (graceful), and the booker gets a booking turn until the end time.
  - If nobody shows up within `noshow_minutes`, the slot is released. A booking that starts while the host is off becomes `missed`.
- **Ask me first:** a join creates an `asking` ticket and a notice to the owner. Allow puts the person in line, or starts their turn if the card is free. "Allow for today" covers that person on any card until midnight.
- **Sharing hours:** the scheduler's single timer fires at each start and end edge. A turn that crosses the end is warned and then drained, like a booking. Bookings can't be made outside the hours.

---

## 5. Engine lifecycle: leases and keep-warm

### 5.1 In the agent (`engines.json`, under the existing `FileLock`)

Each `running[port]` record gains:

```json
"leases": {
  "L-3f9a": {"holder": "proc", "pid": 4120, "pid_start": 1763041122.4, "role": "owner", "by": "suite",
             "label": "Visual Builder · Flux Schnell", "since": 1763041200},
  "L-0c2e": {"holder": "proc", "pid": 7720, "pid_start": 1763039000.2, "role": "owner", "by": "bootleg",
             "label": "Bootleg Claude"},
  "L-77c1": {"holder": "proc", "pid": 9932, "pid_start": 1763040001.0, "role": "host", "by": "host",
             "label": "Shared with other computers"},
  "L-a810": {"holder": "named", "name": "pc-suite@3e1170c0", "expires": 1763084400, "role": "owner", "by": "ssh-suite"},
  "L-w001": {"holder": "warm", "expires": 1763041500, "role": "host", "by": "host"}
}
```

**When a lease is live:**

- `proc`: while `same_process(pid, pid_start)` is not False.
- `named` and `warm`: while `expires > now`.
- Records written by older code have no leases. They count as "unknown, live while the process lives" and are never swept; only `engine-stop` stops them.

**Commands:**

| Command | Answer |
|---|---|
| `engine-start … [--lease-pid P \| --lease-name N --lease-ttl S] [--lease-role owner\|host] [--lease-by B] [--lease-label T]` | As today, plus `"lease":"L-…","users":[{role,by,label}]`. The lease is added inside the lock **also when adopting** (`already`). Then the poke (§4.9). |
| `engine-release --lease ID [--keep-warm S]` | Removes the lease and drops dead ones. If no live lease is left: with `S > 0`, a `warm` lease is added and the engine keeps running; otherwise it is stopped through the existing `engine_stop` safety checks. Adopted engines (the Mac's Ollama app) are never stopped. Answer: `{"ok":true,"released":true,"stopped":[ports],"still_used_by":[{role,by,label}],"warm_until":t\|null}`. There is **no `message`** unless something failed, so `stop_refusal` reads it as done. |
| `engine-release --lease-name N --all` | Drops every named lease with that name (the PC Suite's start-up clean-up on ssh hosts). |
| `engine-sweep [--port N] [--kind comfy\|ollama\|all]` | Stops our (non-adopted) engines that have no live lease. Answer: `{ok, stopped}`. Whoever set the warm lease runs this when it expires. |
| `engines` | Rows gain `users:[{role,by,label,live}]` and `warm_until`. |
| `--owner-pid P` | Kept for compatibility; becomes a `proc` lease with role owner. This fixes the overwrite (G3). |
| `engine-stop` | Unchanged: a forced stop (owner only through host.py, the Stop buttons, the exit sweep). |

In host.py, `AGENT_VALUED` (L150) gains `--lease-pid --lease-name --lease-ttl --lease-role --lease-by --lease-label
--lease --keep-warm`. Guests are refused all of them with 403, as `--owner-pid` is today. host.py adds its own.

### 5.2 Who holds what

- **The Suite on this PC (local).**
  - `Engine._start` passes `--lease-pid <suite pid> --lease-role owner --lease-by suite --lease-label <first window title>`.
  - One lease per Engine object. The Suite already counts windows per engine (`_engine_in_use`).
  - Fix for G2: local `started_here = not r.get("already")`.
  - `_finish_stop` calls `engine-release --lease <id>`, with `--keep-warm 60·keep_warm_minutes` only while sharing is on and no full-screen app is up. Otherwise it releases at once.
  - The **Stop** buttons (hub, admin Engines tab) still use `engine-stop` (force), after a confirmation that names the other users from `users[]`: "Sam is using it — stop it for everyone?"
- **The Suite on an ssh host (the Mac).**
  - It uses `--lease-name pc-suite@<pc host_id> --lease-ttl 43200` and renews on each `ensure`.
  - It releases when the window closes and when the Suite exits.
  - At start-up it runs `engine-release --lease-name pc-suite@<id> --all`.
- **Bootleg Claude (local `LlmEngine`).**
  - `--lease-pid <own pid> --lease-by bootleg`.
  - Fix for G3: `started_here = not (adopted or already)`.
  - `release()` calls `engine-release`.
- **host.py.**
  - **One lease per engine:** `--lease-pid <host pid> --lease-role host --lease-by host`. It holds the lease while any of these is true:
    - a guest ref
    - a turn or a `ready` ticket
    - saved pictures due on that card
    - a prewarm
    - its own chat-engine use (this replaces `--owner-pid`)
  - **Guest refs** (in memory) lapse after 5 minutes without contact. When the last ref and turn are gone, a keep-warm timer runs for `keep_warm_minutes`, then host.py calls `engine-release` (which stops the engine only if no owner lease is left).
  - **A guest's `engine-start`** through `/v1/agent` adds a ref (plus an automatic join in Take turns). It starts or adopts the engine only if the card is `free`, `ready` for them, or already running. Otherwise it answers `409` with the sharing state (§6.1).
  - **A guest's `engine-stop`** through `/v1/agent` only drops that guest's ref. It answers `{"ok":true,"stopped":[port],"released":true,"still_running":true}`, with no `message`, so an old client's `stop_refusal` reads it as stopped. host.py must **not** run `_after_stop` on that answer, so the proxy stays open. This replaces `_user_engine`/`_user_engine_stop` (G1).
  - **`HostServer.stop()`**, which replaces `_stop_own_engines`:
    1. ends every turn with the leftovers saved
    2. cuts guest connections
    3. releases its leases with no keep-warm

    Engines that still have an owner lease keep running, so the owner's open windows carry on. Turning sharing off no longer kills the owner's ComfyUI.
- **Sweeps.**
  - The Suite's start-up sweep stays `engine-stop --all --kind comfy`. No legitimate ComfyUI lease can survive a Suite exit; Bootleg Claude's chat engines are kept as today, through their lease, `_orphan`, or both.
  - The exit sweep stays a forced stop, so **nothing outlives the Suite**.
  - host.py dying (crash) leaves dead `proc` leases. Those count as no lease, and the next release or sweep collects them.

---

## 6. HTTP API and saved state

### 6.1 New and changed endpoints (same authentication as today; owner = `role:"admin"`)

| Method and path | Who | Request → answer |
|---|---|---|
| `GET /v1/share/state?since=REV&wait=25` | any paired | Long-poll: returns at once if `rev > since`, otherwise waits at most 30 s. Also counts as a heartbeat. The answer is the caller's view (below). |
| `POST /v1/share/join` | guest, Counts as me | `{"card":"nvidia:GPU-…"\|"any","kind":"image","app":"Flux Dev"}` → `{"ok":true,"ticket":{…},"state":"active"\|"ready"\|"waiting"\|"asking","position":2,"eta":[5,15],"engine_running":true}` (safe to repeat) |
| `POST /v1/share/leave` | guest | `{"ticket":"t_9f"}` → `{"ok":true,"dropped_saved":1}` |
| `POST /v1/share/start` | holder | `{"ticket"}` → `{"ok":true,"turn":{…},"proxy_port":9188}` (optional: the first connection also starts the turn) |
| `POST /v1/share/done` | holder | `{"card"}` → ends the turn with no grace ("I'm done") |
| `POST /v1/share/let-next-go` | guest | `{"ticket"}` → `{"ok":true,"position":3}` |
| `POST /v1/share/check-again` | guest | `{"card"}` → `{"ok":true,"state":"free"\|"gaming"\|…}` (at most once a minute) |
| `GET /v1/share/bookings` · `POST /v1/share/bookings` · `DELETE /v1/share/bookings/<id>` | guest (own), owner (all) | POST `{"card","start":1794730000,"minutes":30,"note":"video"}` → `{"ok":true,"booking":{…,"state":"confirmed"\|"pending"}}` or `409 {"error":"Sara has 7:00–7:30 booked."}` |
| `GET /v1/share/settings` · `PUT /v1/share/settings` | GET: anyone (guests get the public part); PUT: owner | GET → `{settings, schema}`; PUT is a partial update → `{ok, settings}` or `400 {error, key}` |
| `GET /v1/share/people` · `PUT /v1/share/people/<client_id>` | owner | `{"nick":"Dad","vip":true,"counts_as_me":false,"can_use":"pictures","blocked_until":null}` |
| `POST /v1/share/owner` | owner key **and** loopback (like `/v1/shutdown`) | `{"card":"<id>"\|"all","action":"use_now"\|"gaming"\|"give_back"\|"pause"\|"resume","how":"after_job"\|"now","until":"apps_closed"\|"manual"\|"minutes","minutes":60}` → `{"ok":true,"state":"owner","waiting_for":"Sara's picture (about 25 s)","affected":[{"name":"Sara","what":"bumped, 9 min saved"}]}` |
| `POST /v1/share/admin` | owner | `{"action":"end_turn"\|"add_time"\|"move"\|"remove"\|"give_turn"\|"allow"\|"allow_today"\|"not_now"\|"approve_booking"\|"decline_booking","card","ticket","to":1,"minutes":10}` → `{"ok":true}` |
| `POST /v1/share/poke` | owner key **and** loopback | `{"port","device","change"}` → `{"ok":true,"note":"…"\|null}` |
| `GET /v1/share/usage?days=7` | owner | `{"people":[{"id","nick","image_minutes","contended_minutes","chat_answers"}]}` |
| `GET /v1/share/outbox` · `GET /v1/share/outbox/<prompt_id>/<n>` · `DELETE /v1/share/outbox/<prompt_id>` | guest (own) | `{"items":[{"id","card","finished","status","title","files":[{"n":0,"name","kind":"image","bytes"}]}]}` / the file's bytes / `{ok}` |
| `POST /v1/pairing-code` (changed) | owner | adds an optional `{"pass":{"hours":4,"label":"Cousin Mo"}}` |
| `GET /v1/hello` (changed) | anyone | `"version":2,"features":["sharing"]` (`HOST_VERSION = 2`) |
| `GET /v1/me` (changed) | paired | adds `"share":{"api":1,"vip":true,"can_use":"pictures","pass_until":null}` |
| `POST /v1/agent` `engine-start` / `engine-stop` (changed) | guest | §5.2. `engine-start` on an unavailable card: `409 {"error":"The owner is using the RTX 5070 Ti right now. You're 1st in line.","sharing":{"ticket":"t_9f","state":"waiting","position":1,"eta":null}}` |
| `*/ollama/*` (changed) | paired | §4.10 |
| Proxy-local: `GET /__aihost/overlay.js`, `GET /__aihost/state?since=&wait=25`, `POST /__aihost/act {"action":"leave"\|"done"\|"let_next_go"\|"check_again"\|"rejoin"}` | the person on that proxy (cookie, plus header `X-AIHost: 1` on POST) | The same view as `/v1/share/state`, for this card. |

An example `state` answer (with `show_names` off, names other than "you" become `null`):

```json
{"rev":1842,"now":1794700000.5,"access":"everyone","mode":"turns","paused":false,"message":"Gaming after 9 pm",
 "you":{"id":"a1b2","name":"Sara","vip":true,"can_use":"both","today_minutes":34,"daily_limit":null},
 "cards":[{"id":"nvidia:GPU-aaaa…","name":"RTX 5070 Ti","services":["image"],"state":"in_use","why":null,
   "holder":{"name":"Dad","vip":false,"kind":"line","ends_at":1794700420,"ending":false,"you":false},
   "engine":{"running":true,"proxy_port":9188},
   "line":[{"ticket":"t_9f","name":"Sara","vip":true,"position":1,"eta":[5,15],"state":"waiting",
            "app":"Flux Dev","saved":1,"you":true}],
   "bookings":[{"id":"b_12","name":"Ali","start":1794706000,"end":1794707800,"state":"confirmed"}]}],
 "chat":[{"card":"RTX 4050","loaded":["qwen3:8b"],"house":"qwen3:8b","answering":1,"waiting":2,"you":"idle"}],
 "notices":[{"id":"n_5","kind":"your_turn","card":"nvidia:GPU-aaaa…","text":"It's your turn on the RTX 5070 Ti!","at":1794700001}]}
```

- **Notice kinds:**
  - turns: `your_turn{expires_at}`, `next_up`, `turn_ending{minutes_left, next}`, `turn_ended{why: time|idle|done|limit|booking, saved}`, `bumped{by: owner|booking, saved_minutes}`, `missed`, `removed`
  - Ask me first: `asking`, `allowed`, `not_now`
  - bookings: `booking_soon`, `booking_started`, `booking_released`
  - card state: `card_paused`, `card_resumed`
  - pictures: `saved_failed{reason}`, `job_done`
  - limits and passes: `allowance_low`, `pass_ending`
  - owner only: `approval_request`, `waiting_on_your_hold`, `card_problem`
- Clients track the last notice id they have seen.

### 6.2 Saved state (in `~/ai-host/`, written atomically with `agent._save`; bad values fall back to safe ones on load)

| File | Content | Written |
|---|---|---|
| `share.json` | `{version, settings, people:{client_id:{nick,vip,counts_as_me,can_use,blocked_until}}, paused_until, house_model, ctx_pins}` | on owner changes |
| `share_bookings.json` | the bookings; finished ones older than 30 days are pruned | on change |
| `share_line.json` | snapshot of tickets, turns (with saved minutes) and hand-backs, plus `rev` | debounced 2 s. Restored only if under 10 min old: tickets come back as `away` and have 5 min to check in; whoever held a turn comes back first with their minutes. |
| `share_held/<client_id>.<card8>.json` | saved pictures (bodies) | on change; deleted when empty. Kept 24 h; for an unpaired person, kept 1 day. |
| `share_usage.jsonl` | `{t, person, card, kind: turn\|job\|answer, minutes, contended_minutes, model, sig}` | appended; rotated at 1 MB like `host.log`. Today's totals are kept in memory. |
| `share_outbox.json` | My pictures index: `{person: [{prompt_id, card, finished, files:[{subfolder, filename}]}]}` | on job end; kept 7 days |
| `clients.json` | entries may carry `"expires"` (guest pass) | on pairing |
| `engines.json` | `leases` (§5.1) | agent |

**New code:**
- `node/share.py` (stdlib), containing:
  - `Schema/Settings`, `People`, `Board` (cards, tickets, turns, bookings, `pick_next`, ETAs)
  - `Clock` (the single timer thread on a `Condition`, with an injectable time source)
  - `ChatGate`, `EngineWatch`
  - `Effects` (every I/O call behind one interface, for tests)
  - `Persist`
- `node/share_ctl.py`
- `node/host_ui/overlay.js`

**Lists to update:**
- `share.py` is added to `host.py` `CODE_FILES` (L171).
- `share.py`, `share_ctl.py` and `host_ui/overlay.js` are added to `compute_nodes.AGENT_FILES` (L56).

---

## 7. UI

### 7.1 Admin page: a new **Sharing** tab (first in `#tabs`, `admin.html` L103)

It long-polls `/v1/share/state` only while the tab is visible. An `AbortController` stops it on a tab switch,
the same discipline as `TIMERS`.

1. **Top bar:**
   - **Sharing: On / Paused ▾**
   - Who can use my cards (Access, inline)
   - the mode in plain words
   - **Take all my cards back**
   - the message box
2. **Approval banner** (Ask me first), on every tab: "Sam wants the RTX 5070 Ti · **Allow** · Allow for today · Not now".
3. **Live board**, one panel per shared card:
   - name and state chip
   - the holder with a time-left bar ("Dad · 6 min left")
   - "1 picture running · 2 waiting"
   - the line: position, ★, app, ETA range, "1 saved", and **⋯** (Give turn now · Move up · Move down · Remove)
   - bookings in the next 24 h, with Approve/Decline when approval is on
   - card buttons: **Use it now ▾**, **Gaming ▾** / **Done gaming**, **Give it back**, **End turn**, **+10 min**
   - a chat row: loaded model(s), "answering Sam · 2 waiting (gemma3:12b)", **Make house model**
4. **Basics**: the §3.2 rows, each with a one-line help text.
5. **People and VIPs**: the §3.3 table, plus **Make a guest pass**.
6. **More options** (`<details>`): the §3.4 groups, drawn from the schema.
7. **Usage**: the last 7 days.

Other tabs:
- **Computers** gains the ★ and rename.
- **Engines** rows show "Used by: you (2 windows), Sam". **Stop** asks before stopping for everyone.

### 7.2 The owner's hub strip (`suite.py`, target = This computer, sharing on)

> Sharing · RTX 5070 Ti: Sam's turn (12 min) · 1 waiting · **Use it now** · **Gaming** · **Sharing settings**

- Approval requests and "Sam has waited 10 min for the card you're holding — give it back?" appear here.
- They never call `window.show()` or steal focus, and they are held back while a card is `gaming`.
- It uses one long-poll per hub (owner key on loopback, `wait=50`), only while sharing is on.

### 7.3 The guest hub (`suite.py`, target = a LAN host)

- On the ComfyUI and Visual Builder tiles, one line per card:
  - "RTX 5070 Ti · Dad's turn · 6 min left · 1 waiting", or
  - "RTX 4050 · free", or
  - "RTX 5070 Ti · the owner is using it"
- **Buttons:**
  - **Reserve this card**, or **Leave the line** ("You're 2nd · about 10–20 min")
  - **Book a time**: a dialog with Today, Tomorrow, …; start time in 15-minute steps; length; and a day strip showing bookings and the sharing hours
  - **I'm done** while you hold a card
  - **My pictures (3 new)**
- The owner's message is shown in small text.
- `node_gpus` adds `share` from a single `GET /v1/share/state`.
- **Long-poll thread:** one per host, only while this computer has a ticket, a turn, or a booking within the hour. On errors it backs off 2, 5, 10, then 30 s. After 5 minutes it shows "Lost touch with STUDIO-PC".

### 7.4 Visual Builder and the ComfyUI tile

- **The card picker** (`renderNode`, `vb_ui/index.html` L398) shows each card's state: "RTX 5070 Ti — Dad's turn (about 10–15 min)".
- **Opening an app on a LAN host:** `open_app` first calls `join`.
  - **`active`/`ready`:** opens as today.
  - **`waiting`, engine running, `get_ready` on:** opens the app now. The overlay shows "2nd in line"; Run saves the picture.
  - **Otherwise:** the window opens on a new local page, `vb_ui/wait.html`, served by the existing `StaticServer` with a `WaitApi` js_api (a Python long-poll thread). It shows:
    - a big position number, "about 10–20 min", and who is using the card (if names are shown)
    - the owner's message
    - "Your app opens by itself when it's your turn"
    - **Leave the line** · **Let the next person go first** · **Book instead**
    - "**Use the RTX 4050 instead (free now)**", when that applies
  - **On `your_turn`:**
    1. chime and taskbar flash
    2. `_ensure_engine`
    3. `win.load_url(engine.open_url)`
    4. inject the app as today; `vb_app.js` is re-injected on `loaded`
  - **Window bookkeeping:**
    - The waiting window is registered in `_engine_windows`, so `_engine_in_use` stays right.
    - `_open_on_engine` must not keep its `_opening` slot or claims while waiting.
    - Closing the waiting window leaves the line.
- **Message wording:** none of the host's messages match `BUSY` (L301). A `409` from `engine-start` that carries `sharing` turns into the waiting room, not an error.

### 7.5 Inside the window: the overlay (injected by the proxy) and the fallback page

The overlay is injected by the host, so it reaches old Suites and plain browsers too.

- **Where it lives:** a pill at the top right. It long-polls `/__aihost/state` on the engine's own origin.
- **What the pill says:**
  - "RTX 5070 Ti · 2nd in line (about 5–15 min) · 1 saved"
  - "Your turn · 14:52 [I'm done]"
  - "Dad's turn · 6 min left · you're next"
- **Banners:**
  - two minutes left: "2 minutes left. Lina is next."
  - turn ended: "Your turn is over. 2 pictures are saved for your next turn. [Get back in line]"
  - bumped: "The owner needed the card. You're first when it's back, with 9 minutes still yours."
  - closed or paused, with the owner's message
- **Sound:** a short WebAudio chime on "your turn".
- **The fallback waiting page** (`html` class when the person may not view): a small page that refreshes itself every 15 s. It shows the position, the estimate and the owner's message, and reloads into ComfyUI once the person is admitted (the Suite's `loaded` hook then injects the app as usual).

### 7.6 Bootleg Claude

- `ollama_brain` sends `X-AIHost-Wait: lines` when the target is a host door (LAN, or the local door).
- **`_consume` changes:**
  - It passes each `aihost` line to `host_link.on_wait(info)`. `gui.py` shows it through the existing `modelStatus` above the composer: "Waiting for STUDIO-PC · 2 ahead · about 20–60 s (switching models)", or "Paused by the owner — 'back at 9'".
  - It starts its first-token clock at the first non-waiting line, so learned speeds and load times aren't skewed by waits.
  - An `{"error", "aihost":{"status":N}}` line that arrives before any content raises the same `RuntimeError("ollama N: …")` as `_post`. `step()` wraps `_consume` in its retry loop for that case only, so the retry without `think`/`tools` still works through a streamed refusal.
- **Stop** (unchanged) closes the stream, which takes the request out of the line.
- **Model picker:** on a host, models already loaded there are marked "loaded now · instant", and others "may wait for a model switch".
- **Warm-up:** keystroke warm-ups go through as before; the host defers them (§4.10).

### 7.7 Notifications (exact wording)

| When | Who | Text | Where |
|---|---|---|---|
| joined | guest | "You're 2nd in line for the RTX 5070 Ti, about 10–20 minutes. Your app opens by itself when it's your turn." | strip, waiting room, overlay |
| next up | guest | "You're next on the RTX 5070 Ti (about 3 min)." | overlay, hub |
| your turn | guest | "It's your turn on the RTX 5070 Ti! Start within 2:00 or it goes to the next person." | hub + chime + taskbar flash, overlay |
| 2 min left | guest | "2 minutes left on the RTX 5070 Ti. Lina is next." | overlay |
| turn ended | guest | "Your turn is over and Lina has the card now. Your last picture finished. 2 saved pictures will run first thing next turn." | overlay, hub |
| idle hand-on | guest | "You hadn't run anything for 3 minutes and someone was waiting, so the card went to Sam. Get back in line any time." | overlay |
| bumped | guest | "The owner needed the RTX 5070 Ti, so your turn is paused. You're first when it's back, with 9 minutes still yours." | overlay, hub |
| resumed | guest | "The card's back — your turn continues (9 min)." | overlay, hub |
| missed | guest | "You missed your turn, so you've moved back one place." | hub |
| booking soon | guest | "Your booking on the RTX 5070 Ti starts in 5 minutes." | hub, overlay |
| saved failed | guest | "1 saved picture couldn't run again: <ComfyUI's reason>." | overlay, hub |
| picture done | guest | "Your picture is ready (My pictures)." | hub badge |
| pass ending | guest | "Your guest pass for STUDIO-PC ends in 15 minutes." | hub, overlay |
| approval | owner | "Sam wants the RTX 5070 Ti. Allow / Allow for today / Not now" | admin banner, hub strip (no focus steal; held back while gaming) |
| waiting on your hold | owner | "Sam has waited 10 min for the RTX 5070 Ti you're holding. Give it back?" (once) | hub strip |
| card problem | owner + affected guests | "The RTX 5070 Ti went offline. Turns on it are paused; time is owed." | hub, overlay |

---

## 8. Edge cases

1. **A guest's Suite crashes while holding a turn.** The OS closes its sockets, so the proxy sees the WebSocket close. After 60 s with no WebSocket and no heartbeat:
   - If nothing is queued or saved, the turn ends.
   - If jobs are queued, they finish within the deadline or the idle rule, and the outputs go to My pictures.
   - A page reload reconnects within seconds and doesn't trigger this.
2. **A client sleeps or loses the network** (no FIN). TCP keepalive notices in about 1 minute and the heartbeat in about 2, then the same as case 1. Guest refs lapse at 5 minutes, then keep-warm runs, then the engine stops unless the owner holds a lease.
3. **A waiting client disappears.** Its ticket goes `away` after 3 minutes and keeps its place for 10. If its turn comes while it is away, it is skipped once, then removed.
4. **Owner override in the middle of a job** (§4.8):
   - "My pictures go first": nothing is cut.
   - "After their current picture": their waiting jobs are saved, and the running one finishes, up to `finish_max`.
   - "Right away": the running picture is interrupted by `prompt_id` and saved.

   In every case the person comes back first with their minutes. An override that arrives during a graceful drain only switches it to "now".
5. **The owner opens a window just to look.** Under the default policy nothing happens until the owner actually runs something. Even then the guest only waits behind the owner's pictures.
6. **VIP floods.** With `vip_max_pass = 2`, every regular person gets a turn after at most 2 VIP turns. With 0, VIPs only win ties. VIPs among themselves are first come, first served. A bumped person ranks above VIPs.
7. **Any-card tickets.** Picking one and removing it from the other lines happen in one locked step, so a ticket is never served on two cards. A card in `gaming` or `paused` is skipped for them.
8. **One card each.** A person holding card A is skipped on card B while anyone waits for any card. A VIP is no exception.
9. **Host restart** (the Suite closed or crashed).
   - Engines stop as today (exit sweep, or `--parent-pid`).
   - On the next start the line is restored from `share_line.json` if it is under 10 minutes old, and saved pictures and bookings survive.
   - Clients' long-polls fail and back off. Re-joining with the old ticket id restores the place.
10. **Sharing turned off with people in line.** Every ticket ends with `card_paused` ("STUDIO-PC stopped sharing for now — your 2 saved pictures are kept"). Guest connections are cut. The owner's engines keep running on their own leases (§5.2).
11. **The owner unassigns a card while it is in use.** The card goes `off`: the turn drains, the line dissolves with a notice, and any-card tickets keep their other cards.
12. **The engine fails to start for someone's turn.**
    - The clock doesn't start.
    - It is retried once. After that the card goes `error`, the board alerts the owner, and waiting people are offered the other card.
    - An eGPU drop (connection refused or `gpus` error) is handled the same way, with the time owed.
13. **The engine crashes during a turn** (out of memory). The proxy returns its waiting page or a 502. Only that **holder's** next request restarts the engine (once), and the deadline moves later by the restart time.
14. **A saved picture can no longer run** (model deleted, node missing). It gets a `saved_failed` notice with ComfyUI's reason and is dropped.
15. **A saved picture's `clientId` is stale.** It is rewritten to the person's newest WebSocket `clientId`. If they have none yet, submission waits up to 30 s for their first connection, then sends anyway (the result lands in My pictures).
16. **Old clients:**
    - Guests are auto-joined; they get the overlay and the fallback page from the host; a guest stop is read as "stopped"; the `409`s are plain English.
    - Old Bootleg Claude is held silently for up to 600 s, then gets a 503.
    - A new client talking to an old host gets `404` on `/v1/share/*` and behaves as today.
17. **Chat Stop while waiting.** The status-line write fails and the request leaves the line. Non-streaming requests are held up to 600 s, then 503.
18. **Agent task across a swap.** The don't-switch window keeps the model during tool steps. If the window runs out (a slow tool), the next step may wait behind one other model's answer, shown as "switching models".
19. **The Mac host.**
    - One `mps` device holds both services, so the referee always applies unless set to "both at once".
    - There is no game guard or Gaming button; the away check uses `ioreg`.
    - Before a picture turn starts, `memory_pressure` is checked once and refuses on "critical".
    - Its chat engine is the adopted Ollama app, which is never stopped: holds and "Nobody right now" only refuse guests in `/ollama`.
    - Its host.py may run continuously (nohup). The clock thread waits with no timeout when nothing is scheduled, so it uses no CPU.
    - The queue matters there only once the Mac is shared on the LAN. PC-Suite leases use `named` leases (§5.2).
20. **Sharing hours close during a turn.** Handled like a booking start: warn, drain, pause. **A daily limit is reached during a turn:** the turn is never cut; the person goes to the back afterwards.
21. **Unpairing, a guest pass ending, or a block.** `drop_token` runs (as today), plus `share.forget(person)`, which removes tickets, refs and bookings. Saved pictures are kept 1 day in case the person is paired again.
22. **Clock changes and daylight saving.** Bookings use epoch times. Hours are re-evaluated with `time.localtime` at each edge, and timers use `time.monotonic`.
23. **Abuse.** One ticket per card per person, 6 joins per minute, `max_line`, `jobs_per_person`, the body caps, and the existing per-IP connection caps.
24. **A guest sends a non-UUID or colliding `prompt_id`, or another person's `client_id`.** It is replaced (§4.4). A guest can never hide a job from attribution, because the tag is always set by the host.
25. **The owner's key is used through the proxy** (a browser on another computer). It is treated as the owner: raw pipe, untagged, first.

---

## 9. Phased build plan and tests

| Phase | Build | Tests |
|---|---|---|
| **0. Quick safety fixes** (½ day) | - local `Engine._start`: `started_here = not already` (G2)<br>- local `LlmEngine._start`: `not (adopted or already)` (G3)<br>- `_user_engine` requires `by == caller` (G1)<br>- guest `engine-stop` of an engine others use answers "released, still running" (no `_after_stop`) | - Unit: `_user_engine` with two guests<br>- **Manual:** guest A starts, guest B uses it, A closes, B's picture survives<br>- **Manual:** the owner opens the same card as a guest, then closes it; the guest survives<br>- **Manual:** Bootleg Claude closes while a guest chats; the answer survives |
| **1. Leases + guest safety** | - agent: lease options, `engine-release`, `engine-sweep`, `users[]` in `engines`, `--owner-pid`→lease, the poke<br>- compute_nodes / suite / host_link: leases, release, keep-warm Timer<br>- host.py: one lease per engine + guest refs; `stop()` hands engines back<br>- proxy **per-request mode** with the guest route table (§4.3), guest numbering from 10⁹, `aihost_person` tags<br>- `/ollama` unload shield, `keep_alive` clamp, deferred warm-ups<br>- `HOST_VERSION=2` | - Unit (stdlib `unittest`, fake pids via `same_process` stubs): every close order across 2 guests + owner + Bootleg; warm lease expiry then sweep; dead-lease collection; exit sweep still stops all ComfyUI; `host.stop()` with an owner lease keeps the engine<br>- Integration: a stdlib **fake ComfyUI** (HTTP + minimal WS: `/prompt` with `number`/`prompt_id`/`extra_data`, `/queue`, `/interrupt`, `/history`, `/free`, `/api/jobs`, status broadcasts, set job lengths). A guest's global `/interrupt` and `/queue clear` leave the owner's job alone; an owner prompt runs before queued guest prompts; a recorded real frontend session replayed through the proxy loads and runs. |
| **2. Turns, line, VIPs, owner override** | - `node/share.py`: Board, `pick_next`, Clock, EngineWatch, drain + saved pictures, admission<br>- `/v1/share/state/join/leave/start/done/let-next-go/check-again/owner/admin/poke/people/settings`<br>- overlay.js + fallback page<br>- admin Sharing tab (board, basics, People/VIP, More options from the schema)<br>- the owner policies, Use it now, Gaming (manual), Pause | - Table-driven fake-clock tests for `pick_next` (owner/give/booking/hand-back/VIP passes/least-used), deadlines (none until someone waits; late joiner grace; clock pause for owner jobs), ETAs<br>- **Race tests:** a submit 1 ms before and after draining; owner "right away" during a graceful drain; a double join; a show-up timeout vs a late connection; two any-card picks at once<br>- Restore from a snapshot under / over 10 minutes old<br>- Message grep: no "think"/"tools" in `/ollama` messages, nothing matching `busy\|try again in a moment` in Visual Builder-facing messages |
| **3. Client experience** | - hub card lines + Reserve / Leave / I'm done<br>- `vb_ui/wait.html` + `WaitApi`<br>- auto-open + chime + `FlashWindowEx`<br>- toasts for poke notes<br>- the owner's hub strip + approvals<br>- the VB picker states | - **Manual, two computers** (the laptop or Mac as guest, the PC as owner): join while busy (position and estimate right); turn offered; auto-open; bump mid-picture (saved, owed time, resume first); "get ready" picture starts by itself with progress shown<br>- An old Suite build still works through walk-in, the overlay and the fallback page |
| **4. Chat gate + Bootleg Claude** | - classification, line, round-robin, loaded-model preference, don't-switch window, `chat_parallel` + `ollama_env`<br>- status lines (`X-AIHost-Wait`), streamed errors, old-client hold + 503, `same_ctx`, house model, `chat_max_answer_minutes`, `chat_per_hour`<br>- the local door (`local_host_door`) for the owner's chat<br>- Bootleg `on_wait` + composer status + streamed-error retry | - A stdlib **fake Ollama** (NDJSON, set load times, `/api/ps`, `/api/tags`): 3 simulated people on 2 models; swaps stay bounded; nobody waits longer than `swap_wait_seconds` + one answer; agent steps are not split by a swap; Stop removes a waiter; an old client gets the 503; the think/tools retry works through a streamed 400<br>- **Manual on the 4050:** a Bootleg agent task while a guest chats on another model |
| **5. Bookings, time rules, limits, games** | - bookings (+ approval, no-show, stand-in turn), Ask me first, sharing hours, away check<br>- daily allowance + usage view<br>- game guard (full-screen check + nvidia-smi at decision points) + `share_ctl.py` + Gaming auto-release<br>- the memory referee (`one_card_both`) | - Fake-clock tests: booking clash, a booking interrupting a turn with grace, no-show release, a stand-in ending when the booker arrives, hours edges and daylight saving, allowance soft/hard<br>- Referee order on a fake single card (free → chat → unload → picture)<br>- **Game guard is tested by the user**: they launch a game themselves and report whether the card showed "Gaming". Tests never close or kill a running game. The log must show **no** nvidia-smi run while nothing was full-screen. |
| **6. Extras** | - **All at once** (`number` rounds, long jobs quick-first, `max_job_minutes`)<br>- private pictures (prefix rewrite + filters)<br>- My pictures<br>- guest passes<br>- any-card tickets<br>- `multi_chat_cards`<br>- the Mac checks<br>- a "Sharing" section in `docs/compute-nodes.md` | - Fake ComfyUI: rounds order A,A,B,B,C,C with a late joiner placed in the right round; the owner's direct prompt runs first; a guest's `/view` of someone else's subfolder is refused; filtered `/queue` and `/history`<br>- Guest pass expiry closes connections<br>- One manual end-to-end run on the Mac host with the PC as a guest, and the Mac's Ollama app untouched |

**Files touched:**
- **New:** `node/share.py`, `node/share_ctl.py`, `node/host_ui/overlay.js`, `vb_ui/wait.html`, `node/tests/` (fake ComfyUI, fake Ollama, fake clock).
- **Edited:**
  - `node/host.py`: proxy, `/ollama` gate, routes, refs and leases, `stop()`, `CODE_FILES`, `AGENT_VALUED`, `HOST_VERSION`
  - `node/agent.py`: leases, release, sweep, the poke, `ollama_env`
  - `node/host_ui/admin.html`: the Sharing tab, plus additions to the Computers and Engines tabs
  - `compute_nodes.py`: lease options, `started_here` fixes, `local_host_door`, a share client, `AGENT_FILES`
  - `suite.py`: hub strips, the waiting flow, keep-warm, Stop confirmation
  - `visual_builder.py`: `WaitApi`
  - `vb_ui/index.html`: picker states, join before open
  - `host_link.py`: door routing, `on_wait`
  - `brains/ollama_brain.py`: header, `aihost` lines, streamed-error retry
  - `gui.py`: composer line, loaded markers
  - `docs/compute-nodes.md`

---

## Appendix: how the three designs scored, and what came from each

Scores out of 10:

| | Fidelity to the request | Buildable on this code | Simple for a non-expert | Robust (races, crashes, the owner's game) | Total |
|---|---|---|---|---|---|
| **fairness** | 9 | 8 | 6 | 9 | **32** |
| **owner-ux** | 9 | 6 | 8 | 7 | **30** |
| **creative** | 8 | 6 | 6 | 8 | **28** |

**fairness**: the base of this spec.
- **Strong points:**
  - exact queue mechanics: the ticket, turn and booking state machines; `pick_next` with a VIP pass counter; turns timed only while someone waits; hand-back; the stand-in turn for a booking
  - the `turn_id` compare-and-set drain with `inflight_submits`
  - one request per connection in the proxy
  - `aihost_person` tags kept inside ComfyUI
  - the `number`-round mode
  - schema-driven settings
  - the chat gate (loaded-model preference, don't-switch window, deferred warm-ups, unload shield, `same_ctx`)
  - TCP keepalive, snapshot restore, the test plan
- **Changed:**
  - Leases moved from host.py's memory into the agent, so they work without the host server.
  - The 5-second drain re-check became the event watcher.
  - "Private pictures" no longer wipes all history (that would have deleted the owner's too); it filters instead.
  - "Only at booked times" mode became an Access choice ("Nobody right now — bookings still count").
  - "I wait in line / I go next" owner options were dropped.
  - Fixed weekly "regular times" became sharing hours.
  - Counting skipped answers was replaced with seconds (`swap_wait_seconds`).
  - Game guard got a full-screen check and a relative baseline (an absolute GB number would trigger on the eGPU's desktop memory).

**owner-ux**:
- **Taken:**
  - leases in `engines.json` plus the agent's loopback poke (the owner's local use reaches the host with no extra Suite code)
  - the Gaming button (frees memory) and the "Use it now / Give it back" wording
  - the owner's hub strip and approvals
  - Ask me first and VIPs only, as Access choices
  - "Get ready while you wait" (saved picture under the same `prompt_id`)
  - the basics-versus-More-options split
  - the notification wording
  - model-aware chat cards
  - the first-token clock fix
  - "Tell people why a card is busy" privacy
- **Cut:**
  - the two-way framed pump (one request per connection is simpler and enough)
  - per-VIP perk checkboxes (VIP rules are universal now, as asked)
  - the 45-minute aging rule (the pass counter replaces it)
  - matching game folders through nvidia-smi process paths (unverified on Windows; the card-level heuristic is used instead)
  - typeperf

**creative**:
- **Taken:**
  - the guest security table (global `/interrupt`, `/queue clear`, `/free`, manager routes, settings and workflow writes)
  - the `filename_prefix` rewrite and response filtering for private pictures
  - the overlay injected by the proxy (reaches old clients)
  - My pictures
  - guest passes
  - "Counts as me", "Can use", and timed blocks
  - the away check
  - the full-screen check before any nvidia-smi run
  - long-job classification by output node
  - the memory referee's phases
  - `named` leases for ssh hosts
  - the opt-in `X-AIHost-Wait` header and the streamed-error retry for think/tools
  - the Visual Builder `BUSY` regex trap
  - "Use the other card (free now)"
- **Cut:**
  - "Picture by picture" as the default (a job queue held by the host is harder to explain and swaps models between people)
  - the night shift that closes the Suite by itself
  - the house-rules acknowledgement flow (the owner's message covers it)
  - most of the fixed constants that had no clear use
