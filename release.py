#!/usr/bin/env python3
"""Publish a new version of the AI Suite to its GitHub repo, as a GitHub Release with both zips.

  python release.py                  check, build, tag, push and release
  python release.py --dry-run        say what it would do; change nothing
  python release.py --notes "..."    the release's words (default: the commits since the last release)

What it does, in order (it stops at the first problem, before anything leaves this computer):
  1. Everything must be committed (git status clean), on the branch "main".
  2. Every file git tracks is scanned for this computer's private details: the values in .env, the
     keys in nodes.json, the host's owner key, the user and computer names (make_package's list),
     common token formats, and any words in private_words.txt (one per line; that file is ignored by
     git, so the words themselves never get published).
  3. Both zips are built (make_package: the app, and the host-only one).
  4. The version is the date of the newest file (the same date as the zip names): tag v2026.11.23,
     or v2026.11.23.2 and up for a second release that day.
  5. The tag is pushed with main, and a GitHub Release is made with both zips attached (needs the
     GitHub CLI, signed in: gh auth login).

Developer tool: not part of the app, not in the zips.
"""
from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys

APP = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, APP)
import make_package  # noqa: E402

PRIVATE_WORDS = os.path.join(APP, "private_words.txt")
TOKEN_PATTERNS = [
    ("a GitHub token", r"\bgh[pousr]_[A-Za-z0-9]{20,}"),
    ("a Hugging Face token", r"\bhf_[A-Za-z0-9]{20,}"),
    ("a Google API key", r"\bAIza[0-9A-Za-z_-]{30,}"),
    ("an OpenAI-style key", r"\bsk-[A-Za-z0-9]{20,}"),
    ("a private key", r"-----BEGIN (?:RSA |EC |OPENSSH |)PRIVATE KEY-----"),
    ("a graphics card's hardware ID", r"\b(?:GPU|MIG)-[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b"),
]


class Stop(Exception):
    pass


def run(*cmd, check=True) -> str:
    r = subprocess.run(list(cmd), cwd=APP, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if check and r.returncode != 0:
        raise Stop(f"{' '.join(cmd[:3])} failed: {(r.stderr or r.stdout).strip()[-400:]}")
    return r.stdout.strip()


def gh() -> str:
    for p in ("gh", r"C:\Program Files\GitHub CLI\gh.exe"):
        try:
            subprocess.run([p, "--version"], capture_output=True, check=True)
            return p
        except (OSError, subprocess.CalledProcessError):
            continue
    raise Stop("The GitHub CLI isn't installed (winget install GitHub.cli), so no release can be made.")


def private_words() -> list:
    try:
        with open(PRIVATE_WORDS, encoding="utf-8") as f:
            return [w.strip() for w in f if w.strip() and not w.startswith("#")]
    except OSError:
        return []


def scan() -> list:
    """[(file, what kind of detail)] for every tracked file holding one (the detail itself never shown)."""
    values = make_package.private_strings() + [(f"private_words.txt line {i + 1}", w)
                                                for i, w in enumerate(private_words())]
    hits = []
    for rel in run("git", "ls-files").splitlines():
        path = os.path.join(APP, rel)
        try:
            raw = open(path, "rb").read()
        except OSError:
            continue
        if b"\0" in raw[:4096]:
            continue                                   # (a picture, a PDF: no text to leak)
        text = raw.decode("utf-8", "replace")
        low = text.lower()
        for label, value in values:
            if len(value) >= 4 and make_package._hit(low, value.lower()):
                hits.append((rel, label))
        for label, rx in TOKEN_PATTERNS:
            if re.search(rx, text):
                hits.append((rel, label))
    return hits


def next_tag(date: str) -> str:
    base = "v" + date.replace("-", ".")
    tags = set(run("git", "tag", "--list", base + "*").split())
    if base not in tags:
        return base
    n = 2
    while f"{base}.{n}" in tags:
        n += 1
    return f"{base}.{n}"


def notes_since_last() -> str:
    last = run("git", "describe", "--tags", "--abbrev=0", check=False)
    rng = f"{last}..HEAD" if last else "HEAD"
    lines = run("git", "log", "--no-merges", "--format=- %s", rng).splitlines()
    return "\n".join(lines) or "- Maintenance."


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Publish a new AI Suite version to GitHub.")
    ap.add_argument("--dry-run", action="store_true", help="say what would happen; change nothing")
    ap.add_argument("--notes", help="the release's words (default: commits since the last release)")
    a = ap.parse_args(argv)
    try:
        if run("git", "rev-parse", "--abbrev-ref", "HEAD") != "main":
            raise Stop("Releases are made from the main branch.")
        dirty = run("git", "status", "--porcelain")
        if dirty:
            raise Stop("Commit (or drop) these changes first:\n" + dirty)
        print("Scanning every tracked file for private details…")
        hits = scan()
        if hits:
            raise Stop("Stopped: these files hold a private detail (nothing was published):\n"
                       + "\n".join(f"  {f}: {what}" for f, what in hits))
        ver = make_package.version()
        tag = next_tag(ver["date"])
        notes = a.notes or notes_since_last()
        print(f"Version {tag} (code {ver['code']})")
        if a.dry_run:
            print("Dry run: would build both zips, tag, push and make the GitHub Release with these notes:\n"
                  + notes)
            return 0
        tool = gh()
        print("Building the zips…")
        if make_package.official.signing_key() is None:
            raise Stop("This computer doesn't hold the release signing key (~/.ai-suite-release/), so the zips "
                       "wouldn't be signed and every copy would show as modified.")
        built, codes = [], {}
        for host_only in (False, True):
            r = make_package.build(host_only=host_only, release=tag)
            if not r.get("ok"):
                raise Stop(r.get("error") or "The zip couldn't be made.")
            built.append(r["path"])
            codes["host" if host_only else "full"] = re.search(r"\(([0-9a-f]+)\)", r["version"]).group(1)
            print("  " + os.path.basename(r["path"]))
        # (the updater compares a copy's version code with these; hidden in the rendered notes)
        notes += f"\n\n<!-- ai-suite-codes: full={codes['full']} host={codes['host']} -->"
        run("git", "tag", "-a", tag, "-m", f"AI Suite {tag} ({ver['code']})")
        run("git", "push", "origin", "main", "--follow-tags")
        run(tool, "release", "create", tag, *built, "--title", f"AI Suite {tag}", "--notes", notes)
        url = run(tool, "release", "view", tag, "--json", "url", "--jq", ".url", check=False)
        print(f"Released {tag}: {url}")
        return 0
    except Stop as e:
        print(str(e))
        return 1


if __name__ == "__main__":
    sys.exit(main())
