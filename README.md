# AI Suite: local AI use in your LAN

Make pictures and chat with AI on your own graphics cards, or on another computer's on your home
or office network. Nothing goes to the cloud. Windows, macOS and Linux.

**Free for anyone, for anything, including making money:** sell what you make, sell services built
on it, or rent out your graphics cards through it. See [LICENSE](LICENSE).

**The original, trusted AI Suite is published only here:** https://github.com/Yeldor/ai-suite.
Official releases are signed. A copy whose files differ from a signed release says so when it
starts, and asks its user to agree that they know it isn't the original before it can be used.

## Manuals

- [The bird's-eye manual](docs/manual-eli5.md): how it all fits together, in plain words.
- [The in-depth manual](docs/manual-in-depth.md): every part, file, port and flow, explained step
  by step.

## What's in it

- **Bootleg Claude**: a chat agent on your own models (Ollama). It reads files and pictures you
  drop in, looks things up on the web before answering, and works with your files and projects.
  (A homage to Anthropic's Claude on open models. It isn't Claude, and Anthropic has nothing to do
  with it.)
- **ComfyUI and Visual Builder**: make pictures, video and sound with ComfyUI, or with simple
  one-screen apps made from ComfyUI's templates.
- **In your browser**: a side panel for Edge, Chrome, Brave and Vivaldi. Point at something on a page
  or say what you want, and the model you have loaded does it: clicking, typing, choosing, reading.
  It asks before it sends, buys or deletes anything.
  You add it by hand, in three steps the app shows you
  ([how](docs/manual-in-depth.md#414-in-your-browser)).
- **Sharing cards across your network**: one computer hosts its graphics cards and models. The
  others use them, taking turns, with VIPs and owner controls. Browsers can join too, with nothing
  installed.
- **Private by design**: everything between computers is encrypted (TLS, with each host's key
  pinned when you pair), and nothing leaves your network. See
  [docs/security-audit.md](docs/security-audit.md).

## Install

1. Download `AI-Suite-<date>.zip` from
   [Releases](https://github.com/Yeldor/ai-suite/releases) (or `AI-Suite-host-<date>.zip` to only
   share a computer's cards), and unzip it.
2. You need Python 3.9 or newer (https://www.python.org/downloads/; on Windows tick
   "Add python.exe to PATH").
3. Start it:
   - Windows: double-click `AI Suite.bat`
   - macOS: double-click `AI Suite.command` (the first time: right-click › Open)
   - Linux: `./ai-suite.sh`

The first start sets everything up (a few minutes, needs internet). After that, a welcome panel
asks how this computer will be used. `START HERE.txt` in the zip has the details, including
ComfyUI and Ollama.

## Updates

The hub checks this repo's newest release at most once a day. When there's a newer one, its footer
says "Update available". Updating downloads the release, checks it was signed by the original
author, replaces only the files that changed (keeping a backup), and asks you to restart. The
host-only edition updates from a console with `python updater.py`.

## Modified versions

You may change it and share your version (LICENSE section 2). Your version must not pretend to be
the original. When it starts, it must tell its user that it isn't the original and where the
original is, and it must not be usable until they agree. The code already does this by itself (see
`official.py`): keep that working.

## For the maintainer

- Code, docs and tests are in git. Personal settings, keys, chats and builds are not (see
  `.gitignore`).
- To publish a version, commit your changes and run `python release.py`. It checks that
  everything is committed, scans every tracked file for private details, builds both zips, signs
  them, tags the version by date, pushes, and makes the GitHub Release.
- The release signing key is kept outside the repo, in `~/.ai-suite-release/`. Back it up: zips
  signed with any other key are reported as modified.
