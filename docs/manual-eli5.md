# AI Suite: the bird's-eye manual

*The basics of how it all works, for anyone who's done some IT. The full story, with every file,
port and flow, is in [manual-in-depth.md](manual-in-depth.md).*

## The one-paragraph version

The AI Suite lets you run AI on graphics cards you own (chat, pictures, video, sound) instead of
renting someone's cloud. One computer with good graphics cards becomes a **host**: it holds the
AI models and does the work. Other computers on the same network use it as **clients**, the way a
TV streams from a media server. Everything stays inside your network, everything between computers
is encrypted, and the app is free for anyone to use, including to make money.

## The cast of characters

| Part | What it is | Think of it as |
|---|---|---|
| **AI Suite** (the hub) | The window you open first. Tiles for each app, a host picker, setup and sharing controls. | The lobby |
| **Chat-Bot** | A chat assistant like Claude or ChatGPT, running on your own models. It can read files, use tools, and look things up on the web. | The front desk clerk |
| **The browser panel** | A side panel in Edge or Chrome. The same models read the page you're on and do things there for you. | The clerk, sitting next to you |
| **Ollama** | The engine that runs chat models (Llama, Gemma, Nemotron...). | The clerk's brain |
| **ComfyUI** | The engine that makes pictures, video and sound. It's a big node editor. | The workshop |
| **Visual Builder** | Turns ComfyUI templates into simple one-screen apps: pick a template, type, press go. | The workshop's vending machines |
| **Host server** | A small web server on the host computer. It hands out access, runs the waiting line for graphics cards, and passes requests to Ollama and ComfyUI. | The building manager |
| **Agent** | The host's helper program. It knows the graphics cards, starts and stops engines, and downloads models. | The janitor with all the keys |

## The big picture

```
   your laptop                     your network                    the host (big GPUs)
 ┌─────────────┐                                                ┌──────────────────────┐
 │  AI Suite   │ ──── encrypted (TLS) or SSH ────────────────▶ │ host server          │
 │  Chat-Bot   │                                                │   ├─ Ollama (chat)    │
 │             │ ◀─── answers, pictures ─────────────────────── │   ├─ ComfyUI, card 1  │
 └─────────────┘                                                │   └─ ComfyUI, card 2  │
                                                                └──────────────────────┘
 a friend's PC or browser ── encrypted ── with their own guest pass ──▶ (same host)
```

A computer can be both: your desktop can be a host for others and still use the Mac's models.

## Where the AI actually runs

You pick the host at the top of the hub. There are three kinds:

1. **This computer.** Its own graphics cards run everything.
2. **A computer you log in to over SSH**, like a Mac Studio. The hub logs in with your SSH key and
   drives that machine directly. Because SSH is you logging in, you're the boss there.
3. **A computer you paired with** using a 6-digit code from its owner. You're a guest.

Models live on the host. Your laptop doesn't need a big GPU, or even ComfyUI or Ollama, to use a
host's.

## Owners and guests: keys to the house

- **The owner** holds the master key (a secret file on the host called the owner key). The owner
  can change settings, add or remove models, make pairing codes, decide who goes first, take a card
  back, and delete history.
- **A guest** gets their own pass by typing a pairing code the owner made. With it they can chat and
  make pictures, taking their turn. They can't change anything.
- If you can **log in to the host over SSH**, the app reads the owner key for you, so you're the
  owner. That's why your PC can edit the Mac's settings. Keep your SSH key and that owner key file
  private: whoever has either one owns the host.
- **Your own other computers** can be paired like guests and set to "counts as me", so they skip
  the line like you do. They still can't change settings.

## Sharing graphics cards: the deli counter

Each graphics card is a counter with one worker:

- People **take a number** (join the line). Whoever's turn it is gets the card. Everyone else can
  watch and queue up pictures, which run on their turn.
- **VIPs** go ahead of regular guests.
- **The owner can step in**: take a card back right now, mark it as gaming (so a game gets the whole
  card), give it back, or pause sharing.
- Engines start when someone needs them and **stop when nobody does**, after a short keep-warm
  delay, so idle cards don't burn power.
- A **browser** can join too, with nothing installed. Open the host's address, type the code, and
  press "Open ComfyUI" on a card.

## What happens when you chat with Chat-Bot

1. You start typing, and the chosen model starts loading in the background, so it's usually ready
   by the time you press Enter.
2. You can **drop in files and pictures**. Pictures go to a model that can see; if yours can't,
   Chat-Bot switches to one that can. PDFs, Word, Excel, PowerPoint, code and text are read as
   text.
3. If your message asks about something current, it **searches the web first** and reads a few
   pages, so it isn't relying on old memory. This setting is Auto, Always or Off.
4. The model answers. It can **use tools** like reading files, running commands, or searching the
   web. Risky steps wait for your Approve or Deny, depending on the mode.
5. The answer streams in. **Effort** (low to max) trades speed for thinking depth. **Stop** halts it
   and puts your message back in the box.
6. The chat is saved on the computer you're chatting from, not on the host.

## In your browser

- Press **In your browser…** on the Chat-Bot tile, press Connect, and follow the three steps
  shown there. After that, the AI Suite button in the browser opens a panel next to any page.
- **Point** at something on the page (or drag a box around it) and pick what should happen, or just
  type what you want.
- It clicks, types and reads for you, one step at a time, and you see each step. By default it asks
  before every one. If you let it act on its own, it **still asks** before anything that sends,
  buys, deletes, agrees to or downloads something.
- Ask for a lot at once: "tick every unread email", "fill in this form". You see the **whole list**, say
  yes **once**, and it does them all and tells you if one didn't work. It fills forms in but doesn't
  send them.
- It never reads or fills in passwords, card numbers or sign-in codes: that part is yours.
- Closing the panel ends it. Nothing keeps running.

## Pictures: ComfyUI and Visual Builder

- Each graphics card gets **its own ComfyUI**, locked to that card. Two people on two cards don't
  slow each other down.
- **ComfyUI** is the full editor, for people who like wiring nodes. **Visual Builder** gives everyone
  else simple apps built from ComfyUI's templates. It downloads the models a template needs to the
  host the first time.
- Results are saved in the host's output folder.

## Security: sealed envelopes and recognising faces

- **Sealed envelopes.** Everything that goes between two computers is encrypted. The hub and the
  host use **TLS** (the same lock as https websites), and the Mac link uses **SSH**. Someone
  capturing traffic on your Wi-Fi sees only scrambled bytes. We tested this with a recording
  "sniffer" in the middle.
- **Recognising faces.** A home computer can't get a certificate from a real certificate authority,
  so each host makes its own. When you pair, the app remembers the host's key, like remembering a
  face. If the key ever changes, the app refuses to connect and says why. Browsers can't do that, so
  they warn the first time, and the host's settings page shows the fingerprint to compare.
- **Plain, unencrypted traffic** only happens inside a single computer (127.0.0.1), where nothing
  crosses the network.
- **The weak moment** is the very first pairing. Someone actively sitting in the middle of your
  network right then could pretend to be the host. After pairing, the remembered key protects you.

## Privacy: what stays and what goes out

- **Stays home:** chats, pictures, prompts, files you drop in, settings, and keys.
- **Goes to the internet:**
  - model downloads, from the Ollama library, Hugging Face or Civitai;
  - web searches and page reads, when Chat-Bot researches or uses its web tools;
  - in the browser panel: whatever the page itself loads, as if you had clicked. The page's words go
    only to your own model;
  - the daily update check, which asks GitHub for the newest release.
- **Delete all history** (Host settings › Settings) wipes the chats kept on that host and
  everything ComfyUI made there. It shows counts and sizes first, and leaves models, settings and
  keys alone.

## Official copies, modified copies, and the license

- **Free for any use**, including commercial: sell what you make, sell services built on it, or
  rent out your cards. It's a zlib-style license.
- **The original lives at https://github.com/Yeldor/ai-suite.** Official releases carry a **wax
  seal**: a signed list of every program file. At start, the app checks the seal against the
  author's key, which is built into the program.
- **Modified copies are allowed**, but must be honest. If even one program file differs from a
  sealed release, the app says "This isn't the original AI Suite", points to the original, and
  won't continue until you click "I understand this isn't the original". The license requires
  modified versions to keep doing this.

## Updates

- The hub asks GitHub for the newest official release, at most once a day. If there is one, the
  footer says "Update available".
- **Update** downloads it and checks the wax seal: a tampered download is refused before a single
  file changes. It replaces only the files that changed, keeps a backup of each so it can undo a
  failed update, and reinstalls Python packages if they changed. Then it asks you to restart.
- The host-only edition updates from a console: `python updater.py`.
- While the repo is private, only computers signed in to GitHub (with the GitHub CLI) can download
  updates.

## Giving it to someone

In the hub, choose **Give AI Suite to someone…**. It saves one install file of the version you're
running, with nothing private in it, and shows the steps to send along. "Ready to run" builds
include their own Python, so the other person doesn't install anything.

## Cheat sheet

| Thing | Where or what |
|---|---|
| Host server | TCP **47800** (encrypted from other computers) |
| Finding hosts | UDP **47801** (just "who's out there?") |
| A card's door for guests | TCP **9188** and up (the ComfyUI port + 1000) |
| ComfyUI engines | 8188 and up, on 127.0.0.1 only (reached through the doors) |
| Ollama | 11434 (the Ollama app), or 11500 and up (the host's own engine for each card); 127.0.0.1 only |
| Host data (keys, line, logs) | `~/ai-host/` on the host |
| Your chats | the app folder's `conversations/` |
| Your host list and pairing keys | the app folder's `nodes.json` |
| Official-release seal | `OFFICIAL.json` inside release zips |

## When something's off

| You see | Usually means | Try |
|---|---|---|
| "Can't reach the AI models" | The host is asleep or off, or the SSH tunnel dropped | Click the status dot to run the troubleshooter |
| A firewall prompt the first time you share | Windows or macOS asking if Python may use the network | Allow it, on private networks |
| A browser certificate warning | The host's self-made certificate | Compare the fingerprint in Host settings, then continue |
| "Security key changed" | The host was reinstalled, or something is in the middle | If you didn't reinstall it, don't re-pair. Find out why first |
| "This isn't the original AI Suite" | This copy's files differ from an official release | Get the official zip from the GitHub link, or agree if you trust it |
