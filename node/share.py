"""Sharing this host's cards with other computers: the line, turns, VIPs and the owner's override
(docs/gpu-sharing.md, phase 2). Standard library only, Python 3.9+, used by host.py.

  SCHEMA / Settings  every option of docs/gpu-sharing.md 3, each flagged "active" (built) or not
                     yet (shown as "coming soon"; a change to one is refused, never pretended)
  People             per paired computer: nickname, VIP, counts as me, can use, block
  Board              the cards, tickets (the line), turns, pick_next (2.5), the turn clock (2.6),
                     wait estimates (2.7), admission (4.3), drains + saved pictures (4.6), the
                     owner's holds (Use it now, Gaming) and pauses (4.8), notices and state views
  Clock              the one timer thread: sleeps on a condition until the next deadline (with
                     nothing scheduled it waits with no time-out - no polling)
  EngineWatch        one loopback WebSocket per image engine in use, so a queue change is seen
                     when ComfyUI broadcasts it (4.5)
  persistence        <home>/share.json (owner changes), share_line.json (debounced 2 s, restored
                     only when under 10 minutes old), share_held/<person>.<card8>.json (saved pictures)

Every outside effect (an HTTP call to an engine, cutting connections, giving an engine back) goes
through the Effects object host.py passes in; tests pass a fake. The board's lock is never held
while an effect runs: work that needs one is queued under the lock and run after it is released,
on a short-lived thread (tests run it at once). Every drain step carries its turn's id and applies
its result only while the card still has that turn (compare-and-set), so a late answer can never
change a newer turn. Settings in minutes are counted in MINUTE seconds (60; tests shrink it)."""
from __future__ import annotations

import base64
import functools
import hashlib
import json
import math
import os
import re
import secrets
import socket
import threading
import time
import uuid

# ---------------------------------------------------------------------------- tunables
MINUTE = 60.0                     # seconds per "minute" of a setting or an owner action (tests shrink it)
PRESENCE_S = 60                   # a long-poll or a connection this recent counts as "online"
AWAY_S = 180                      # a waiting person with no contact this long is "away" (keeps the place)
DROP_AWAY_S = 600                 # ... and leaves the line after this long away
RESTORE_CHECKIN_S = 300           # after a restart, restored places wait this long for their person
HOLDER_ABSENT_S = 60              # a turn whose person has no connection and no long-poll this long, with
#                                   nothing queued or saved, ends (8.1)
INFLIGHT_WAIT_S = 10              # a drain waits at most this long for submits admitted just before it
DRAIN_RECHECK_S = 5               # without a watcher, a graceful drain looks at the queue this often
SAVED_WS_WAIT_S = 30              # saved pictures wait this long for the person's first window (8.15)
USE_NOW_IDLE_S = 3600             # a "Use it now" hold where the owner never shows up ends after this
HOLD_NOTICE_S = 600               # "Sam has waited 10 min for the card you're holding" (once per hold)
LINE_MAX_AGE_S = 600              # share_line.json is restored only when younger than this
LINE_CLOCK_SLACK_S = 5            # ... or when it seems at most this much from the future (a clock step)
OWNER_KEPT_KEEP_S = 86400         # ... but the broken ComfyUI the owner's window held is read back up to this old (the
#                                   host's look as it starts clears it once that process has gone)
PERSIST_DEBOUNCE_S = 2            # share_line.json is written at most this often
LINE_REFRESH_S = 240              # ... and again this long after its last write while anyone has a place or a turn
#                                   (a quiet line - a long Gaming - is still restored after a crash: LINE_MAX_AGE_S;
#                                   nothing is written while nobody is in a line)
HELD_KEEP_S = 86400              # saved pictures are kept this long
SAVED_PER_CARD = 20               # saved pictures per person per card
SAVED_MAX_BYTES = 64 * 1024 * 1024    # all saved pictures together
JOINS_PER_MIN = 6
LETGO_PER_HOUR = 3
CHECK_AGAIN_S = 60
LONGPOLL_MAX = 30
NOTICES_KEEP = 30
NOTICE_AGE_S = 3600
SAVED_TRIES = 3
CARDS_TTL = 60                    # the list of cards is re-read at most this often (at decision points)
JOB_TIMES_KEEP = 20
OWNER_ID = "host"                 # the host's own key (clients.json) = the owner
LEFT_KEEP_S = 86400               # "left the line" (Leave / the owner's Remove) is remembered this long
START_FAILS_MAX = 2               # the holder's engine-start failing this often in a row: the card is "error"
CLOCK_MIN_GAP_S = 0.02            # the clock never ticks more often than this (a guard against spinning)
CLOCK_OVERDUE_S = 1.0             # ... and an event that stays due after a few looks: once a second at most
ENGINE_START_S = 300              # an engine-start for someone's turn may take this long: their show-up time
#                                   doesn't run meanwhile (a cold ComfyUI start isn't "not showing up")
STOP_POKE_LATE_S = 10             # the AI Suite's Stop poke coming this long after the start it stopped
#                                   answered a failure is still taken for that start (the device alone)
GAME_EXTEND_MINUTES = 30          # a timed Gaming that runs out while a game is still up full screen goes on
#                                   this much longer (one look at that moment, never a periodic one)
USE_NOW_RESTORE_MAX_S = 6 * 3600  # the hold the owner's own Stop took ("stopped") older than this isn't
#                                   brought back by a restart - the next day the card is shared again
DEVICE_LOOK_S = 60                # a picture failing on a card's engine with a CUDA / device error reads the
#                                   cards again (a USB4 eGPU that dropped, ComfyUI still up) - once per card
#                                   in this long at most
DEVICE_BLIP_S = 300               # ... and when that read finds the card there (an eGPU blip that was back by
#                                   then, its ComfyUI still broken), a second such failure on the same engine
#                                   within this long, during a guest's turn, gives the engine back: a fresh
#                                   one starts for the same turn (its clock paused meanwhile, 8.13)
# The words of a failed picture (ComfyUI's execution_error: exception type and message) that may mean the
# card itself has gone, not the workflow: CUDA / cuDNN / cuBLAS, the device, the GPU's own driver, and the
# other back ends' names (ROCm/HIP, Intel XPU, Apple MPS).
DEVICE_ERROR = re.compile(r"\bcuda|cudnn|cublas|\bdevice\b|\bnvidia|\bnvml|\bhip\b|\bxpu\b|\bmps\b|\bgpu\b", re.I)
# ... but a picture that ran out of the card's memory ("CUDA out of memory", torch.OutOfMemoryError) is the
# workflow being too big for the card, not the card going: never a card read.
OUT_OF_MEMORY = re.compile(r"out\s*of\s*memory|outofmemory", re.I)
# ... nor a workflow's own mismatch that names the device - tensors on two devices, a generator made for another
# one, an input and its weights of different types: the workflow is wrong, the card is fine (no read, never counted).
WORKFLOW_DEVICE = re.compile(r"same device|device type for generator|Input type \(.*\) and weight type|"
                             r"should be the same", re.I)
# The failures that mean the engine itself is broken - a CUDA context an eGPU blip took with it, a cuDNN / cuBLAS
# internal or execution failure, the driver's NVML, a device lost: only these count toward giving a guest's engine
# back for a fresh one (DEVICE_BLIP_S). Other device words only read the cards.
ENGINE_BROKEN = re.compile(r"CUDA error|CUDA driver error|cudaError|AcceleratorError|illegal memory access|"
                           r"CUDNN_STATUS_(?:INTERNAL_ERROR|EXECUTION_FAILED|MAPPING_ERROR|NOT_INITIALIZED)|"
                           r"CUBLAS_STATUS_(?:EXECUTION_FAILED|INTERNAL_ERROR|NOT_INITIALIZED)|\bnvml|"
                           r"device (?:is )?lost|hipError", re.I)
# ... but not the CUDA errors that leave the CUDA context - and so the engine - working (not sticky): a kernel this card
# has none of (a custom node's wheel built without the RTX 50's sm_120: "no kernel image is available"), another
# device's number, a launch or an argument the call doesn't take, a PTX the driver can't build, a symbol a node's
# library lacks, a cuBLAS call the card doesn't support or can't get memory for. The workflow, a node or the install is
# at fault: a fresh ComfyUI fails the same way. They still read the cards once (a drop may say anything) but never count
# toward giving the engine back. (A device-side assert, an illegal address, a launch failure... are sticky: still
# ENGINE_BROKEN.)
CUDA_NOT_STICKY = re.compile(r"no kernel image|invalid device function|invalid device ordinal|"
                             r"invalid configuration argument|CUDA error: invalid argument|operation not supported|"
                             r"too many resources requested|unsupported toolchain|PTX JIT compil|named symbol not found|"
                             r"CUBLAS_STATUS_(?:NOT_SUPPORTED|INVALID_VALUE|ALLOC_FAILED|ARCH_MISMATCH)|"
                             r"cudaError(?:NoKernelImageForDevice|InvalidDeviceFunction|InvalidDevice|"
                             r"InvalidConfiguration|InvalidValue|NotSupported|LaunchOutOfResources|"
                             r"UnsupportedPtxVersion|InvalidPtx|JitCompilerNotFound|JitCompilationDisabled|"
                             r"SymbolNotFound)\b", re.I)
WORKFLOW_CUDA = CUDA_NOT_STICKY                  # (the critic's name for the same list)
BLOCK_MAX =4102444800            # a block time past this (year 2100), or not a finite number: "manual"
BLOCK_PUT_MAX_S = 366 * 86400     # the owner may block a computer until a time at most this far ahead
# Ends of a turn that keep the person first in line with their minutes (hand-back), and that an owner
# action may switch to one another while the turn drains. (A block isn't one: a blocked person keeps
# their place but no minutes, and a later owner action doesn't turn that into a hand-back.)
BUMP_KINDS = ("bumped", "gaming", "given", "error")
OWNER_BUMPS = ("bumped", "gaming", "given")     # ... the ones that are an owner action (a view's "bumping")
# Request classes that put a computer with no place in line into the line by themselves (a walk-in:
# ComfyUI's page, its socket, a picture). Reads never do (docs/gpu-sharing.md 4.3).
JOIN_CLASSES = ("html", "ws", "submit")
# Why someone is out of a card's line by their own doing or the owner's (Board.left; a view's you_left): they
# left, the owner took them out, they were done, or the owner ended their turn.
LEFT_WHYS = ("leave", "removed", "done", "ended")

LINE_FILE = "share_line.json"
SETTINGS_FILE = "share.json"
HELD_DIR = "share_held"


# ============================================================================ schema
def _ch(value, label, active=True) -> dict:
    return {"value": value, "label": label, "active": active}


def _it(key, label, help_, type_, default, choices=None, lo=None, hi=None, step=None, active=True,
        public=False, zero=None, max_length=None, unit=None) -> dict:
    d = {"key": key, "label": label, "help": help_, "type": type_, "choices": choices or [], "min": lo,
         "max": hi, "default": default, "active": active, "public": public}
    if step is not None:
        d["step"] = step
    if zero is not None:
        d["zero_label"] = zero            # 0 is allowed below "min" and means this ("Off")
    if max_length is not None:
        d["max_length"] = max_length
    if unit is not None:
        d["unit"] = unit
    return d


SCHEMA = [
    {"group": "basics", "title": "Basics", "folded": False, "items": [
        _it("access", "Who can use my cards", "Who may get in line for your cards.", "choice", "everyone", [
            _ch("everyone", "Everyone"), _ch("ask", "Everyone, but ask me first", active=False),
            _ch("vip_only", "Only my VIPs"), _ch("nobody", "Nobody right now")], public=True),
        _it("mode", "How people share a picture card", "Take turns: one person at a time, others wait in line.",
            "choice", "turns", [_ch("turns", "Take turns (one person at a time, others wait in line)"),
                                _ch("all", "All at once (everyone's pictures take turns)", active=False)], public=True),
        _it("turn_minutes", "Each turn lasts", "Only counts while someone is waiting. On a quiet evening nobody "
            "is ever cut off.", "minutes", 15, lo=5, hi=120, step=5, public=True, unit="min"),
        _it("owner_take", "When I use a card someone else is on", "What happens when you start using a card "
            "while someone else has their turn on it.", "choice", "first", [
                _ch("first", "My pictures go first (they keep the card between mine)"),
                _ch("after_job", "After their current picture, the card is mine"),
                _ch("now", "Right away — stop their picture (it runs again on their turn)")]),
        _it("game_guard", "Wait while a game is using a card", "Pauses sharing on a card while a game uses it.",
            "bool", True, active=False),
        _it("bookings", "Let people book a time", "People can reserve a card for a time of day.", "bool", True,
            active=False, public=True),
        _it("message", "Message for people using my cards", "Shown in every waiting room, for example "
            "\"Gaming after 9 pm — use the 4050\".", "text", "", max_length=200, public=True),
    ]},
    {"group": "people", "title": "People and VIPs", "folded": False, "per_person": True, "items": [
        _it("nick", "Name", "Shown in the line and in messages (empty: the computer's own name).", "text", None,
            max_length=40),
        _it("vip", "VIP", "VIPs go ahead in the line (see More options › VIPs).", "bool", False),
        _it("counts_as_me", "Counts as me", "For your other computers: they go first and never wait, like you. "
            "Gives no admin rights.", "bool", False),
        _it("can_use", "Can use", "What this computer may use on this host.", "choice", "both", [
            _ch("both", "Pictures & chat"), _ch("pictures", "Pictures only"), _ch("chat", "Chat only"),
            _ch("nothing", "Nothing")]),
        _it("blocked_until", "Block", "A blocked computer keeps its place in line, but nothing of its runs.",
            "choice", None, [_ch(None, "Off"), _ch("hour", "1 hour"), _ch("tomorrow", "Until tomorrow"),
                             _ch("manual", "Until I unblock")]),
        _it("pass", "Guest pass", "A pairing that ends by itself.", "text", None, active=False),
    ]},
    {"group": "turns", "title": "Turns", "folded": True, "items": [
        _it("warn_minutes", "Warn before a turn ends", "", "minutes", 2, lo=1, hi=10, zero="Don't warn",
            public=True, unit="min"),
        _it("finish", "When a turn ends in the middle of a picture", "", "choice", "let_finish", [
            _ch("let_finish", "Let it finish"), _ch("stop_now", "Stop it right away (saved for their next turn)")],
            public=True),
        _it("finish_max_minutes", "…but stop it after", "The longest a last picture may keep running.", "minutes",
            3, lo=1, hi=30, public=True, unit="min"),
        _it("leftovers", "Pictures still waiting when a turn ends", "", "choice", "save", [
            _ch("save", "Save them for their next turn"), _ch("cancel", "Cancel them")], public=True),
        _it("idle_minutes", "Pass the card on if its user hasn't run anything for",
            "Only while someone is waiting.", "minutes", 3, lo=1, hi=30, zero="Off", public=True, unit="min"),
        _it("showup_minutes", "When it's someone's turn, time they have to start", "", "minutes", 2, lo=1, hi=10,
            public=True, unit="min"),
        _it("missed", "If someone misses their turn", "", "choice", "back_one", [
            _ch("back_one", "Move them back one place (once)"), _ch("remove", "Take them out of the line")],
            public=True),
        _it("line_order", "Who goes next", "", "choice", "first", [
            _ch("first", "First come, first served"), _ch("least_used", "Least used today first")], public=True),
        _it("get_ready", "Let people set up a picture while they wait",
            "It starts by itself on their turn.", "bool", True, public=True),
        _it("any_card", "Let people wait for whichever card frees first", "", "bool", True, active=False,
            public=True),
        _it("one_card_each", "One card per person while others are waiting", "", "bool", True, public=True),
        _it("max_line", "Most people waiting per card", "", "int", 10, lo=1, hi=30, public=True),
    ]},
    {"group": "pictures", "title": "Pictures", "folded": True, "items": [
        _it("jobs_per_person", "Pictures each person can have waiting", "In ComfyUI or saved.", "int", 5, lo=1,
            hi=20, public=True),
        _it("fair_batch", "All at once: pictures per person before the next person's", "", "int", 2, lo=1, hi=10,
            active=False),
        _it("long_jobs", "Videos and other long jobs", "", "choice", "allowed", [
            _ch("allowed", "Allowed"), _ch("quick_first", "Let quick pictures go first (All at once)"),
            _ch("no", "Not allowed")], active=False),
        _it("max_job_minutes", "Stop any one guest job that runs longer than", "", "minutes", 0, lo=5, hi=240,
            zero="Off", active=False, unit="min"),
    ]},
    {"group": "vips", "title": "VIPs", "folded": True, "items": [
        _it("vip_ahead", "VIPs go ahead in the line", "", "bool", True, public=True),
        _it("vip_max_pass", "Nobody can be passed by VIPs more than",
            "Times (0 = VIPs only win ties).", "int", 2, lo=0, hi=10, public=True, unit="times"),
        _it("vip_turn_x", "VIP turns are", "", "choice", 2, [
            _ch(1, "Same length"), _ch(1.5, "1.5× as long"), _ch(2, "Twice as long"), _ch(3, "3× as long")],
            public=True),
        _it("vip_skip_ask", "VIPs don't need my OK (\"Ask me first\")", "", "bool", True, active=False),
        _it("vip_no_limits", "Daily limits don't apply to VIPs", "", "bool", True, active=False),
        _it("vip_any_model", "VIPs may use any chat model (when only the house model is allowed)", "", "bool", True,
            active=False),
    ]},
    {"group": "owner", "title": "When I use a card myself", "folded": True, "items": [
        _it("owner_hold_minutes", "Keep the card for me after I close my last window", "", "minutes", 2, lo=0,
            hi=30, unit="min"),
        _it("owner_chat_first", "My chat messages go first", "", "bool", True, active=False),
        _it("game_action", "When I press Gaming on a card someone is using", "", "choice", "stop_now", [
            _ch("stop_now", "Stop their picture right away (saved for later)"),
            _ch("let_finish", "Let their current picture finish")]),
        _it("game_guard_gb", "A game means another program using more than this much extra memory on the card",
            "", "int", 3, lo=1, hi=16, active=False, unit="GB"),
        _it("away_only", "Only share while I'm away from this computer for at least", "", "minutes", 0, lo=5,
            hi=60, zero="Off", active=False, unit="min"),
        _it("tell_gaming", "Tell people when I'm gaming", "Instead of \"The owner is using it\".", "bool", False),
    ]},
    {"group": "schedule", "title": "Schedule", "folded": True, "items": [
        _it("hours", "Others can use the cards", "Any time, or only between two times (15-minute steps).",
            "list", [], active=False),
    ]},
    {"group": "bookings", "title": "Bookings", "folded": True, "items": [
        _it("book_who", "Who can book", "", "choice", "everyone", [_ch("everyone", "Everyone"),
                                                                  _ch("vips", "Only VIPs")], active=False),
        _it("book_approval", "Bookings need my OK", "", "bool", False, active=False),
        _it("book_max_minutes", "Longest booking", "", "minutes", 60, lo=15, hi=240, step=15, active=False,
            unit="min"),
        _it("book_days_ahead", "How far ahead people can book", "", "int", 7, lo=1, hi=30, active=False,
            unit="days"),
        _it("book_per_day", "Bookings per person per day", "", "int", 1, lo=1, hi=5, active=False),
        _it("noshow_minutes", "Free a booking nobody showed up for after", "", "minutes", 10, lo=5, hi=30,
            active=False, unit="min"),
    ]},
    {"group": "fair_use", "title": "Fair use", "folded": True, "items": [
        _it("daily_minutes", "Daily card time per person", "Only time while others were waiting counts.",
            "minutes", 0, lo=15, hi=480, step=15, zero="Off", active=False, unit="min"),
        _it("over_limit", "When someone uses up their daily time", "", "choice", "back", [
            _ch("back", "They go to the back of the line"), _ch("no_join", "They can't join until tomorrow")],
            active=False),
        _it("chat_per_hour", "Chat answers per person per hour", "", "int", 0, lo=10, hi=500, zero="Off",
            active=False),
        _it("chat_max_answer_minutes", "Longest chat answer while others are waiting", "", "minutes", 5, lo=1,
            hi=30, zero="Off", active=False, unit="min"),
    ]},
    {"group": "chat", "title": "Chat", "folded": True, "items": [
        _it("chat_parallel", "Chat answers at the same time (same model)", "", "int", 1, lo=1, hi=4,
            active=False),
        _it("swap_wait_seconds", "Before switching to someone else's chat model, let the loaded model keep "
            "answering for up to", "", "int", 45, lo=0, hi=300, active=False, unit="s"),
        _it("chat_hold_seconds", "Don't switch models in the middle of someone's task for", "", "int", 30, lo=0,
            hi=120, active=False, unit="s"),
        _it("chat_keep_minutes", "Keep guests' chat models loaded after use for at most", "", "minutes", 10,
            lo=0, hi=120, active=False, unit="min"),
        _it("same_ctx", "Same memory size for everyone on a model (avoids reloading)", "", "bool", True,
            active=False),
        _it("chat_models", "Chat models others may use", "", "choice", "any", [
            _ch("any", "Any model"), _ch("house", "Only the house model")], active=False),
        _it("house_model", "House chat model", "", "text", "", max_length=200, active=False),
        _it("multi_chat_cards", "Use every chat card (different models on different cards)", "", "bool", False,
            active=False),
    ]},
    {"group": "memory", "title": "Memory and engines", "folded": True, "items": [
        _it("keep_warm_minutes", "Keep a picture engine ready after the last person leaves",
            "Skipped while a full-screen program is up.", "minutes", 3, lo=0, hi=30, unit="min"),
        _it("prewarm", "Get the card ready for the next person", "", "bool", True, active=False),
        _it("one_card_both", "When one card does both pictures and chat", "", "choice", "turns", [
            _ch("turns", "Take turns — free its memory between them"), _ch("both", "Both at once (big cards)")],
            active=False),
    ]},
    {"group": "privacy", "title": "Privacy and safety", "folded": True, "items": [
        _it("show_names", "People waiting can see", "", "choice", "names", [
            _ch("names", "Names"), _ch("positions", "Just positions")], public=True),
        _it("private_pictures", "Keep each person's pictures private", "", "bool", True, active=False),
        _it("guest_comfy_settings", "Let others change ComfyUI's settings and saved workflows on this host",
            "", "bool", False),
    ]},
]

ITEMS = {i["key"]: i for g in SCHEMA if not g.get("per_person") for i in g["items"]}
PERSON_ITEMS = {i["key"]: i for g in SCHEMA if g.get("per_person") for i in g["items"]}
DEFAULTS = {k: i["default"] for k, i in ITEMS.items()}
# An unreadable value that would open the host up more falls back to the safe choice (as
# host.py's BAD_SETTING_FALLBACK): access "ask" isn't built yet, so the safe reading is "nobody".
FALLBACK = {"access": "nobody", "guest_comfy_settings": False}
PERSON_DEFAULT = {"nick": None, "vip": False, "counts_as_me": False, "can_use": "both", "blocked_until": None}


def schema(public: bool = False) -> list:
    """The schema as served: every group (guests: only the public items, no per-person group)."""
    out = []
    for g in SCHEMA:
        if public and g.get("per_person"):
            continue
        items = [dict(i, choices=[dict(c) for c in i["choices"]]) for i in g["items"] if not public or i["public"]]
        if items:
            out.append(dict(g, items=items))
    return out


def _bad(item, why: str) -> tuple:
    return False, f"{item['label']}: {why}"


def check_value(item: dict, v, lenient: bool = False) -> tuple:
    """(True, clean value) or (False, plain-English problem). `lenient` (a file read from disk) also
    takes "true"/"1" for switches, digit strings for numbers and inactive choices."""
    t = item["type"]
    if t == "bool":
        if isinstance(v, bool):
            return True, v
        if lenient and isinstance(v, (str, int)):
            s = str(v).strip().lower()
            if s in ("true", "on", "yes", "1"):
                return True, True
            if s in ("false", "off", "no", "0"):
                return True, False
        return _bad(item, "must be on or off.")
    if t == "choice":
        for c in item["choices"]:
            same = v == c["value"] and type(v) is not bool and type(c["value"]) is not bool
            same = same or (v is None and c["value"] is None)
            if not same and lenient and v is not None and c["value"] is not None:
                same = str(v).strip().lower() == str(c["value"]).lower()
            if same:
                if not c.get("active", True) and not lenient:
                    return _bad(item, f"\"{c['label']}\" isn't available on this host yet.")
                return True, c["value"]
        return _bad(item, "that isn't one of the choices.")
    if t in ("int", "minutes"):
        if lenient and isinstance(v, str) and re.fullmatch(r"\s*-?[0-9]{1,6}\s*", v):
            v = int(v)
        if isinstance(v, float) and v.is_integer():
            v = int(v)
        if not isinstance(v, int) or isinstance(v, bool):
            return _bad(item, "must be a whole number.")
        if v == 0 and item.get("zero_label"):
            return True, 0
        lo, hi = item["min"], item["max"]
        if (lo is not None and v < lo) or (hi is not None and v > hi):
            return _bad(item, f"must be from {lo} to {hi}" + (" (or 0 for off)." if item.get("zero_label") else "."))
        if item.get("step") and lo is not None and (v - lo) % item["step"]:
            return _bad(item, f"must be in steps of {item['step']}.")
        return True, v
    if t == "text":
        if v is None and item["default"] is None:
            return True, None
        if not isinstance(v, str):
            return _bad(item, "must be text.")
        s = re.sub(r"[\x00-\x08\x0b-\x1f\x7f]", "", v).strip()
        if item.get("max_length") and len(s) > item["max_length"]:
            if lenient:
                s = s[:item["max_length"]]
            else:
                return _bad(item, f"must be at most {item['max_length']} characters.")
        if not s and item["default"] is None:
            return True, None
        return True, s
    if t == "list":
        if isinstance(v, list) and all(isinstance(x, str) and len(x) < 40 for x in v) and len(v) <= 8:
            return True, list(v)
        return _bad(item, "must be a list.")
    return _bad(item, "isn't a setting this host knows.")


def load_settings(raw) -> tuple:
    """(settings, notes) from share.json's "settings" (hand-edited files too): anything that doesn't
    pass falls back to its default (or FALLBACK)."""
    out, notes = dict(DEFAULTS), []
    if raw is not None and not isinstance(raw, dict):
        notes.append("share.json: settings isn't a set of settings; using the defaults")
        out.update(FALLBACK)
        return out, notes
    for k, v in (raw or {}).items():
        item = ITEMS.get(k)
        if item is None:
            continue
        ok, val = check_value(item, v, lenient=True)
        if ok:
            out[k] = val
        else:
            out[k] = FALLBACK.get(k, item["default"])
            notes.append(f"share.json: {k}={json.dumps(v)[:60]} isn't valid ({val}); using {json.dumps(out[k])}")
    return out, notes


def effective(settings: dict, key: str):
    """The value the board acts on: an inactive item is its default; an inactive choice of an
    active item is the safe reading (access "ask" -> "nobody", mode "all" -> "turns")."""
    item = ITEMS[key]
    if not item["active"]:
        return item["default"]
    v = settings.get(key, item["default"])
    for c in item["choices"]:
        if c["value"] == v and not c.get("active", True):
            return FALLBACK.get(key, item["default"])
    return v


def load_person(raw) -> dict:
    p = dict(PERSON_DEFAULT)
    if not isinstance(raw, dict):
        return p
    nick = raw.get("nick")
    if isinstance(nick, str):
        ok, val = check_value(PERSON_ITEMS["nick"], nick, lenient=True)
        p["nick"] = val if ok else None
    p["vip"] = raw.get("vip") is True                      # (an unreadable VIP mark: not a VIP)
    p["counts_as_me"] = raw.get("counts_as_me") is True
    p["can_use"] = raw.get("can_use") if raw.get("can_use") in ("both", "pictures", "chat", "nothing") else "both"
    b = raw.get("blocked_until")
    if b is None or b is False:
        p["blocked_until"] = None
    elif (isinstance(b, (int, float)) and not isinstance(b, bool) and math.isfinite(b)
          and 0 < b < BLOCK_MAX):
        p["blocked_until"] = float(b)
    else:
        # ("manual", and a time that can't be one - NaN, infinite, past the year 2100: an unreadable
        # block stays a block, until the owner lifts it)
        p["blocked_until"] = "manual"
    return p


# ============================================================================ wording
def ordinal(n: int) -> str:
    n = int(n)
    suf = "th" if 10 <= n % 100 <= 20 else {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    return f"{n}{suf}"


def eta_text(eta, unit: str = "min") -> str:
    """"about 10–20 min" (unit "minutes": "about 10–20 minutes"); "no estimate" for None."""
    if not eta:
        return "no estimate"
    lo, hi = eta
    if lo == hi:
        return f"about {lo} {unit}"
    return f"about {lo}–{hi} {unit}"


def clock_text(t: float) -> str:
    """'9:05 pm' in this computer's local time ("later" for a time the clock can't show)."""
    try:
        s = time.strftime("%I:%M %p", time.localtime(t)).lower()
    except (OverflowError, OSError, ValueError, TypeError):
        return "later"
    return s[1:] if s.startswith("0") else s


def _mins(seconds: float) -> int:
    return max(1, int(math.ceil(max(0.0, seconds) / MINUTE - 1e-9)))


def _plural(n: int, one: str, many: str | None = None) -> str:
    return f"{n} {one if n == 1 else (many or one + 's')}"


# ============================================================================ records
class Ticket:
    __slots__ = ("id", "person", "card", "app", "joined", "order", "state", "passes", "bumped_at", "saved_minutes",
                 "missed", "skipped", "last_seen", "away_since", "drop_at", "yields", "parked")

    def __init__(self, tid, person, card, app, joined, order):
        self.id, self.person, self.card, self.app = tid, person, card, app
        self.joined, self.order = joined, order
        self.state = "waiting"            # waiting | away | ready | active
        self.passes = 0                   # times a VIP who came later went first
        self.bumped_at = None             # bumped by the owner: comes back first (hand-back)
        self.saved_minutes = None         # ... with these minutes
        self.missed = 0
        self.skipped = False              # away when it was their turn (skipped once, then removed)
        self.last_seen = joined
        self.away_since = None
        self.drop_at = None               # (restored after a restart: must check in by then)
        self.yields = set()               # tickets this person let go first ("let the next person go first")
        self.parked = False               # missed their turn with nobody else waiting: kept (minutes owed too),
        #                                   but not offered the card again until that computer comes back
        #                                   (its door, a join or a start) or someone else joins


class Turn:
    __slots__ = ("id", "card", "person", "ticket", "kind", "picked", "ready_by", "started", "length", "deadline",
                 "warned", "pause_since", "paused_s", "bonus", "drain", "inflight", "last_submit", "idle_next",
                 "contended_since", "contended_s", "saved_wait_until", "submitting", "absent_next",
                 "starting_until", "starts", "restarting", "last_done", "end_unseen")

    def __init__(self, tid, card, person, ticket, kind, picked, ready_by, length):
        self.id, self.card, self.person, self.ticket, self.kind = tid, card, person, ticket, kind
        self.picked, self.ready_by, self.length = picked, ready_by, length
        self.started = None               # the clock starts with the first admitted request
        self.deadline = None              # only while someone waits
        self.warned = False
        self.pause_since = None           # an owner picture is running on the card: the clock is paused
        self.paused_s = 0.0
        self.bonus = 0.0                  # the owner's "+10 min" before any deadline existed
        self.drain = None                 # {started, how, reason, step, run, ...} once the turn is ending
        self.inflight = 0                 # submits admitted and not answered yet
        self.last_submit = None
        self.idle_next = None             # when to look whether the holder has gone idle
        self.contended_since = None
        self.contended_s = 0.0
        self.saved_wait_until = None      # saved pictures go at the latest then (no window yet)
        self.submitting = False
        self.absent_next = None
        self.starting_until = None        # an engine-start for this turn is under way (until then at most):
        #                                   the show-up time waits for it (docs 8.12 / 8.13)
        self.starts = set()               # the engine-starts the board asked for this turn ("turn", "request",
        #                                   "restart"): each at most once
        self.last_done = None             # when the holder's last picture left the queue (idle counts from it)
        self.end_unseen = False           # (no watcher) a look found theirs still queued: when it left is unknown -
        #                                   the next look that finds it gone counts idle from then, not from the first
        self.restarting = False          # the engine went away mid-turn and is being started again: the
        #                                   turn's clock is paused meanwhile (8.13)


class Card:
    def __init__(self, cid, name=None, services=None):
        self.id, self.name = cid, name or cid
        self.services = list(services or ["image"])
        self.listed = True
        self.port = None                  # the engine this host serves for the card (its door is up)
        self.last_port = None             # ... and the one it served before that went away (a late "stopped")
        self.proxy_port = None
        self.turn = None
        self.hold = None                  # {"kind": use_now | gaming | presence, "since", "until", "how", ...}
        self.paused = None                # {"since", "until"} (this card only; see Board.paused_all)
        self.give_to = None
        self.give_wait = False            # give_to was read back after a restart: the card waits for that person to
        #                                   check in (_pick), as for a restored holder
        self.error = None                # why the card can't be used now (the owner's words), 2.2 "error"
        self.error_kind = None            # offline | engine
        self.start_fails = 0              # the holder's engine-starts that failed in a row
        self.auto_fails = 0               # the line's own starts for a turn (8.13) that failed in a row, over
        #                                   every turn: only the engine coming up clears it (an eGPU that keeps
        #                                   dropping goes to "error" instead of a new start each turn)
        self.no_restart = False           # the owner stopped its engine himself: the line doesn't start it
        #                                   again by itself (until it is running again)
        self.no_restart_at = None         # ... since then (a start that began before it was his Stop's)
        self.start_end = None             # (turn id, when) a turn's own engine-start that hadn't started it
        #                                   failed last: a Stop poke a moment later is still about that start
        self.owner_up = False             # its engine is the owner's own (started or adopted by his key or a
        #                                   "counts as me" computer while the card is his - a Use it now /
        #                                   Gaming hold, a drain toward one): Gaming never gives it back under
        #                                   him; cleared as the engine goes or the hold ends
        self.released_port = None         # the engine the board asked to be given back (Gaming at a turn's
        #                                   end, the card gone offline): asked once per engine
        self.lost_port = None             # the engine that was up when the card went offline: that process
        #                                   lost its card - given back once no turn is on it (also after an
        #                                   early Check again), never offered to the next turn; cleared as its
        #                                   door closes (engine_down) or another engine comes up
        self.dev_errors = []              # [(when, prompt id)]: pictures on its engine that failed with a CUDA /
        #                                   device error after a card read found the card there (a blip the
        #                                   read missed) - a second within DEVICE_BLIP_S during a guest's turn
        #                                   gives the engine back
        self.blip_port = None             # the engine given back for that (so a fresh one starts for the turn)
        self.owner_kept = None            # (engine port) the process that lost its card (an eGPU drop) or kept failing
        #                                   with a card error (a blip), given back by the line, that the owner's own
        #                                   ComfyUI window still holds - the agent kept it: the card reads "error",
        #                                   no turn is offered on it and nothing adopts it, until it has gone
        #                                   (owner_kept_gone - host.py's look after his window lets go)
        self.owner_kept_why = None        # ... "offline" | "blip"
        self.owner_kept_pid = None        # ... its process id when host.py's look gave it
        self.door = None                  # (engine port, door port) of its door, while up or kept for its line (written
        #                                   down: a restart opens it again for a restored line - restored_doors)
        self.jobs ={"running": [], "pending": []}    # [(prompt id, tag)] as the watcher saw them last
        self.started_at = {}              # prompt id -> when the watcher saw it start (job times)
        self.owner_running = False        # an owner picture runs (untagged, or "counts as me")
        self.lease_presence = False       # an owner lease (a Suite window) holds the card's engine
        self.presence_gone = None         # when the owner's last presence ended (presence holds)
        self.watch = False                # a watcher socket is open on its engine
        self.typical_turn = []            # contended turn lengths (s)
        self.job_times = []               # job lengths (s)


class Decision:
    __slots__ = ("kind", "status", "title", "text", "kept")

    def __init__(self, kind, status=200, title="", text="", kept=False):
        self.kind, self.status, self.title, self.text = kind, status, title, text
        # ("wait" for someone "Who can use my cards" keeps out - Nobody right now, Only my VIPs: nothing of
        # theirs reaches the engine, whatever the request, and their hold on it isn't renewed by it)
        self.kept = kept

    def __repr__(self):
        return f"Decision({self.kind}, {self.status}, {self.text!r}" + (", kept)" if self.kept else ")")


ALLOW = Decision("allow")


class Effects:
    """What the board asks of the host server (host.py's ShareEffects; tests use a fake). Every
    method is called without the board's lock held."""

    def cards(self):                      # [{"id", "name", "services"}] of this host, or None
        return None

    def names(self) -> dict:              # {client id: {"name", "role", "last_seen"}}
        return {}

    def host_name(self) -> str:
        return "this host"

    def queue(self, port):                # (running items, pending items) or None
        return None

    def delete(self, port, ids) -> bool:
        return False

    def interrupt(self, port, prompt_id) -> bool:
        return False

    def submit(self, port, body) -> tuple:     # (status or None, parsed answer)
        return None, None

    def ws_ids(self, port, person) -> list:    # that computer's open /ws clientIds there, newest first
        return []

    def next_number(self, port) -> int:
        return 10 ** 9

    def cut(self, person, port=None) -> None:  # close that computer's engine connections
        pass

    def release_engine(self, port) -> None:   # Gaming: guests off, the host's lease back (no keep-warm)
        pass

    def engine_changed(self, port) -> None:   # the board's need of that engine may have changed
        pass

    def line_empty(self, card_id) -> None:    # nobody is in that card's line any more (a door kept open
        pass                                  # for them while its engine was down may close)

    def start_for_turn(self, card_id, person, turn_id) -> None:
        """That person's turn needs the card's engine, which isn't running (docs 8.13: Done gaming, a
        crash): start it for them (as their own engine-start would; called on a short-lived thread),
        then Board.engine_up - or Board.engine_failed(person, card_id, why, auto=True) when it can't."""
        pass

    def game_up(self):
        """Is a full-screen program (a game) up on this computer? One read-only look, asked once when a
        timed Gaming runs out: True / False, or None when it can't be told (taken as a game)."""
        return False

    def engines_look(self) -> None:
        """One look at the agent's engines (a decision point - Check again on a card whose broken engine the owner's
        window held): whether that process has gone, so the card can be used again (Board.owner_kept_gone)."""
        pass

    def log(self, text: str) -> None:
        pass


def _flushing(fn):
    """A guest action of the board's: whatever way it returns - an error answer too -, the work it posted runs after
    it (_flush): a restored place checking in through it (_seen) has its card offered then, not at some later
    request."""
    @functools.wraps(fn)
    def run(self, *args, **kw):
        try:
            return fn(self, *args, **kw)
        finally:
            self._flush()
    return run


def _tag(item):
    if isinstance(item, (list, tuple)) and len(item) > 3 and isinstance(item[3], dict):
        t = item[3].get("aihost_person")
        return t if isinstance(t, str) else None
    return None


def _atomic_write(path: str, obj) -> None:
    tmp = f"{path}.{os.getpid()}-{threading.get_ident()}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f)
    for attempt in range(5):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:           # Windows: a reader has it open this moment
            if attempt == 4:
                try:
                    os.remove(tmp)
                except OSError:
                    pass
                raise
            time.sleep(0.05)


def _read_json(path: str, default=None):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def _num(v):
    """A finite number read back from a file (as float), or None."""
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    v = float(v)
    return v if math.isfinite(v) else None


def _whole(v, lo, hi):
    """A whole number from lo to hi read back from a file, or None."""
    n = _num(v)
    if n is None or not n.is_integer() or not lo <= n <= hi:
        return None
    return int(n)


# ============================================================================ the board
class Board:
    def __init__(self, eff: Effects | None = None, home: str | None = None, now=None, spawn=None,
                 turns: bool = True):
        self.eff = eff or Effects()
        self.home = home
        self.now = now or time.time
        self.spawn = spawn or (lambda fn: threading.Thread(target=fn, daemon=True, name="share-work").start())
        self.turns = turns                # False: every computer is let in at once (phase-1 rules; tests)
        self.lock = threading.RLock()
        self.changed = threading.Condition(self.lock)
        self.wake = lambda: None          # set by Clock
        self._pending: list = []
        self.settings = dict(DEFAULTS)
        self.people: dict = {}
        self.cards: dict = {}
        self.cards_at = None
        self.tickets: dict = {}
        self.saved: dict = {}             # (person, card) -> [saved picture]
        self.notices: dict = {}           # person -> [notice]
        self.rev = 1
        self.seq = 0                      # line order
        self.turn_seq = 0
        # Notice ids go on from the clock (milliseconds), so they keep growing across host restarts: an open
        # window that saw "n_7" before a restart never takes a new notice for one it has already seen.
        self.nseq = int(self.now() * 1000)
        self.paused_all = None            # {"since", "until"}
        self.usage = {"day": time.strftime("%Y-%m-%d", time.localtime(self.now())), "seconds": {}}
        self.contact: dict = {}           # person -> last contact
        self.conns: dict = {}             # (person, card) -> open engine connections
        self.ws: dict = {}                # (person, card) -> open /ws sockets
        self.rates: dict = {}             # (person, what) -> [times]
        self.line_dirty = None            # when share_line.json became stale
        self.held_dirty: set = set()
        self.left: dict = {}              # (person, card) -> (when, why: LEFT_WHYS): they left, were taken
        #                                   out by the owner, were done, or the owner ended their turn - no
        #                                   walk-in join
        self.door_watch: set = set()      # cards whose door is kept open for their line (engine down)
        self.quiet_problem: dict = {}     # card -> its offline reason, while Check again re-reads the cards
        self.closed = False
        self._json_holds: dict = {}       # (loading) the holds share.json had
        self._json_holds_known = False    # (loading) share.json has its holds (a copy from this round on): the
        #                                   line file's - up to PERSIST_DEBOUNCE_S older - aren't read back
        self.device_looks: dict = {}      # card -> when a failed picture's CUDA / device error read the cards
        self._load()
        self.line_saved = self.now()      # share_line.json's last write - or this load (LINE_REFRESH_S)

    # ------------------------------------------------------------------ plumbing
    def _post(self, fn) -> None:
        """(Under the lock) run fn after the lock is released (on a short-lived thread)."""
        self._pending.append(fn)

    def _flush(self) -> None:
        while True:
            with self.lock:
                if not self._pending:
                    return
                fns, self._pending = self._pending, []
            for fn in fns:
                try:
                    self.spawn(fn)
                except Exception as e:  # noqa: BLE001
                    self.eff.log(f"share: work failed to start: {e}")

    def _bump(self) -> None:
        self.rev += 1
        if self.line_dirty is None:
            self.line_dirty = self.now()
        if self.door_watch:
            for cid in [c for c in self.door_watch if not self._has_line(c)]:
                self.door_watch.discard(cid)
                self._post(lambda cid=cid: self.eff.line_empty(cid))
        self.changed.notify_all()
        self._wake()

    def _wake(self) -> None:
        try:
            self.wake()
        except Exception:  # noqa: BLE001
            pass

    def _has_line(self, card_id) -> bool:
        """(Under the lock) does anyone have a place in that card's line, or its turn?"""
        c = self.cards.get(card_id)
        return (c is not None and c.turn is not None) or any(t.card == card_id for t in self.tickets.values())

    def keep_door(self, card_id) -> bool:
        """The host is about to close that card's door (its engine went away): True - keep it open, people
        are in its line (docs/gpu-sharing.md 4.2); Effects.line_empty(card) says when that ends."""
        with self.lock:
            if not self.turns or card_id is None or not self._has_line(card_id):
                return False
            self.door_watch.add(card_id)
            return True

    def restored_doors(self) -> list:
        """(host.py, as it starts) [(card id, engine port, door port)] of the cards whose line came back after a restart
        and whose door was up (or kept) before it, with no engine here yet: the host opens each door again at once,
        kept for the line (keep_door) - the pages still open on it reach /__aihost/state and read "held for" while the
        card waits for its restored holder, instead of waiting for an engine to start."""
        with self.lock:
            if not self.turns:
                return []
            return [(c.id, c.door[0], c.door[1]) for c in self.cards.values()
                    if c.door is not None and c.port is None and c.listed and self._has_line(c.id)]

    def _s(self, key):
        return effective(self.settings, key)

    def _p(self, cid) -> dict:
        return self.people.get(cid) or PERSON_DEFAULT

    def _vip(self, cid) -> bool:
        return bool(self._p(cid).get("vip"))

    def _like_owner(self, cid) -> bool:
        return cid == OWNER_ID or bool(self._p(cid).get("counts_as_me"))

    def _blocked(self, cid, now) -> bool:
        b = self._p(cid).get("blocked_until")
        return b == "manual" or (isinstance(b, (int, float)) and b > now)

    def _names(self) -> dict:
        try:
            return self.eff.names() or {}
        except Exception:  # noqa: BLE001
            return {}

    def _name(self, cid, names=None) -> str:
        if cid == OWNER_ID:
            return "The owner"
        nick = self._p(cid).get("nick")
        if nick:
            return nick
        names = names if names is not None else self._names()
        return (names.get(cid) or {}).get("name") or "A computer"

    def _card_name(self, card_id) -> str:
        c = self.cards.get(card_id)
        return c.name if c else str(card_id)

    def _rate(self, person, what, limit, window, now) -> bool:
        """True when allowed (and counted)."""
        key = (person, what)
        ts = [t for t in self.rates.get(key, []) if 0 <= now - t < window]   # (a clock stepped back: not counted)
        if len(ts) >= limit:
            self.rates[key] = ts
            return False
        ts.append(now)
        self.rates[key] = ts
        return True

    def _seen(self, person, now) -> None:
        self.contact[person] = now
        back = returned = False
        for t in self.tickets.values():
            if t.person == person:
                t.last_seen = now
                if t.drop_at is not None:
                    # (A place restored after a restart checks in - a long-poll counts: a card that waited for
                    # it - its restored turn, _pick - is offered now, not at someone's next request.)
                    c = self.cards.get(t.card)
                    back = back or (c is not None and c.turn is None)
                t.drop_at = None
                if t.state == "away":
                    t.state, t.away_since, t.skipped = "waiting", None, False
                    # (Back from away - a long-poll counts: a free card is offered to whoever is first now; a turn
                    # running on it has someone waiting again - its clock, _arm.)
                    c = self.cards.get(t.card)
                    if c is not None:
                        back = back or c.turn is None
                        self._arm(c, now)
                    returned = True
        if returned:
            self._bump()
        if back:
            self._post(self._pick_later)           # (after the caller's own step: a Leave isn't offered a turn)

    def _today(self, now) -> dict:
        day = time.strftime("%Y-%m-%d", time.localtime(now))
        if self.usage.get("day") != day:
            self.usage = {"day": day, "seconds": {}}
        return self.usage["seconds"]

    def _used_s(self, person, now) -> float:
        used = self._today(now).get(person, 0.0)
        for c in self.cards.values():
            t = c.turn
            if t and t.person == person and t.contended_since is not None:
                used += max(0.0, now - t.contended_since)
        return used

    def _paused(self, card) -> bool:
        """Nobody new starts on the card: the owner paused it (or everything), or "Who can use my cards" is
        "Nobody right now" - the same for the pick, the estimates, the views and adopting its engine."""
        return self.paused_all is not None or card.paused is not None or self._s("access") == "nobody"

    def _paused_text(self, card) -> str:
        """(Under the lock) why nobody new starts on a paused card, in a waiting person's words."""
        if self.paused_all is None and card.paused is None and self._s("access") == "nobody":
            return f"{self.eff.host_name()} isn't sharing its cards right now."
        return f"Sharing on the {card.name} is paused by the owner."

    def _owner_pause_text(self, card) -> str:
        """(Under the lock) the card_paused notice of the owner's own pause (with his message, if any)."""
        msg = self._s("message")
        return f"Sharing on the {card.name} is paused by the owner." + (f" “{msg}”" if msg else "")

    def _access_kept(self, person):
        """(Under the lock) why someone with a place in line can't be offered any card now because of "Who can
        use my cards" - "Nobody right now", or "Only my VIPs" for someone who isn't one: the words they get,
        their place kept -, or None (the owner and "counts as me" computers never are)."""
        access = self._s("access")
        if (access not in ("nobody", "vip_only") or (access == "vip_only" and self._vip(person))
                or self._like_owner(person)):
            return None                            # (the usual case, without asking the host its name)
        bad = self._access_refusal(person)
        return (bad[1].rstrip(".") + " — your place in line is kept.") if bad else None

    def _access_out(self, person) -> bool:
        """(Under the lock) does "Who can use my cards" keep that computer out now (as _access_kept, without the
        words - no call to the host for its name: needs_engine runs under the host's engine holds)?"""
        access = self._s("access")
        return (access == "nobody" or (access == "vip_only" and not self._vip(person))) and not self._like_owner(person)

    def _kept_now(self) -> dict:
        """(Under the lock) {ticket id: _access_kept of its person} - before a change of access or VIPs."""
        return {tk.id: self._access_kept(tk.person) for tk in self.tickets.values()}

    # ------------------------------------------------------------------ cards
    def ensure_cards(self, force: bool = False) -> None:
        """Re-read the host's cards (at most every CARDS_TTL seconds; a decision point)."""
        with self.lock:
            if not force and self.cards_at is not None and self.now() - self.cards_at < CARDS_TTL:
                return
            self.cards_at = self.now()
        try:
            rows = self.eff.cards()
        except Exception as e:  # noqa: BLE001
            self.eff.log(f"share: couldn't read the cards: {e}")
            rows = None
        if rows is not None:
            self.set_cards(rows)

    def set_cards(self, rows: list) -> None:
        """The host's picture cards as the agent lists them now. Only a real change (a card added,
        renamed, listed again, taken off, or gone offline) moves rev - a re-read that finds the same
        cards wakes no long-poll."""
        with self.lock:
            now = self.now()
            seen, changed = [], False
            for r in rows:
                if not isinstance(r, dict) or not r.get("id") or "image" not in (r.get("services") or []):
                    continue
                c = self.cards.get(r["id"])
                if c is None:
                    c = self.cards[r["id"]] = Card(r["id"])
                    changed = True
                name = r.get("name") or c.name
                services = list(r.get("services") or ["image"])
                if (name, services, True) != (c.name, c.services, c.listed):
                    changed = True
                c.name, c.services, c.listed = name, services, True
                seen.append(c.id)
                # (2.2 "error": a card the agent finds missing, turned off or failing went offline)
                st = r.get("state")
                if st in ("missing", "disabled", "error") and c.error is None:
                    why = {"missing": f"{c.name} disconnected",
                           "disabled": f"{c.name} is turned off in Device Manager"}.get(st, f"{c.name} has a problem")
                    # (Check again on a card that is still offline for the same reason: it is back in
                    # "error" without telling everyone again - they were told when it went.)
                    self._card_problem(c, why, "offline", f"The {c.name} went offline.", now,
                                       tell=self.quiet_problem.get(c.id) != why)
                    changed = True
            for c in self.cards.values():
                if c.id not in seen and c.port is None and c.listed:
                    self._card_off(c)
                    changed = True
            self.cards_at = now
            if changed:
                self._bump()
        self._flush()

    def _card_problem(self, card, why: str, kind: str, text: str, now, tell: bool = True) -> None:
        """(Under the lock) the card can't be used now (2.2 "error", 8.12): nobody new starts on it, a turn
        on it ends with its time owed (its person comes back first), and the owner and everyone in its
        line are told (7.7 card_problem; `tell` False: they were already). Check again clears it. A card that
        went offline (a USB4 eGPU that dropped while ComfyUI stayed up) has its engine given back too - once
        the turn on it has ended, its pictures saved (_finish), or now when there's none -: that process can't
        use the card any more, so after Check again the next turn gets a fresh one (_want_engine). `text`: what
        happened ("The RTX 5070 Ti went offline."); each person hears what it means for them - time owed (the turn it
        ended, a hand-back's minutes) or their place kept."""
        card.error, card.error_kind = why, kind
        if kind == "offline" and card.port is not None:
            # (That process lost its card: given back once no turn is on it - also when Check again comes
            # before the turn's drain has ended -, never the next turn's; _finish, check_again, _pick.)
            card.lost_port = card.port
        people = {tk.person for tk in self.tickets.values() if tk.card == card.id}
        # (Owed time: minutes a hand-back already has, and the turn this ends - unless it was ending for its person's
        # own reason anyway: Done, Leave, time up... aren't brought back first.)
        owed = {tk.person for tk in self.tickets.values() if tk.card == card.id and tk.saved_minutes is not None}
        ending = set()                     # (their turn was already ending for their own reason: no place to promise)
        t = card.turn
        if t is not None and not self._like_owner(t.person):
            people.add(t.person)
            if not t.drain or t.drain["reason"] in BUMP_KINDS:
                owed.add(t.person)
            elif t.drain["reason"] != "blocked" and t.person not in owed:
                # (Done, Leave, time up, idle, the owner's End turn: no time owed, and no place - unless saved pictures
                # put them back in line at the back, _finish -: just that turns are paused.)
                ending.add(t.person)
            if not t.drain:
                self._end(card, t, "error", "now")
        if kind == "offline" and card.turn is None:
            self._release_offline(card)
        if tell:
            for p in sorted(people):
                self._notice(p, "card_problem", card.id, text + (" Turns on it are paused; time is owed." if p in owed
                                                                 else " Turns on it are paused." if p in ending
                                                                 else " Turns on it are paused; your place in line is "
                                                                      "kept."))
            # (The owner hears "time is owed" only when someone is.)
            self._notice(OWNER_ID, "card_problem", card.id, text + (" Turns on it are paused; time is owed." if owed
                                                                    else " Turns on it are paused."), reason=why)
        self._bump()

    def _release_offline(self, card) -> None:
        """(Under the lock) the card went offline and no turn is on it (any more): its engine is given back now
        (Effects.release_engine - guests off, the host's lease back with no keep-warm; the agent stops it unless
        the owner's own program holds it too), once per engine. Its door stays kept for the line, so the next
        turn after Check again starts a fresh ComfyUI (_want_engine) instead of the process that lost its card."""
        port = card.port
        if port is None or card.released_port == port or not self.turns:
            return
        card.released_port = port
        msg = f"share: the {card.name} went offline; giving its picture engine (port {port}) back"

        def release():
            self.eff.log(msg)
            self.eff.release_engine(port)
        self._post(release)

    def engine_failed(self, person, card_id, why, count: bool = True, auto: bool = False) -> None:
        """That computer's engine-start for the card failed (docs 8.12): counted only for the person
        whose turn it is (the clock hasn't started); the first failure is retried once (the line starts
        it again when the card's door is kept for its line; the show-up time starts over), and
        START_FAILS_MAX in a row puts the card in "error". `count` False: a failure of the computer's own
        making (a --port of its choosing) - nothing is counted, only the wait for that start ends. A start
        that should have brought the engine back in the middle of the turn (8.13) failing ends the turn,
        with its time owed. `auto`: the line's own start for a turn (Effects.start_for_turn) - those are
        also counted per card over every turn (only the engine coming up clears it), so an engine that
        can't start goes to "error" instead of being started again for each person in turn. A start the
        owner stopped himself while it was under way (his Stop - the admin page's, the AI Suite's - set
        no_restart after it began) isn't the card failing: never retried nor counted; the turn it was for
        ends with its time owed and the card is his until Give it back (owner_stopped has done that
        already, as a rule)."""
        with self.lock:
            card = self.cards.get(card_id)
            if card is None or not self.turns or card.error is not None:
                return
            now = self.now()
            t = card.turn
            mine = t is not None and t.person == person and not t.drain
            began = None
            if mine:
                if t.starting_until is not None:
                    began = t.starting_until - ENGINE_START_S
                    if t.started is None:
                        # (A Stop poke from the AI Suite that comes a moment after this answer - its engine
                        # had no port here yet - is still about this start: poke.)
                        card.start_end = (t.id, now)
                t.starting_until = None           # (that start is over: the show-up time runs again)
            # (The line never starts an engine the owner stopped himself - _want_engine -, so its own start
            # failing with no_restart set was stopped by him while it ran; a holder's own start too, when his
            # Stop came after that start began. A Stop from before it - TEST core 4 - doesn't make the
            # holder's own failure his.)
            stopped = card.no_restart and (auto or (began is not None and card.no_restart_at is not None
                                                    and card.no_restart_at >= began - 1e-6))
            if auto and count and not stopped:
                card.auto_fails += 1
                if card.auto_fails >= START_FAILS_MAX:
                    # (also when the turn it was for has gone meanwhile: the card is what fails)
                    self._engine_problem(card, why, now)
                    mine = False
            if not mine:
                pass                                # (someone else's start, or a turn that has gone)
            elif stopped and card.port is None:
                self._engine_gone(card, t, "owner")
            elif t.started is not None:
                if card.port is None:
                    # (its one restart didn't bring the engine back - or can't happen any more: the turn
                    # ends with its time owed rather than stay paused with no engine)
                    if count:
                        card.start_fails += 1
                    self._engine_gone(card, t, "owner" if card.no_restart else "crash")
                else:
                    self._bump()
            elif not count:
                self._bump()
            else:
                card.start_fails += 1
                if card.start_fails >= START_FAILS_MAX:
                    self._engine_problem(card, why, now)
                else:
                    # 8.12 "retried once": the show-up time starts over, and the line starts the engine again
                    # for this turn (on a door kept for its line; otherwise the person's own start does).
                    self._showup_from(card, t, now)
                    if not self._want_engine(card, t, "retry", now):
                        self._bump()
        self._flush()

    def _engine_problem(self, card, why, now) -> None:
        """(Under the lock) the card's picture engine couldn't start: the card is "error" (8.12)."""
        self._card_problem(card, f"Its picture engine couldn't start: {_clean(why, 200) or 'no reason given'}",
                           "engine", f"The {card.name}'s picture engine couldn't start.", now)

    def _engine_gone(self, card, t, how: str) -> None:
        """(Under the lock) a turn lost its card's engine for good (the owner stopped it, or it couldn't
        come back - docs 8.13): it ends now with its time owed; its person is first when the card's back,
        and is told (`how`: owner | crash). The owner's own Stop is his use of the card: it is held for
        him ("Use it now") until Give it back, so nothing - the line, the guest's own app - starts that
        engine again under him. (His Stop isn't the card failing: a failure of the line's own start that
        was counted before his Stop's poke came doesn't count toward "error" either.)"""
        t.restarting = False
        if how == "owner":
            card.auto_fails = 0
            self._owner_stop_hold(card, self.now(), t.person)
        self._end(card, t, "error", "now", engine_gone=how)

    def _owner_stop_hold(self, card, now, person=None) -> None:
        """(Under the lock) the owner stopped the card's engine while someone had a turn on it: the card
        is his (Use it now, until Give it back - the 10-minute "has waited" reminder included). The hold
        is marked "stopped": an engine that still comes up under it - a start that was under way when he
        pressed Stop, a late "stopped" poke - is given back at once (engine_up), unless he started it.
        He is told (`person`: whose turn his Stop ended - owner notice "stop_hold"), since nothing else
        says the card stays his."""
        if card.hold is None or card.hold["kind"] == "presence":
            if card.hold is not None:
                self._drop_hold_notices(card)      # (the presence hold's "has waited" reminder was about that one)
            card.hold = {"kind": "use_now", "since": round(now, 1), "until": None, "how": "now", "seen": True,
                         "noticed": False, "stopped": True}
            card.presence_gone = None
            card.give_to = None
            self._save_settings()
            if person is not None and not self._like_owner(person):
                self._notice(OWNER_ID, "stop_hold", card.id, f"Stopping the {card.name}'s picture engine ended "
                             f"{self._name(person)}'s turn, so the card is yours until you press Give it back.",
                             who=person)

    def _starting(self, t, now) -> bool:
        """Is an engine-start for this turn under way (its show-up time waits)?"""
        return t.starting_until is not None and now < t.starting_until

    def _ready_limit(self, t):
        """(Under the lock) when a ready turn that hasn't started is missed: its show-up time - or, while it
        has none yet (it waits for the person's own engine-start, the owner having stopped the engine),
        ENGINE_START_S and a show-up time after it was offered."""
        if t.ready_by is not None:
            return t.ready_by
        return t.picked + ENGINE_START_S + self._s("showup_minutes") * MINUTE

    def _want_engine(self, card, t, key: str, now) -> bool:
        """(Under the lock) this turn needs its card's engine and it isn't running (docs 8.13: after Done
        gaming, a crash): ask the host to start it for that person - at most once per turn for each
        `key` ("turn": the turn came up on a card whose door is kept; "request": the holder's first
        request to that door; "restart": the engine went away mid-turn), and never while a start is
        under way, while the owner is gaming on the card or stopped its engine himself, or while the
        card isn't working. True when asked."""
        if (not self.turns or self.closed or card.port is not None or card.turn is not t or t.drain
                or self._like_owner(t.person) or card.error is not None or card.no_restart or not card.listed
                or (card.hold is not None and card.hold["kind"] == "gaming") or card.id not in self.door_watch
                or card.owner_kept is not None):
            # (owner_kept: a start would only adopt the broken process his window still holds)
            return False
        if key in t.starts or self._starting(t, now):
            return False
        t.starts.add(key)
        t.starting_until = now + ENGINE_START_S
        cid, person, tid = card.id, t.person, t.id
        self._post(lambda: self.eff.start_for_turn(cid, person, tid))
        self._bump()
        return True

    def turn_wants_engine(self, card_id, person, turn_id) -> bool:
        """(Effects.start_for_turn, just before it starts the engine) is that turn still the card's, and
        does it still need the engine? (A turn that ended, Gaming, a card in error: nothing starts.)"""
        with self.lock:
            card = self.cards.get(card_id)
            t = card.turn if card else None
            return bool(t is not None and t.id == turn_id and t.person == person and not t.drain and not self.closed
                        and card.port is None and card.error is None and not card.no_restart
                        and card.owner_kept is None
                        and not (card.hold is not None and card.hold["kind"] == "gaming"))

    def owner_stopped(self, port=None, card_id=None) -> None:
        """The owner stopped that engine himself (a forced stop from this computer, the owner's key - by
        its port, or a card's engines by --device: `card_id`): the line doesn't start it again by itself
        until it is running again. A turn on it ends with its time owed and the card is his until Give it
        back - now, when its engine is down (one still starting: Done gaming, a crash's restart, the
        holder's own cold start), else as its door closes (engine_down). An engine still starting has no
        port on the card yet: the card's previous one (the agent gives a card's engine the same port
        again) or the card's id finds it - with a port too (host.py's look at the agent's port map for a
        port no card has: the card's first engine this session), only while that card's engine isn't
        another one that runs."""
        with self.lock:
            now = self.now()
            for c in list(self.cards.values()):
                hit = ((port is not None and (c.port == port or (c.port is None and c.last_port == port)))
                       or (card_id is not None and c.id == card_id
                           and (port is None or c.port is None or c.port == port)))
                if not hit:
                    continue
                c.no_restart, c.no_restart_at = True, now
                t = c.turn
                if (c.port is None and t is not None and not t.drain and not self._like_owner(t.person)
                        and self.turns and not self.closed and (t.restarting or t.started is None)):
                    self._engine_gone(c, t, "owner")
        self._flush()

    def _card_off(self, card) -> None:
        """(Under the lock) the card isn't shared any more (8.11)."""
        card.listed = False
        if card.turn and not card.turn.drain:
            self._end(card, card.turn, "off", "now")
        for t in [t for t in self.tickets.values() if t.card == card.id and t.state in ("waiting", "away")]:
            self._remove(t, f"The {card.name} isn't shared any more, so you've left its line.")

    def _card(self, card_id, create: bool = False):
        c = self.cards.get(card_id)
        if c is None and create and card_id:
            c = self.cards[card_id] = Card(card_id)
        return c

    def engine_up(self, card_id, port, proxy_port=None, by=None) -> None:
        """This host serves an engine for the card now (its door is up). `by`: the computer whose
        engine-start brought it (OWNER_ID for the owner's key; None: not known)."""
        with self.lock:
            for c in self.cards.values():
                if c.port == port and c.id != card_id:
                    c.port = c.proxy_port = None
            c = self._card(card_id, create=True)
            came_up = c.port != int(port)
            if by is not None and self._like_owner(by):
                # (His own start, or his adopting the engine that is up, while the card is his - Gaming, Use it
                # now, his Stop's hold, a drain toward one. One he adopted before he took the card isn't kept
                # through a later Gaming: its end gives the engine back as ever, _finish.)
                if c.hold is not None and c.hold["kind"] in ("use_now", "gaming"):
                    c.owner_up = True
            elif came_up:
                c.owner_up = False
            if came_up:
                c.released_port = None
                c.lost_port = None                 # (another engine: not the process that lost its card)
                c.dev_errors, c.blip_port = [], None
            cleared = c.owner_kept is not None and c.owner_kept != int(port)
            if cleared:
                # (Another engine on the card: the broken one his window held has gone - one engine per card.)
                self._owner_kept_clear(c)
            c.port, c.proxy_port = int(port), proxy_port
            if isinstance(proxy_port, int) and not isinstance(proxy_port, bool):
                c.door = (int(port), proxy_port)
            c.start_fails = 0
            c.auto_fails = 0
            t = c.turn
            h = c.hold
            # (A start that was under way when the owner pressed Gaming - or Stop, which holds the card for
            # him - has just finished: a guest's, the holder's own, the line's. It goes back at once. A drain
            # still letting a picture finish on the engine that was already up gives it back when it ends,
            # _finish. The owner's own start - his key, a "counts as me" computer - stays: it's his card;
            # also when a guest's start that brought that same engine answers only after his did, owner_up.)
            back = (h is not None and not (by is not None and self._like_owner(by)) and not c.owner_up
                    and (t is None or (t.drain and came_up))
                    and (h["kind"] == "gaming" or (h.get("stopped") and came_up)))
            if not (back and h.get("stopped")):
                c.no_restart, c.no_restart_at = False, None     # (running again: crashes are restarted again)
            if back:
                p = int(port)
                self._post(lambda: self.eff.release_engine(p))
            if t and not t.drain:
                now = self.now()
                starting, t.starting_until = t.starting_until is not None, None
                if t.started is None and (came_up or starting):
                    # (The show-up time counts from the moment the engine is there: a cold start - the
                    # holder's own, or one for their turn - isn't "not showing up", docs 8.12.)
                    self._showup_from(c, t, now)
                elif t.started is not None and t.restarting:
                    # (Back after it went away mid-turn: the clock runs again - the deadline moved
                    # later by the restart time, 8.13.)
                    t.restarting = False
                    self._unnotice(t.person, ("engine_restarting",), c.id)    # ("... starting fresh": over)
                    if t.pause_since is not None and not c.owner_running:
                        self._unpause_clock(t, now)
                    self._idle_from(t, now)
                if self.saved.get((t.person, c.id)):
                    self._post(lambda: self._submit_saved(c.id, t.id))
            if cleared and c.turn is None:
                self._pick(c)                      # (the line waited for that broken process to go)
            self._bump()
        self._flush()

    def _showup_from(self, card, t, now) -> None:
        """(Under the lock) a ready turn's show-up time starts again now (never shortened); the "start
        within" notice follows."""
        t.ready_by = max(t.ready_by or 0.0, now + self._s("showup_minutes") * MINUTE)
        for n in self.notices.get(t.person, []):
            if n["kind"] in ("your_turn", "resumed") and n.get("card") == card.id and "expires_at" in n:
                n["expires_at"] = round(t.ready_by, 1)

    def engine_down(self, port) -> None:
        """The card's engine went away (a crash, the owner's stop, Gaming, the host letting go of it). A
        turn waiting for it gets it started again - a ready one through its kept door, a started one once
        (its clock paused meanwhile, docs 8.13); a started turn whose engine the owner stopped, or that
        already had its one restart, ends with its time owed."""
        with self.lock:
            now = self.now()
            for c in self.cards.values():
                if c.port == port:
                    c.last_port = c.port
                    c.port = c.proxy_port = None
                    c.owner_up = False
                    c.released_port = None
                    lost, c.lost_port = c.lost_port is not None, None
                    c.dev_errors, c.blip_port = [], None
                    c.jobs = {"running": [], "pending": []}
                    c.started_at = {}
                    c.owner_running = False
                    c.watch = False
                    t = c.turn
                    if t and t.pause_since is not None:
                        self._unpause_clock(t, now)
                    if t is not None and not t.drain and not self._like_owner(t.person) and self.turns \
                            and not self.closed:
                        if t.started is None and c.no_restart:
                            # (The owner stopped it himself while this turn was being offered: the card is
                            # his until Give it back; the person keeps the whole turn, owed.)
                            self._engine_gone(c, t, "owner")
                        elif t.started is None:
                            self._want_engine(c, t, "turn", now)
                        elif c.no_restart or "restart" in t.starts or not self._want_engine(c, t, "restart", now):
                            self._engine_gone(c, t, "owner" if c.no_restart else "crash")
                        else:
                            t.restarting = True
                            t.pause_since = now        # (the restart time isn't the turn's)
                            # (Its person hears why nothing runs for a moment - and that it isn't their time.)
                            self._notice(t.person, "engine_restarting", c.id,
                                         f"The {c.name}'s picture engine is starting fresh; your turn's clock is "
                                         "paused meanwhile.")
                    elif t is not None and t.drain and self.turns and not self.closed:
                        self._drain_engine_lost(c, t, now)
                    if lost and c.turn is None:
                        # (The process that lost its card is gone: the line waited for that - _pick -, and the
                        # next turn's engine is started fresh through the door kept for it.)
                        self._pick(c)
                    self._bump()
        self._flush()

    def _drain_engine_lost(self, card, t, now) -> None:
        """(Under the lock) the engine of a turn that is ending has gone (the owner closed it while the turn
        drained toward Gaming, a crash): nothing is left to wait for - the turn ends now, not after
        finish_max_minutes. A picture it was letting finish is saved for the person's next turn (unless
        they left), and they are told as the turn ends. The owner's own Stop (no_restart) holds the card
        for him until Give it back, as for a turn that wasn't ending: the next turn doesn't start it again."""
        d = t.drain
        d["engine_lost"] = True
        if card.no_restart:
            self._owner_stop_hold(card, now, t.person)
        if d["step"] == "running" and d.get("run") and not d.get("run_saved"):
            keep = d.get("keep", True) and d["reason"] != "leave"
            if keep:
                n = self._stash(t.person, card.id, [d["run"]], True, now, drain=d)
                d["stashed"] += n
                d["run_saved"] = n > 0
        if d["step"] == "running":
            d["step"] = "final"
            d["finished_run"] = False
        tid, cid = t.id, card.id
        self._post(lambda: self._drain_run(cid, tid))

    def held_engine_ports(self, card_id="all") -> list:
        """The engine ports the line takes to be up on the cards the owner holds (Use it now, Gaming) - that
        card's, or every listed card's: before Give it back picks the next turn, host.py looks at the agent's
        engines once, so an engine that went away under the hold isn't offered as running."""
        with self.lock:
            return [c.port for c in self.cards.values() if c.listed and c.hold is not None and c.port is not None
                    and (card_id == "all" or c.id == card_id)]

    def offline_port(self, port) -> bool:
        """Is that engine's card offline ("error", offline) - the give-back is _release_offline's?"""
        with self.lock:
            return any(c.port == port and c.error is not None and c.error_kind == "offline"
                       for c in self.cards.values())

    def card_of_port(self, port):
        with self.lock:
            for c in self.cards.values():
                if c.port == port:
                    return c.id
        return None

    def needs_engine(self, port) -> bool:
        """Does the line need that engine kept (a turn on its card, or saved pictures due there)?
        (Called by the host's engine holds, under their lock: takes only this board's lock.)"""
        with self.lock:
            if not self.turns:
                return False
            for c in self.cards.values():
                if c.port != port:
                    continue
                if c.hold and c.hold["kind"] == "gaming":
                    return False
                if c.owner_kept == port:
                    return False                   # (the broken process his window holds: never the line's)
                if c.turn is not None:
                    return True                    # (a turn ending on a card gone offline: its pictures are
                    #                                saved first - then _finish gives the engine back)
                if (c.error is not None and c.error_kind == "offline") or c.lost_port == port:
                    # (that process lost its card - also once Check again has cleared the card's problem: not
                    # kept for saved pictures - they run on a fresh one)
                    return False
                # (A place parked after a missed turn doesn't keep ComfyUI for its saved pictures: that
                # computer may be gone for the evening. Nor one "Who can use my cards" keeps out - Nobody right
                # now, Only my VIPs: nothing of theirs runs meanwhile, maybe all evening.)
                return any(items and any(t.person == p and t.card == c.id and not t.parked
                                         and not self._access_out(t.person)
                                         for t in self.tickets.values())
                           for (p, cid), items in self.saved.items() if cid == c.id)
        return False

    # ------------------------------------------------------------------ the line
    def _tickets(self, card_id, states=("waiting", "away")) -> list:
        return [t for t in self.tickets.values() if t.card == card_id and t.state in states]

    def _ticket_of(self, person, card_id):
        for t in self.tickets.values():
            if t.person == person and t.card == card_id:
                return t
        return None

    def _primary(self, t, now):
        return t.order if self._s("line_order") == "first" else self._used_s(t.person, now) // MINUTE

    def _key(self, t, now):
        return (self._primary(t, now), t.order, t.id)

    def _choose(self, cands: list, passes: dict, now) -> tuple:
        """(winner, regulars it passes) by docs 2.5 (_choose1); a winner who let someone among `cands` go
        first ("let the next person go first") gives way to them - one time, for that person only."""
        w, passed = self._choose1(cands, passes, now)
        seen = {w.id}
        for _ in range(len(cands)):
            ys = [t for t in cands if t.id in w.yields and t.id not in seen] if w.yields else []
            if not ys:
                break
            w, passed = self._choose1(ys, passes, now)[0], []
            seen.add(w.id)
        return w, passed

    def _choose1(self, cands: list, passes: dict, now) -> tuple:
        """(winner, regulars it passes) by docs 2.5: hand-backs first (oldest bump first), then VIPs
        within the pass counter, then the line order."""
        hb = [t for t in cands if t.bumped_at is not None]
        if hb:
            return min(hb, key=lambda t: (t.bumped_at, t.order, t.id)), []
        key = lambda t: self._key(t, now)        # noqa: E731
        if self._s("vip_ahead"):
            vips = [t for t in cands if self._vip(t.person)]
            if vips:
                v = min(vips, key=key)
                if self._s("vip_max_pass") > 0:
                    # (Everyone the VIP goes ahead of counts - with "least used today", one who used the
                    # same minutes and came earlier too, or the counter would never stop a VIP.)
                    kv = key(v)
                    passed = [r for r in cands if not self._vip(r.person) and key(r) < kv]
                else:
                    # (0: VIPs only win ties - a regular ahead on the line's own measure goes first.)
                    pv = self._primary(v, now)
                    passed = [r for r in cands if not self._vip(r.person) and self._primary(r, now) < pv]
                starving = [r for r in passed if passes.get(r.id, 0) >= self._s("vip_max_pass")]
                if starving:
                    return min(starving, key=key), []
                return v, passed
        return min(cands, key=key), []

    def _eligible(self, person, card_id, now, others_waiting=None) -> bool:
        if self._like_owner(person):
            return False                          # (they never wait in a line)
        if self._blocked(person, now):
            return False
        access = self._s("access")
        if access == "nobody" or (access == "vip_only" and not self._vip(person)):
            return False
        if self._p(person).get("can_use") not in ("both", "pictures"):
            return False
        if self._s("one_card_each"):
            holds_other = any(c.turn and c.turn.person == person and c.id != card_id and not c.turn.drain
                              for c in self.cards.values())
            if holds_other:
                if others_waiting is None:
                    others_waiting = any(t.person != person for t in self.tickets.values()
                                         if t.state in ("waiting", "away"))
                if others_waiting:
                    return False
        return True

    def line_order(self, card_id, now=None) -> list:
        """The waiting tickets of a card in the order they would be picked (VIP passes simulated)."""
        now = self.now() if now is None else now
        rest = self._tickets(card_id)
        passes = {t.id: t.passes for t in rest}
        out = []
        while rest:
            w, passed = self._choose(rest, passes, now)
            if w.state == "waiting" and not w.parked and self._eligible(w.person, card_id, now):
                # (Only a VIP the card could go to passes anyone: _pick skips one who is away, parked, blocked or kept
                # out - they pass nobody.)
                for r in passed:
                    passes[r.id] = passes.get(r.id, 0) + 1
            out.append(w)
            rest = [t for t in rest if t is not w]
        return out

    def _pick(self, card) -> None:
        """(Under the lock) docs 2.5: who goes next on a free card. No I/O."""
        if (not self.turns or not card.listed or card.turn or card.error or card.hold or self._paused(card)):
            return
        if card.lost_port is not None and card.lost_port == card.port:
            # (That ComfyUI lost its card - the eGPU dropped: it is being given back, and the next turn waits for
            # its door to close, then starts a fresh one - engine_down.)
            return
        if card.owner_kept is not None:
            return                                 # (his window holds its broken ComfyUI: the card is "error")
        now = self.now()
        if card.give_to:
            gt = self._ticket_of(card.give_to, card.id)
            if card.give_wait and self._unchecked(gt, now):
                # (The owner's give, read back after a restart with the line: the card waits for whom he gave it to,
                # not checked in yet - until their check-in time at most, as for a restored holder.)
                return
            person, card.give_to, card.give_wait = card.give_to, None, False
            if gt is not None:
                self._ready(card, gt, "given", now)
                return
            # (They left the line - or were taken out of it - since: the owner's give lapses; the line goes on.)
        skip = set()
        while True:
            cands = [t for t in self._tickets(card.id) if t.id not in skip and not t.parked
                     and self._eligible(t.person, card.id, now)]
            if not cands:
                return
            w, passed = self._choose(cands, {t.id: t.passes for t in cands}, now)
            if w.state == "away":
                if w.drop_at is not None and now < w.drop_at and w.bumped_at is not None:
                    # (A turn - or a hand-back - restored after a restart, its person not checked in yet: the
                    # card waits for them, as it was theirs - until drop_at at most; the "drop" step then
                    # takes the place out and picks again. drop_at is only ever set by _load_line, and goes
                    # as they check in, _seen.)
                    return
                # (Skipped once, then out - but a place restored after a restart keeps its check-in time.)
                if w.skipped and (w.drop_at is None or now >= w.drop_at):
                    self._remove(w, f"You were away when it was your turn on the {card.name}, so you've left the line.")
                else:
                    w.skipped = True
                    skip.add(w.id)
                continue
            for r in passed:
                r.passes += 1
            self._ready(card, w, "hand_back" if w.saved_minutes is not None else "line", now)
            return

    def _restored_wait(self, card, now):
        """(Under the lock) the place restored after a restart that the free card is waiting for - first in line,
        its person not checked in yet, before its drop_at (_pick waits for them, as the card was theirs) -, or
        None. Views show the card "ready", held for them until then, not "free"."""
        if (not self.turns or not card.listed or card.turn or card.error or card.hold or self._paused(card)
                or card.owner_kept is not None or (card.lost_port is not None and card.lost_port == card.port)):
            return None
        if card.give_to:
            # (the owner's give, restored with the line: the card waits for whom he gave it to - _pick)
            gt = self._ticket_of(card.give_to, card.id)
            return gt if (card.give_wait and self._unchecked(gt, now)) else None
        cands = [t for t in self._tickets(card.id) if not t.parked and self._eligible(t.person, card.id, now)]
        if not cands:
            return None
        w = self._choose(cands, {t.id: t.passes for t in cands}, now)[0]
        if self._unchecked(w, now) and w.bumped_at is not None:
            return w
        return None

    @staticmethod
    def _unchecked(tk, now) -> bool:
        """Is that place one restored after a restart whose person hasn't checked in yet, before its check-in time?"""
        return tk is not None and tk.state == "away" and tk.drop_at is not None and now < tk.drop_at

    def _new_ticket(self, person, card_id, app, now) -> Ticket:
        self.seq += 1
        t = Ticket("t_" + secrets.token_hex(4), person, card_id, app, now, float(self.seq))
        self.tickets[t.id] = t
        self.left.pop((person, card_id), None)      # (back in line: walk-ins join by themselves again)
        for x in self.tickets.values():             # (someone else wants the card: a parked place is
            if x.card == card_id and x.parked and x.person != person:     # offered again first)
                x.parked = False
        return t

    def _unpark(self, tk) -> bool:
        """(Under the lock) that computer is back (its door, a join, a start): a place kept after a missed
        turn may be offered the card again. True when it was parked."""
        if tk is None or not tk.parked:
            return False
        tk.parked = False
        self._bump()
        return True

    def _pick_all(self) -> None:
        """(Under the lock) every card looks for its next person ("one card each": a person who no
        longer holds a card - or whom nobody waits behind any more - may take a free one now)."""
        for c in list(self.cards.values()):
            self._pick(c)

    def _length(self, person, kind, ticket) -> float:
        owed = (max(1.0, float(ticket.saved_minutes)) * MINUTE
                if ticket is not None and ticket.saved_minutes is not None else None)
        if kind == "hand_back" and owed is not None:
            return owed
        x = self._s("vip_turn_x") if self._vip(person) else 1
        full = float(self._s("turn_minutes")) * MINUTE * float(x)
        # (The owner's Give turn to someone owed minutes after a bump: a whole turn - never fewer minutes than they're
        # owed, which go as it starts.)
        return max(full, owed) if (kind == "given" and owed is not None) else full

    def _ready(self, card, ticket, kind, now) -> None:
        """(Under the lock) the card is held for that person (state ready)."""
        self.turn_seq += 1
        showup = self._s("showup_minutes") * MINUTE
        t = Turn(self.turn_seq, card.id, ticket.person, ticket.id, kind, now, now + showup,
                 self._length(ticket.person, kind, ticket))
        ticket.state, ticket.skipped = "ready", False
        ticket.yields.clear()
        for x in self.tickets.values():             # ("let the next person go first" is one time)
            x.yields.discard(ticket.id)
        card.turn = t
        card.start_fails = 0                        # (8.12: one retry for each person's turn)
        if card.port is None and card.no_restart:
            # (The owner stopped this card's engine himself, so the line won't start it for this turn: the
            # person's own start does, and their show-up time counts from the engine being up - engine_up.
            # Waiting for that start is bounded: ENGINE_START_S, then the show-up time, _ready_limit.)
            t.ready_by = None
        within = f" Start within {self._s('showup_minutes')}:00" if t.ready_by is not None else ""
        if kind == "hand_back":
            self._notice(ticket.person, "resumed", card.id, f"The card's back — your turn continues "
                         f"({_mins(t.length)} min)." + (within + "." if within else ""),
                         expires_at=round(t.ready_by, 1) if t.ready_by is not None else None)
        else:
            self._notice(ticket.person, "your_turn", card.id, f"It's your turn on the {card.name}!"
                         + (within + " or it goes to the next person." if within else ""),
                         expires_at=round(t.ready_by, 1) if t.ready_by is not None else None)
        if self.saved.get((ticket.person, card.id)):
            if self.ws.get((ticket.person, card.id)):
                self._post(lambda: self._submit_saved(card.id, t.id))
            else:
                t.saved_wait_until = now + SAVED_WS_WAIT_S
        # ("You're next" only to someone the card could go to next: not blocked, kept out, away or parked.)
        cont = self._contenders(card, ticket.person, now)
        nxt = [x for x in self.line_order(card.id, now) if x in cont]
        if nxt:
            e = self.etas(card, now).get(nxt[0].id)
            self._notice_once(nxt[0].person, "next_up", card.id, f"You're next on the {card.name}"
                              + (f" ({eta_text(e)})." if e else "."))
        # (The card's engine went away while its door stayed open for the line - Gaming, a crash: it is
        # started again for this turn, docs 8.13.)
        self._want_engine(card, t, "turn", now)
        self._bump()

    def _start(self, card, t, now) -> None:
        """(Under the lock) ready -> in use: the turn's clock starts."""
        if t.started is not None:
            return
        t.started = now
        t.ready_by = None
        tk = self.tickets.get(t.ticket)
        if tk:
            tk.state = "active"
            tk.bumped_at, tk.saved_minutes = None, None
        # ("Start within 2:00" is stale once it has started: the notice goes.)
        lst = self.notices.get(t.person)
        if lst:
            self.notices[t.person] = [n for n in lst if not (n["kind"] in ("your_turn", "resumed")
                                                             and n.get("card") == card.id)]
        self._idle_from(t, now)
        self._arm(card, now)
        if card.owner_running and t.pause_since is None:
            t.pause_since = now
        self._bump()

    def _idle_from(self, t, now) -> None:
        im = self._s("idle_minutes")
        t.idle_next = (now + im * MINUTE) if im else None

    def _waiting_for(self, card, person) -> list:
        """(Under the lock) everyone else with a place in the card's line (away ones too) - _contenders is who
        could take the card next."""
        return [x for x in self._tickets(card.id) if x.person != person]

    def _contenders(self, card, person, now) -> list:
        """(Under the lock) the places that make a turn contended: someone the card could go to next - waiting (not
        away), not parked, and allowed it now (_eligible: not blocked, not kept out, can use pictures, not holding
        another card under "one card each") - and none while the card is paused (nobody new starts on it)."""
        if self._paused(card):
            return []
        return [x for x in self._tickets(card.id, ("waiting",)) if x.person != person and not x.parked
                and self._eligible(x.person, card.id, now)]

    def _arm(self, card, now) -> None:
        """(Under the lock) the turn clock (2.6): a deadline only while someone who could take the card next
        waits (_contenders)."""
        t = card.turn
        if t is None or t.started is None or t.drain:
            return
        waiting = self._contenders(card, t.person, now)
        if waiting and t.deadline is None:
            warn = self._s("warn_minutes")
            # `deadline` is kept without the owner's picture running now (_deadline adds that on); `base`
            # already is, while the grace "now + warn" is a time on the wall clock: the pause so far
            # comes off it, not off `base`.
            base = t.started + t.length + t.paused_s + t.bonus
            ongoing = (now - t.pause_since) if t.pause_since is not None else 0.0
            t.deadline = max(base, now + max(warn, 1) * MINUTE - ongoing)
            t.bonus = 0.0
            t.warned = False
            t.contended_since = now
            if self._s("idle_minutes"):
                # (Idle hands the card on only for someone who was waiting: a holder quiet while nobody was gets the
                # whole idle time from the moment someone could take it - _idle_check counts from then too.)
                t.idle_next = max(t.idle_next or 0.0, now + self._s("idle_minutes") * MINUTE)
        elif not waiting and t.deadline is not None:
            t.deadline, t.warned = None, False
            self._contended_stop(t, now)

    def _contended_stop(self, t, now) -> None:
        if t.contended_since is not None:
            d = max(0.0, now - t.contended_since)
            t.contended_s += d
            today = self._today(now)
            today[t.person] = today.get(t.person, 0.0) + d
            t.contended_since = None

    def _deadline(self, t, now):
        if t.deadline is None:
            return None
        return t.deadline + ((now - t.pause_since) if t.pause_since is not None else 0.0)

    def _unpause_clock(self, t, now) -> None:
        if t.pause_since is None:
            return
        d = max(0.0, now - t.pause_since)
        t.paused_s += d
        if t.deadline is not None:
            t.deadline += d
        t.pause_since = None
        if t.started is not None and not t.drain and self._s("idle_minutes"):
            # (Idle didn't count while the clock was paused - the owner's pictures had the card: the holder gets the
            # whole idle time from now, as from a picture of theirs finishing.)
            t.last_done = max(t.last_done or 0.0, now)
            t.idle_next = max(t.idle_next or 0.0, now + self._s("idle_minutes") * MINUTE)

    def _recheck(self, card) -> None:
        """(Under the lock) the line may not need the card's engine any more: its hold looks again."""
        if card is not None and card.port is not None:
            port = card.port
            self._post(lambda: self.eff.engine_changed(port))

    def _remove(self, t, text=None, kind="removed") -> None:
        """(Under the lock) a ticket leaves the line."""
        self.tickets.pop(t.id, None)
        if text:
            self._notice(t.person, kind, t.card, text)
        c = self.cards.get(t.card)
        if c is not None:
            self._arm(c, self.now())
        self._bump()

    # ------------------------------------------------------------------ notices
    def _notice(self, person, kind, card_id=None, text="", **extra) -> None:
        now = self.now()
        # (always growing - also across host restarts, from the clock: Board.__init__)
        self.nseq = max(self.nseq + 1, int(now * 1000))
        n = {"id": f"n_{self.nseq}", "kind": kind, "card": card_id, "text": text, "at": round(now, 1)}
        n.update(extra)
        lst = [x for x in self.notices.get(person, []) if now - x["at"] < NOTICE_AGE_S]
        lst.append(n)
        self.notices[person] = lst[-NOTICES_KEEP:]
        self._bump()

    def _notice_once(self, person, kind, card_id, text) -> None:
        lst = self.notices.get(person, [])
        if lst and lst[-1]["kind"] == kind and lst[-1]["card"] == card_id:
            return
        self._notice(person, kind, card_id, text)

    def _unnotice(self, person, kinds, card_id) -> bool:
        """(Under the lock) take back that person's notices of those kinds about the card (they are about something
        that is over now). True when there were any."""
        lst = self.notices.get(person)
        if not lst:
            return False
        keep = [n for n in lst if not (n["kind"] in kinds and n.get("card") == card_id)]
        if len(keep) == len(lst):
            return False
        self.notices[person] = keep
        return True

    def _drop_hold_notices(self, card) -> None:
        """(Under the lock) the owner's hold on the card has ended (Give it back, its time ran out, a new hold in its
        place): the owner notices about that hold - "stop_hold" (his Stop took the card), "waiting_on_your_hold"
        (someone has waited 10 min for it) - are taken back, so a later hold doesn't show them again."""
        if self._unnotice(OWNER_ID, ("stop_hold", "waiting_on_your_hold"), card.id):
            self._bump()

    # ------------------------------------------------------------------ ETAs (2.7)
    def _typical(self, card, length) -> float:
        xs = sorted(card.typical_turn[-JOB_TIMES_KEEP:])
        typ = xs[len(xs) // 2] if xs else length
        return min(max(typ, 3 * MINUTE), length)

    def etas(self, card, now=None) -> dict:
        """{ticket id: [lo, hi] minutes (rounded to 5) or None} for the card's line (docs 2.7)."""
        now = self.now() if now is None else now
        order = self.line_order(card.id, now)
        if not order:
            return {}
        showup = self._s("showup_minutes") * MINUTE
        if (card.hold or card.error or card.owner_kept is not None or self._paused(card)
                or self._s("access") == "nobody"):
            # (The owner holds it, it isn't working, or nobody new starts on it: no estimate.)
            return {t.id: None for t in order}
        # (A turn that ends while a picture runs may let it finish - up to finish_max_minutes - before the next.)
        fin = self._s("finish_max_minutes") * MINUTE if self._s("finish") == "let_finish" else 0.0
        t = card.turn
        rw = self._restored_wait(card, now) if t is None else None
        if t is None:
            lo = hi = 0.0
        elif t.drain:
            d = t.drain
            grace = self._s("finish_max_minutes") * MINUTE if d["how"] == "graceful" else 0
            lo, hi = 0.0, max(0.0, d["started"] + grace - now) + INFLIGHT_WAIT_S
        elif t.started is None:
            lo, hi = 0.0, max(0.0, (t.ready_by or now) - now) + t.length + fin
        else:
            dl = self._deadline(t, now)
            hi = (max(0.0, dl - now) if dl is not None else t.length) + fin
            if self._s("idle_minutes"):
                lo = 0.0
            else:
                lo = min(hi, max(0.0, self._typical(card, t.length) - (now - t.started)))
        if rw is not None and rw in order:
            order = [rw] + [j for j in order if j is not rw]     # (the card waits for them: first)
        gt = self._ticket_of(card.give_to, card.id) if card.give_to and rw is None else None
        if gt is not None and gt in order:
            order = [gt] + [j for j in order if j is not gt]     # (the owner gave it to them: first - _pick)
        else:
            gt = None
        out = {}
        for j in order:
            if j is not rw and (j.state != "waiting" or j.parked or not self._eligible(j.person, card.id, now)):
                # (Someone the card can't go to now - away, parked after a missed turn, blocked, kept out by "Only
                # my VIPs", holding another card under "one card each": no estimate, nor a wait for the people
                # behind them. A place restored after a restart that the card waits for - rw - is first.)
                out[j.id] = None
                continue
            out[j.id] = [int(lo // (5 * MINUTE)) * 5, max(5, int(math.ceil(hi / (5 * MINUTE) - 1e-9)) * 5)]
            ln = self._length(j.person, "given" if j is gt else
                              "hand_back" if j.saved_minutes is not None else "line", j)
            lo += self._typical(card, ln)
            hi += ln + showup + fin
        return out

    def _no_eta(self, card, tk, now, rw=None):
        """(Under the lock) why that place in the card's line has no estimate (etas gave None) - the card's own state
        ("gaming", "owner", "error", "paused") or the person's ("away", "parked", "blocked", "kept_out", "chat_only",
        "pictures_off" - can use "nothing" -, "other_card": holding the other card under "one card each") -, or None."""
        if card.hold is not None:
            return "gaming" if card.hold["kind"] == "gaming" else "owner"
        if card.error or card.owner_kept is not None:
            return "error"
        if self._paused(card) or self._s("access") == "nobody":
            return "paused"
        if tk is rw:
            return None
        if tk.state != "waiting":
            return "away"
        if tk.parked:
            return "parked"
        if self._blocked(tk.person, now):
            return "blocked"
        if self._access_out(tk.person):
            return "kept_out"
        cu = self._p(tk.person).get("can_use")
        if cu not in ("both", "pictures"):
            # ("chat" only, or "nothing": the owner turned off this computer's use of the host - _refusal's words)
            return "chat_only" if cu == "chat" else "pictures_off"
        if not self._eligible(tk.person, card.id, now):
            return "other_card"
        return None

    # ------------------------------------------------------------------ admission (4.3)
    def _refusal(self, person, now, kind="pictures"):
        """Why that computer can't use the host's cards at all now (plain English), or None."""
        host = self.eff.host_name()
        b = self._p(person).get("blocked_until")
        if self._blocked(person, now):
            return (f"The owner paused your use until {clock_text(b)}." if isinstance(b, (int, float))
                    else f"The owner paused this computer's use of {host} for now.")
        cu = self._p(person).get("can_use")
        if kind == "pictures" and cu not in ("both", "pictures"):
            return f"The owner has set this computer to use only chat on {host}." if cu == "chat" else \
                f"The owner has turned off this computer's use of {host}."
        if kind == "chat" and cu not in ("both", "chat"):
            return f"The owner has set this computer to use only pictures on {host}." if cu == "pictures" else \
                f"The owner has turned off this computer's use of {host}."
        return None

    def _access_refusal(self, person):
        host = self.eff.host_name()
        access = self._s("access")
        if access == "nobody":
            return 403, f"{host} isn't sharing its cards right now."
        if access == "vip_only" and not self._vip(person):
            return 403, f"Right now {host} shares its cards only with its VIPs."
        return None

    def _join_refusal(self, person, card, now):
        bad = self._access_refusal(person)
        if bad:
            return bad
        if len(self._tickets(card.id)) >= self._s("max_line"):
            return 409, f"The line for the {card.name} is full ({_plural(self._s('max_line'), 'person', 'people')})."
        if not self._rate(person, "join", JOINS_PER_MIN, 60, now):
            return 429, "That's a lot of joins in one minute. Wait a minute, then join again."
        return None

    def _wait_text(self, person, card, now) -> str:
        tk = self._ticket_of(person, card.id)
        kept = self._access_kept(person) if tk else None
        if kept:
            return kept                            # (no place number: they aren't offered a card meanwhile)
        pos = self._position(tk, now) if tk else None
        where = f" You're {ordinal(pos)} in line ({eta_text(self.etas(card, now).get(tk.id))})." if pos else ""
        if card.hold:
            who = ("The owner is gaming on" if card.hold["kind"] == "gaming" and self._s("tell_gaming")
                   else "The owner is using")
            return f"{who} the {card.name} right now.{where}"
        if self._paused(card) and not card.turn:
            return f"{self._paused_text(card)}{where}"
        t = card.turn
        if t and t.person != person:
            return f"It isn't your turn on the {card.name} yet.{where}"
        rw = self._restored_wait(card, now) if t is None else None
        if rw is not None and rw.person != person:
            # (after a restart the card waits for whoever had it - "ready", held for them: not "free")
            return f"It isn't your turn on the {card.name} yet.{where}"
        if card.error or card.owner_kept is not None:
            return f"The {card.name} isn't working right now; your place in line is kept.{where}"
        return f"The {card.name} isn't free yet.{where}"

    def _shown_order(self, card, now) -> list:
        """(Under the lock) the card's line as people see it: line_order without the place restored after a restart that
        the free card waits for (_restored_wait) - that one shows as the card's holder ("held for"), and whoever is
        next behind it reads 1st."""
        order = self.line_order(card.id, now)
        rw = self._restored_wait(card, now) if card.turn is None else None
        if rw is not None:
            return [t for t in order if t is not rw]
        gt = self._ticket_of(card.give_to, card.id) if card.give_to else None
        if gt is not None and gt in order:
            # (The owner's Give turn while the card is held, paused or still draining the turn before: whom he gave it
            # to gets it first once it's back - _pick -, so they read 1st, and a hand-back behind them 2nd.)
            order = [gt] + [t for t in order if t is not gt]
        return order

    def _back_position(self, card, t, now):
        """(Under the lock) the place in the card's line a turn draining toward a hand-back (an owner bump - Use it now,
        Gaming, Give turn - or a card problem) comes back to: 1 + the older hand-backs in the line, which go first - for
        a Give turn not counting whom he gave it to, who goes before them all ("Nth in line after them") -, as _finish
        words its "bumped" notice. None for any other turn."""
        if t is None or not t.drain or t.drain["reason"] not in BUMP_KINDS or self._like_owner(t.person):
            return None
        given = t.drain["reason"] == "given" and card.give_to is not None and card.give_to != t.person
        return 1 + sum(1 for x in self.line_order(card.id, now)
                       if x.bumped_at is not None and x.person != t.person and not (given and x.person == card.give_to))

    def _position(self, tk, now) -> int | None:
        if tk is None or tk.state not in ("waiting", "away"):
            return None
        card = self.cards.get(tk.card)
        order = self._shown_order(card, now) if card is not None else self.line_order(tk.card, now)
        for i, t in enumerate(order):
            if t is tk:
                return i + 1
        return None

    NOT_READY = "This card isn't ready for other computers yet. This page checks again by itself."

    def admit(self, person, card_id, cls: str, engine: bool = True) -> Decision:
        """May this computer's request of class `cls` (ws, submit, mutate, html, read, ...) reach the
        card's engine? allow | view (reads and WebSocket; submits are saved) | wait (the waiting
        page) | refuse. `engine` False: the card's engine isn't there (a door kept open for its line) -
        nothing will reach an engine, so a turn's clock isn't started by this request."""
        with self.lock:
            dec = self._admit(person, card_id, cls, self.now(), engine)
        self._flush()
        return dec

    def _admit(self, person, card_id, cls, now, engine: bool = True) -> Decision:
        if not self.turns:
            return ALLOW
        card = self.cards.get(card_id) if card_id is not None else None
        if card is not None or self._like_owner(person):
            self._seen(person, now)
        if self._like_owner(person):
            return ALLOW                           # (the owner's other computers never wait)
        if card is None:
            # (A door whose card the line doesn't know (yet): nothing is let through on a guess.)
            return Decision("wait", 409, "Not ready", self.NOT_READY)
        why = self._refusal(person, now)
        if why:
            return Decision("refuse", 403, "Not available", why)
        t = card.turn
        if t and t.person == person:
            if t.drain:
                return Decision("view")
            if not engine:
                # (Its door is up, its engine isn't: the holder's request starts it again, once - 8.13.)
                self._want_engine(card, t, "request", now)
            if t.started is None:
                if now > self._ready_limit(t) and t.inflight == 0 and not self._starting(t, now):
                    self._missed(card, t, now)
                elif not engine:
                    return Decision("view")
                else:
                    self._start(card, t, now)
                    return ALLOW
            else:
                return ALLOW
        tk = self._ticket_of(person, card_id)
        self._unpark(tk)                           # (a place kept after a missed turn: they're back)
        kept = self._access_kept(person) if tk is not None else None
        if kept:
            # ("Who can use my cards" changed since they joined - Nobody right now, Only my VIPs: their place
            # is kept, nothing of theirs reaches the engine meanwhile - no request class, a look or a socket
            # included - and their hold on it isn't renewed: host.py refuses every one of `kept`.)
            return Decision("wait", 409, "Not available", kept, kept=True)
        if tk is None:
            if not card.listed:
                return Decision("refuse", 403, "Not available", f"The {card.name} isn't shared any more.")
            bad = self._access_refusal(person)
            if bad:
                return Decision("refuse", bad[0], "Not available", bad[1])
            if cls not in JOIN_CLASSES:
                if self._hold_closed(card):
                    return Decision("wait", 409, "Not available", self._wait_text(person, card, now), kept=True)
                return Decision("view")            # (a look: no place in line is taken for it)
            if (person, card_id) in self.left:
                # (They left the line, the owner took them out, or they were done: only their own join brings
                # them back.)
                return Decision("wait", 409, "Not in line", self._left_text(person, card) + " Get back in line "
                                                                                          "any time.")
            bad = self._join_refusal(person, card, now)
            if bad:
                return Decision("refuse" if bad[0] == 403 else "wait", bad[0], "Not available", bad[1])
            tk = self._new_ticket(person, card_id, None, now)
            self._joined(card, tk, now)
        elif card.turn is None:
            self._pick(card)                       # (a free card: whoever is first gets it now)
        t = card.turn
        if t and t.person == person and not t.drain:
            if not engine:
                return Decision("view")
            self._start(card, t, now)
            return ALLOW
        if self._hold_closed(card):
            # (The owner is gaming on the card, or holds it after his own Stop of its engine: an engine up under
            # that is his own - nothing of a waiting computer's reaches it, a look or a socket included, and their
            # hold on it isn't renewed: their open tab doesn't keep his engine up after he closes it.)
            return Decision("wait", 409, "Waiting for your turn", self._wait_text(person, card, now), kept=True)
        if self._s("get_ready"):
            return Decision("view")                # (every asset of ComfyUI's page asks: no words needed)
        return Decision("wait", 409, "Waiting for your turn", self._wait_text(person, card, now))

    @staticmethod
    def _hold_closed(card) -> bool:
        """Is the owner gaming on the card, or holding it after his own Stop of its engine (the hold "stopped")?
        Then an engine up on it is his: other computers' requests don't reach it (_admit), nor do their starts
        adopt it (_engine_open)."""
        return card.hold is not None and (card.hold["kind"] == "gaming" or bool(card.hold.get("stopped")))

    def _joined(self, card, tk, now) -> None:
        self._pick(card)
        self._arm(card, now)
        t = card.turn
        if not (t and t.person == tk.person):
            pos = self._position(tk, now)
            if pos:
                self._notice(tk.person, "joined", card.id, f"You're {ordinal(pos)} in line for the {card.name}, "
                             f"{eta_text(self.etas(card, now).get(tk.id), 'minutes')}. Your app opens by itself when it's "
                             "your turn.")
        self._bump()

    # ------------------------------------------------------------------ submits (4.4)
    def submit_begin(self, person, card_id, queued: int = 0) -> tuple:
        """A computer's POST /prompt, cleaned, about to go: ("allow", turn id or None, renumber) - send
        it, then submit_end; ("save", text) - keep it as a saved picture; ("refuse", message, details);
        ("too_many", message, None) - `queued` (its pictures waiting in ComfyUI) plus its saved ones
        are already jobs_per_person."""
        with self.lock:
            now = self.now()
            if not self.turns:
                return "allow", None, True
            if self._like_owner(person):
                self._seen(person, now)
                return "allow", None, False           # (tagged, not renumbered: they go first, like the owner)
            if self.cards.get(card_id) is None:
                return "refuse", self.NOT_READY, "Your picture wasn't run."
            dec = self._admit(person, card_id, "submit", now)
            card = self.cards[card_id]
            if dec.kind == "allow":
                t = card.turn
                too = self._too_many(person, card, queued)
                if too:
                    return "too_many", too, None
                if t and t.person == person and not t.drain:
                    t.inflight += 1
                    t.last_submit = now
                    self._idle_from(t, now)
                    self._bump()
                    return "allow", t.id, True
                return "allow", None, True
            if dec.kind == "view" and (self._s("get_ready") or (card.turn and card.turn.person == person)):
                # (someone else's turn with "get ready" on - or the person's own turn ending: a
                # picture sent while their turn drains is saved for next time either way, 4.3)
                return "save", dec.text, True
            if dec.kind == "refuse":
                return "refuse", dec.text, dec.text
            msg, details = self._not_now(person, card, now)
            return "refuse", msg, details

    def not_now(self, person, card_id) -> tuple:
        """(message, details) of a picture refused because it isn't that computer's turn (4.4)."""
        with self.lock:
            card = self.cards.get(card_id)
            if card is None:
                return "It isn't your turn on this card yet.", "Your picture wasn't run."
            return self._not_now(person, card, self.now())

    def _too_many(self, person, card, queued: int):
        """The refusal of one more picture from that computer on the card, or None: its pictures waiting
        in ComfyUI (`queued`) and saved ones together may be at most jobs_per_person (3, Pictures)."""
        limit = self._s("jobs_per_person")
        have = max(0, int(queued or 0)) + len(self.saved.get((person, card.id), []))
        if have >= limit:
            return (f"You already have {_plural(have, 'picture')} waiting on the {card.name}, the most this host "
                    "takes from one computer. Your picture wasn't run.")
        return None

    def _left_why(self, person, card_id):
        """(Under the lock) why that computer is out of the card's line by its own doing or the owner's -
        "leave", "removed", "done" or "ended" (the owner's End turn) -, or None."""
        v = self.left.get((person, card_id))
        if v is None:
            return None
        return v[1] if isinstance(v, tuple) and len(v) > 1 and v[1] in LEFT_WHYS else "leave"

    def _left_text(self, person, card) -> str:
        why = self._left_why(person, card.id)
        if why == "done":
            return f"Your turn on the {card.name} is over."
        if why == "ended":
            return f"The owner ended your turn on the {card.name}."
        if why == "removed":
            return f"The owner took you out of the line for the {card.name}."
        return f"You left the line for the {card.name}."

    def _not_now(self, person, card, now) -> tuple:
        tk = self._ticket_of(person, card.id)
        if tk is None and (person, card.id) in self.left and not (card.turn and card.turn.person == person):
            if self._left_why(person, card.id) == "done":
                return "Your turn is over. Get back in line to run pictures.", "Your picture wasn't run."
            return self._left_text(person, card), "Get back in line to run pictures. Your picture wasn't run."
        kept = self._access_kept(person) if tk else None
        if kept:
            return kept, "Your picture wasn't run."
        pos = self._position(tk, now) if tk else None
        where = (f"You're {ordinal(pos)} in line, {eta_text(self.etas(card, now).get(tk.id))}. " if pos else "")
        if card.hold:
            msg = f"The owner is using the {card.name} right now."
        elif self._paused(card) and not card.turn:
            msg = self._paused_text(card)
        elif (card.error or card.owner_kept is not None) and not card.turn:
            msg = f"The {card.name} isn't working right now."
        else:
            msg = f"It isn't your turn on the {card.name} yet."
        return msg, where + "Your picture wasn't run."

    def submit_end(self, card_id, turn_id, ok: bool) -> None:
        with self.lock:
            c = self.cards.get(card_id)
            t = c.turn if c else None
            if t is None or t.id != turn_id:
                return
            t.inflight = max(0, t.inflight - 1)
            if t.drain and t.inflight == 0:
                self._post(lambda: self._drain_run(card_id, turn_id))
            self._bump()
        self._flush()

    def saved_ids(self, person, card_id) -> set:
        with self.lock:
            return {s["prompt_id"] for s in self.saved.get((person, card_id), [])}

    def saved_count(self, person, card_id) -> int:
        with self.lock:
            return len(self.saved.get((person, card_id), []))

    def save_picture(self, person, card_id, body: dict, queued: int = 0) -> tuple:
        """Keep a cleaned POST /prompt body as a saved picture (get ready while you wait). (200, ComfyUI-like
        answer) or (400, refusal text)."""
        with self.lock:
            now = self.now()
            card = self.cards.get(card_id)
            lst = self.saved.setdefault((person, card_id), [])
            limit = self._s("jobs_per_person")
            if len(lst) + queued >= limit or len(lst) >= SAVED_PER_CARD:
                return 400, (f"You already have {_plural(min(limit, len(lst) + queued), 'picture')} waiting on the "
                             f"{card.name if card else 'card'}, the most this host takes from one computer.")
            b = {k: v for k, v in body.items() if k not in ("number", "front", "prompt_id")}
            size = len(json.dumps(b))
            total = sum(len(json.dumps(s["body"])) for v in self.saved.values() for s in v)
            if total + size > SAVED_MAX_BYTES:
                return 400, "This host can't keep more saved pictures right now."
            pid = body.get("prompt_id") or str(uuid.uuid4())
            lst.append({"prompt_id": pid, "person": person, "card": card_id, "body": b, "source": "ready",
                        "created": round(now, 1), "attempts": 0})
            self.held_dirty.add((person, card_id))
            tk = self._ticket_of(person, card_id)
            pos = self._position(tk, now) if tk else None
            eta = self.etas(card, now).get(tk.id) if (tk and card) else None
            where = f" ({ordinal(pos)} in line)" if pos else ""
            self._bump()
            return 200, {"prompt_id": pid, "number": -1, "node_errors": {},
                         "aihost": {"saved": True, "position": pos, "eta": eta,
                                    "text": f"Saved — it starts by itself on your turn{where}."}}

    def drop_saved(self, person, card_id, ids=None) -> int:
        """A computer's queue clear (ids None) or delete: its saved pictures there go too."""
        with self.lock:
            lst = self.saved.get((person, card_id), [])
            keep = [s for s in lst if ids is not None and s["prompt_id"] not in ids]
            n = len(lst) - len(keep)
            if n:
                self.saved[(person, card_id)] = keep
                self.held_dirty.add((person, card_id))
                self._bump()
            return n

    def _stash(self, person, card_id, items, fresh: bool, now, drain=None) -> int:
        """(Under the lock) queue items of that person become saved pictures (bodies re-built, 4.6).
        Past SAVED_PER_CARD the rest can't be kept: with `drain`, they are counted in drain["lost"]
        (the person is told when the turn ends)."""
        lst = self.saved.setdefault((person, card_id), [])
        have = {s["prompt_id"] for s in lst}
        n = 0
        for i, it in enumerate(items):
            extra = dict(it[3]) if len(it) > 3 and isinstance(it[3], dict) else {}
            for k in ("create_time", "workflow_metadata", "aihost_person", "client_id"):
                extra.pop(k, None)
            body = {"prompt": it[2], "extra_data": extra}
            if len(it) > 4 and isinstance(it[4], list):
                body["partial_execution_targets"] = it[4]
            pid = str(uuid.uuid4()) if fresh else str(it[1])
            if pid in have:
                continue
            if len(lst) >= SAVED_PER_CARD:
                if drain is not None:
                    drain["lost"] = drain.get("lost", 0) + sum(1 for x in items[i:] if fresh or str(x[1]) not in have)
                break
            lst.insert(n, {"prompt_id": pid, "person": person, "card": card_id, "body": body, "source": "carry",
                           "created": round(now, 1), "attempts": 0})
            have.add(pid)
            n += 1
        if n:
            self.held_dirty.add((person, card_id))
        return n

    def _submit_saved(self, card_id, turn_id) -> None:
        """Send a person's saved pictures at the start of their turn, under their own prompt ids and
        their newest window's socket (8.15); a picture ComfyUI now refuses is dropped and they are told."""
        for _ in range(SAVED_PER_CARD + 2):
            with self.lock:
                c = self.cards.get(card_id)
                t = c.turn if c else None
                if t is None or t.id != turn_id or t.drain or t.submitting:
                    return
                lst = self.saved.get((t.person, card_id)) or []
                port = c.port
                if not lst or port is None:
                    return
                item = lst[0]
                person = t.person
                like = self._like_owner(person)
                t.submitting = True
                t.inflight += 1
                t.saved_wait_until = None
            st, ans = None, None
            try:
                body = json.loads(json.dumps(item["body"]))
                body["prompt_id"] = item["prompt_id"]
                extra = body.get("extra_data") if isinstance(body.get("extra_data"), dict) else {}
                extra["aihost_person"] = person
                body["extra_data"] = extra
                ws = self.eff.ws_ids(port, person)
                if ws:
                    body["client_id"] = ws[0]
                else:
                    body.pop("client_id", None)
                if not like:
                    body["number"] = self.eff.next_number(port)
                st, ans = self.eff.submit(port, body)
            except Exception as e:  # noqa: BLE001
                self.eff.log(f"share: a saved picture couldn't be sent: {e}")
            stop = False
            with self.lock:
                now = self.now()
                c = self.cards.get(card_id)
                cur = c.turn if c else None
                if cur is not None and cur.id == turn_id:
                    cur.inflight = max(0, cur.inflight - 1)
                    cur.submitting = False
                lst = self.saved.get((person, card_id)) or []
                if st == 200:
                    if item in lst:
                        lst.remove(item)
                    if cur is not None and cur.id == turn_id:
                        cur.last_submit = now
                        self._idle_from(cur, now)
                        if cur.started is None and not cur.drain:
                            self._start(c, cur, now)
                elif st is None:
                    stop = True                    # the engine didn't answer: they stay saved
                elif 400 <= st < 500:
                    if item in lst:
                        lst.remove(item)
                    why = ""
                    if isinstance(ans, dict):
                        e = ans.get("error")
                        why = (e.get("message") if isinstance(e, dict) else e) or ""
                    self._notice(person, "saved_failed", card_id, "1 saved picture couldn't run again: "
                                 f"{str(why)[:200] or 'ComfyUI refused it'}.", reason=str(why)[:200])
                else:
                    item["attempts"] = item.get("attempts", 0) + 1
                    if item["attempts"] >= SAVED_TRIES and item in lst:
                        lst.remove(item)
                        self._notice(person, "saved_failed", card_id, "1 saved picture couldn't run again: "
                                     "ComfyUI didn't take it.", reason="not taken")
                    stop = True
                self.held_dirty.add((person, card_id))
                if cur is not None and cur.id == turn_id and cur.drain and cur.inflight == 0:
                    self._post(lambda: self._drain_run(card_id, turn_id))
                self._bump()
            self._flush()
            if stop:
                return

    # ------------------------------------------------------------------ ending a turn (4.6)
    def _end(self, card, t, reason, how, **extra) -> None:
        """(Under the lock) start draining the turn (how: graceful | now). An owner "right away"
        arriving during a graceful drain only switches it to now. `extra`: more about why, kept with the
        drain (engine_gone). A turn that never started - nothing of its person's was admitted, so nothing
        of theirs is in ComfyUI - has nothing to drain: it is over at once (never "draining" in a view)."""
        now = self.now()
        if t.drain:
            if how == "now" and t.drain["how"] != "now":
                t.drain["how"] = "now"
                self._post(lambda: self._drain_run(card.id, t.id))
            # (A turn already ending for its own reasons - leave, done, time, idle, the owner's End turn -
            # stays that: only one bump kind becomes another. Whoever left or was done isn't brought
            # back first with minutes they never had coming.)
            if reason in BUMP_KINDS and t.drain["reason"] in BUMP_KINDS:
                t.drain["reason"] = reason
            t.drain.update(extra)
            self._bump()
            return
        self._contended_stop(t, now)
        if t.pause_since is not None:
            self._unpause_clock(t, now)
        t.drain = {"started": now, "how": how, "reason": reason, "step": "inflight", "run": None, "busy": False,
                   "again": False, "recheck": None, "stashed": 0, "dropped": 0, "lost": 0, "keep": True,
                   "finished_run": False}
        t.drain.update(extra)
        if t.started is None and t.inflight == 0 and not t.submitting:
            # ("It's your turn! Start within 2:00" is about a turn that is over now: it goes.)
            self._unnotice(t.person, ("your_turn", "resumed"), card.id)
            # (As the drain's last step would, now: the turn is over. Who goes next is looked at once the
            # caller is done - as after a drain -, so an owner action on every card holds them all first.)
            t.drain["step"] = "final"
            self._finish(card, t, now)
            self._post(self._pick_later)
            if card.port is not None:
                port = card.port
                self._post(lambda: self.eff.engine_changed(port))
            self._bump()
            return
        self._bump()
        self._post(lambda: self._drain_run(card.id, t.id))

    def _drain_keeps(self, reason) -> bool:
        """(Under the lock) does a turn ending for that reason keep its person's pictures still waiting (saved for
        their next turn)? Never after a Leave; a bump, a block, the card taken off or the computer unpaired always;
        otherwise as "Pictures still waiting when a turn ends" says."""
        return reason != "leave" and (self._s("leftovers") == "save"
                                      or reason in BUMP_KINDS + ("blocked", "off", "forget"))

    def _pick_later(self) -> None:
        """(Posted work) every card looks for its next person (a turn ended without a drain)."""
        with self.lock:
            if self.closed:
                return
            self._pick_all()                       # (a turn offered moves rev itself: _ready)
        self._flush()

    def _valid(self, card_id, turn_id):
        c = self.cards.get(card_id)
        t = c.turn if c else None
        return (c, t) if (t is not None and t.id == turn_id and t.drain is not None) else (c, None)

    def _drain_run(self, card_id, turn_id) -> None:
        with self.lock:
            c, t = self._valid(card_id, turn_id)
            if t is None:
                return
            t.drain["kick"] = False
            if t.drain["busy"]:
                t.drain["again"] = True
                return
            t.drain["busy"] = True
        try:
            for _ in range(12):
                if self._drain_step(card_id, turn_id) != "again":
                    break
        except Exception as e:  # noqa: BLE001
            self.eff.log(f"share: ending a turn failed: {e}")
        again = False
        with self.lock:
            c, t = self._valid(card_id, turn_id)
            if t is not None:
                t.drain["busy"] = False
                again, t.drain["again"] = t.drain["again"], False
        self._flush()
        # (While a step ran, the clock left this drain's events alone: it looks at them again now.)
        self._wake()
        if again:
            self._drain_run(card_id, turn_id)

    def _drain_step(self, card_id, turn_id) -> str:
        with self.lock:
            c, t = self._valid(card_id, turn_id)
            if t is None:
                return "done"
            d, now, port, person = t.drain, self.now(), c.port, t.person
            if d["step"] == "inflight":
                if t.inflight > 0 and now < d["started"] + INFLIGHT_WAIT_S:
                    return "wait"                  # submits admitted just before land first
                d["step"] = "snapshot"
            step = d["step"]
        if step == "snapshot":
            q = self.eff.queue(port) if port is not None else ([], [])
            run_items, pend_items = q if q is not None else ([], [])
            mine = [it for it in pend_items if _tag(it) == person]
            run = next((it for it in run_items if _tag(it) == person), None)
            with self.lock:
                c, t = self._valid(card_id, turn_id)
                if t is None:
                    return "done"
                d = t.drain
                keep = self._drain_keeps(d["reason"])
                d["keep"] = keep
                if keep:
                    d["stashed"] += self._stash(person, card_id, mine, False, self.now(), drain=d)
                else:
                    d["dropped"] += len(mine)
            if mine and port is not None:
                self.eff.delete(port, [str(it[1]) for it in mine])
            with self.lock:
                c, t = self._valid(card_id, turn_id)
                if t is None:
                    return "done"
                t.drain["run"] = run
                t.drain["step"] = "running" if run else "final"
                self._bump()
            return "again"
        if step == "running":
            with self.lock:
                c, t = self._valid(card_id, turn_id)
                if t is None:
                    return "done"
                d, now = t.drain, self.now()
                run_id = str(d["run"][1])
                limit = d["started"] + self._s("finish_max_minutes") * MINUTE
                graceful = d["how"] == "graceful" and now < limit
                watched = c.watch
                seen_running = any(i == run_id for i, _tg in c.jobs["running"])
                seen_pending = any(i == run_id for i, _tg in c.jobs["pending"])
            if graceful:
                if watched and (seen_running or seen_pending):
                    return "wait"                  # the watcher wakes us when it ends
                # (no watcher - or its last look predates this picture: one look at the queue)
                q = self.eff.queue(port) if port is not None else None
                still = q is not None and any(str(it[1]) == run_id for it in q[0] + q[1])
                if still:
                    with self.lock:
                        c, t = self._valid(card_id, turn_id)
                        if t is not None:
                            t.drain["recheck"] = None if c.watch else self.now() + DRAIN_RECHECK_S
                    return "wait"
                with self.lock:
                    c, t = self._valid(card_id, turn_id)
                    if t is None:
                        return "done"
                    # (gone from the queue because its engine went away isn't "finished")
                    t.drain["finished_run"] = not t.drain.get("engine_lost")
                    t.drain["step"] = "final"
                return "again"
            q = self.eff.queue(port) if port is not None else None
            run_now = next((it for it in (q[0] if q else []) if str(it[1]) == run_id), None)
            if run_now is not None:
                with self.lock:
                    c, t = self._valid(card_id, turn_id)
                    if t is None:
                        return "done"
                    # (Stopped: saved for their next turn - unless they left the line, or it was saved
                    # already as its engine went away.)
                    if t.drain["reason"] != "leave" and not t.drain.get("run_saved"):
                        t.drain["stashed"] += self._stash(person, card_id, [run_now], True, self.now(), drain=t.drain)
                self.eff.interrupt(port, run_id)
            with self.lock:
                c, t = self._valid(card_id, turn_id)
                if t is None:
                    return "done"
                t.drain["finished_run"] = run_now is None and not t.drain.get("engine_lost")
                t.drain["step"] = "final"
            return "again"
        # final
        with self.lock:
            c, t = self._valid(card_id, turn_id)
            if t is None:
                return "done"
            keep = t.drain.get("keep", True) and t.drain["reason"] != "leave"
            self._finish(c, t, self.now())
        if port is not None:
            q2 = self.eff.queue(port)
            strays = [it for it in (q2[1] if q2 else []) if _tag(it) == person]
            if strays:
                if keep:
                    with self.lock:
                        self._stash(person, card_id, strays, False, self.now())
                        self._bump()
                self.eff.delete(port, [str(it[1]) for it in strays])
        with self.lock:
            self._pick_all()                       # (one card each: the person may take another card now)
            self._bump()
        if port is not None:
            self.eff.engine_changed(port)
        return "done"

    def _finish(self, card, t, now) -> None:
        """(Under the lock) the turn is over: the card is free (or the owner's), the person's ticket
        goes where the reason says, and they are told."""
        d = t.drain
        reason, person = d["reason"], t.person
        card.turn = None
        self._unnotice(person, ("engine_restarting",), card.id)     # ("... starting fresh" is about a turn that's over)
        tk = self.tickets.get(t.ticket)
        self._contended_stop(t, now)
        if t.contended_s >= MINUTE:
            card.typical_turn = (card.typical_turn + [t.contended_s])[-JOB_TIMES_KEEP:]
        saved_n = len(self.saved.get((person, card.id), []))
        name = card.name
        lost = d.get("lost") or 0
        lost_txt = (f" {_plural(lost, 'waiting picture')} couldn't be kept ({SAVED_PER_CARD} saved pictures is the "
                    "most per card), so " + ("it was" if lost == 1 else "they were") + " cancelled.") if lost else ""
        if d.get("run_saved"):                     # (the engine went while their last picture was running)
            lost_txt = " The picture that was running stopped with the picture engine; it's saved." + lost_txt
        if reason in ("bumped", "gaming", "given", "error") and tk is not None:
            if t.started is not None:
                dl = self._deadline(t, now)
                rem = (dl - d["started"]) if dl is not None else (t.length - (d["started"] - t.started - t.paused_s))
            else:
                rem = t.length
            tk.state, tk.bumped_at = "waiting", now
            tk.saved_minutes = _mins(max(MINUTE, rem))
            tk.skipped = False
            mins = _plural(tk.saved_minutes, 'minute')
            # (The owner's Give turn: whom he gave it to goes first, then this hand-back - behind any older one, as the
            # line will show it. Any other bump: first when it's back - or behind an older hand-back.)
            given = reason == "given" and card.give_to is not None and card.give_to != person
            order = [x for x in self.line_order(card.id, now) if not (given and x.person == card.give_to)]
            pos = order.index(tk) + 1 if tk in order else 1
            if given:
                where = "You're next after them" if pos <= 1 else f"You're {ordinal(pos)} in line after them"
            else:
                where = "You're first when it's back" if pos <= 1 else f"You're {ordinal(pos)} in line when it's back"
            owed = f"{where}, with {mins} still yours.{lost_txt}"
            if given:
                who = self._name(card.give_to) if self._s("show_names") == "names" else "someone else"
                self._notice(person, "bumped", card.id, f"The owner gave the {name} to {who}, so your turn is paused. "
                             + owed, by="owner", saved_minutes=tk.saved_minutes, saved=saved_n)
            elif reason != "error":                # (a card problem was told as it happened: card_problem)
                self._notice(person, "bumped", card.id, f"The owner needed the {name}, so your turn is paused. "
                             + owed, by="owner", saved_minutes=tk.saved_minutes, saved=saved_n)
            elif d.get("engine_gone"):             # (its engine went away mid-turn, 8.13)
                first = (f"The owner stopped the {name}'s picture engine, so your turn is paused. "
                         if d["engine_gone"] == "owner" else
                         f"The {name}'s picture engine stopped during your turn, so your turn is paused. ")
                self._notice(person, "bumped", card.id, first + owed, by=d["engine_gone"],
                             saved_minutes=tk.saved_minutes, saved=saved_n)
        elif reason == "blocked" and tk is not None:
            tk.state = "waiting"
        else:
            if tk is not None:
                self.tickets.pop(tk.id, None)
            # (Back in line by themselves with saved pictures - not when their place was taken away: the
            # owner's Remove takes the ticket before the turn has finished draining; nor when the owner ended
            # their turn - End turn ends it: their saved pictures are kept for whenever they get back in line.)
            requeue = saved_n and tk is not None and reason not in ("leave", "off", "forget", "owner")
            if requeue:
                nt = self._new_ticket(person, card.id, tk.app if tk else None, now)
                nt.last_seen = self.contact.get(person, now)
            # ("... and Bob has the card now": only someone the card can go to next - _contenders.)
            cont = self._contenders(card, person, now)
            nxt = [x for x in self.line_order(card.id, now) if x in cont]
            other = self._name(nxt[0].person) if nxt else None
            saved_txt = (f" {_plural(saved_n, 'saved picture')} will run first thing next turn." if saved_n else "")
            last = " Your last picture finished." if d.get("finished_run") else ""
            if reason == "time":
                text = (f"Your turn is over and {other} has the card now." if other else
                        f"Your turn on the {name} is over.") + last + saved_txt
            elif reason == "idle":
                text = (f"You hadn't run anything for {_plural(self._s('idle_minutes'), 'minute')} and someone was "
                        f"waiting, so the card went to {other or 'the next person'}. Get back in line any time.")
            elif reason == "done":
                text = f"You're done on the {name}." + saved_txt
            elif reason == "left":
                text = f"Your turn on the {name} ended because this computer stopped using it." + saved_txt
            elif reason == "owner":
                text = f"The owner ended your turn on the {name}." + (
                    (f" Your {_plural(saved_n, 'saved picture')} {'is' if saved_n == 1 else 'are'} kept for your next "
                     "turn — get back in line any time.") if saved_n else "")
            elif reason == "off":
                text = f"The {name} isn't shared any more, so your turn ended."
            else:
                text = f"Your turn on the {name} is over." + saved_txt
            if reason not in ("leave", "forget"):
                self._notice(person, "turn_ended", card.id, text + lost_txt, why=reason, saved=saved_n)
            if reason == "owner" and tk is not None and not requeue:
                # (The owner's End turn - or his turning off their pictures: out of the line, and a fresh page
                # says why - you_left "ended"; their open page doesn't put them back in line by itself. The
                # owner's Remove took the place first - "removed" is its word, admin_action.)
                self.left[(person, card.id)] = (now, "ended")
        if card.hold and card.hold["kind"] == "gaming" and card.port is not None and not card.owner_up:
            # (Not the owner's own engine - his key or a "counts as me" computer started or adopted it during
            # the drain: it's his card.)
            port = card.port
            card.released_port = port
            self._post(lambda: self.eff.release_engine(port))
        if card.lost_port is not None and card.lost_port == card.port:
            # (The drain has saved their pictures by now. Also when Check again cleared the card's problem
            # before the drain ended: that process lost its card all the same.)
            self._release_offline(card)
        if card.hold and card.hold["kind"] == "presence" and not self._owner_present(card) \
                and card.presence_gone is None:
            card.presence_gone = now
        self._arm(card, now)
        self._bump()

    def _missed(self, card, t, now) -> None:
        """(Under the lock) the show-up time ran out (2.3): moved back one place once, else out."""
        card.turn = None
        self._unnotice(t.person, ("your_turn", "resumed"), card.id)      # ("Start within 2:00" is over)
        tk = self.tickets.get(t.ticket)
        if tk is not None:
            if tk.missed == 0 and self._s("missed") == "back_one":
                tk.missed = 1
                # (Minutes owed after a bump stay theirs through this first miss - "with 18 minutes still
                # yours" is kept -; only the hand-back's place at the very front goes: one place back.)
                tk.state, tk.bumped_at = "waiting", None
                rest = [x for x in self.line_order(card.id, now) if x is not tk]
                # (Only someone who can be offered the card now - waiting, not parked, allowed to use it -
                # makes moving back one place mean anything: they go next. With nobody like that - an empty
                # line, or only people away, blocked or not allowed -, offering it again at once would only be
                # missed again. The place is then kept until that computer comes back - its door, a join, a
                # start - or someone joins.)
                can = [x for x in rest if x.state == "waiting" and not x.parked
                       and self._eligible(x.person, card.id, now)]
                if can:
                    # (one place back: right behind the first of them, in the line's full order)
                    i = rest.index(can[0])
                    after = rest[i + 1].order if i + 1 < len(rest) and rest[i + 1].order > can[0].order \
                        else can[0].order + 1.0
                    tk.order = (can[0].order + after) / 2.0
                else:
                    tk.parked = True
                self._notice(tk.person, "missed", card.id, "You missed your turn, so you've moved back one place."
                             if can else "You missed your turn. Your place is kept for when you're back.",
                             saved_minutes=tk.saved_minutes)
            else:
                self._remove(tk, f"You missed your turn on the {card.name}, so you've left the line.", kind="missed")
        self._bump()
        self._pick_all()                           # (one card each: they may take another card now)
        self._arm(card, now)
        self._recheck(card)

    # ------------------------------------------------------------------ the watcher's view (4.5)
    def watch_state(self, port, alive: bool) -> None:
        with self.lock:
            for c in self.cards.values():
                if c.port == port:
                    c.watch = alive
                    if c.turn and c.turn.drain:
                        tid = c.turn.id
                        cid = c.id
                        self._post(lambda: self._drain_run(cid, tid))
            self._bump()
        self._flush()

    def queue_seen(self, port, running: list, pending: list) -> list:
        """One GET /queue after a status broadcast: jobs started / ended, the owner's pictures (they pause
        the holder's clock and count as the owner's presence), drains waiting on a picture. The prompt ids
        that have left the queue since the last look (finished, failed or taken out), oldest first - while
        the card has a turn or a line (engine_error: whether one failed on a card that dropped) -, else []."""
        gone_ids = []
        with self.lock:
            now = self.now()
            card = next((c for c in self.cards.values() if c.port == port), None)
            if card is None:
                return []
            run = [(str(it[1]), _tag(it)) for it in running if isinstance(it, (list, tuple)) and len(it) > 1]
            pend = [(str(it[1]), _tag(it)) for it in pending if isinstance(it, (list, tuple)) and len(it) > 1]
            prev = card.jobs["running"] + card.jobs["pending"]
            same = run == card.jobs["running"] and pend == card.jobs["pending"]
            before = {i for i, _ in card.jobs["running"]}
            now_ids = {i for i, _ in run}
            for i, _tg in run:
                if i not in before:
                    card.started_at[i] = now
            ended = before - now_ids - {i for i, _ in pend}
            gone = {i for i, _ in prev} - now_ids - {i for i, _ in pend}
            ended_tags = {tg for i, tg in prev if i in gone}
            for i in ended:
                st = card.started_at.pop(i, None)
                if st is not None:
                    card.job_times = (card.job_times + [now - st])[-JOB_TIMES_KEEP:]
            card.jobs = {"running": run, "pending": pend}
            owner = any(tg is None or self._like_owner(tg) for _i, tg in run)
            was = card.owner_running
            card.owner_running = owner
            t = card.turn
            if t is not None and t.started is not None and not t.drain:
                if owner and t.pause_since is None:
                    t.pause_since = now
                elif not owner and t.pause_since is not None:
                    self._unpause_clock(t, now)
                mine_ended = t.person in ended_tags and not any(tg == t.person for _i, tg in run + pend)
                if mine_ended:
                    # (Idle counts from their last picture finishing, not from its submit: a batch that ran
                    # longer than the idle time isn't "hadn't run anything".)
                    t.last_done = now
                    t.end_unseen = False
                if mine_ended and self._s("idle_minutes"):
                    t.idle_next = now + self._s("idle_minutes") * MINUTE
                if mine_ended and self.conns.get((t.person, card.id), 0) == 0:
                    t.absent_next = now           # (its last picture ended with no window open: look now)
            if t is not None and t.drain and t.drain["step"] == "running":
                run_id = str(t.drain["run"][1]) if t.drain["run"] else None
                if run_id and run_id not in now_ids and run_id not in {i for i, _ in pend}:
                    cid, tid = card.id, t.id
                    self._post(lambda: self._drain_run(cid, tid))
            if owner != was:
                self._presence_changed(card, now)
            if not same or owner != was:
                self._bump()                       # (a status broadcast that changed nothing wakes nobody)
            else:
                self.wake()
            if gone and self.turns and card.error is None and self._has_line(card.id):
                gone_ids = [i for i, _tg in prev if i in gone]
        self._flush()
        return gone_ids

    def engine_error(self, port, text, prompt_id=None) -> bool:
        """A picture on that engine failed (ComfyUI's execution_error - its exception type and message, as
        the watcher hears it or the history of a picture that left the queue shows it). One naming CUDA or
        the device (DEVICE_ERROR: a USB4 eGPU that dropped while ComfyUI stayed up) has the cards read again
        once - a forced read, at most every DEVICE_LOOK_S per card, never a periodic one -, so a card that
        has gone goes to "error" and a turn on it ends with its time owed (8.12), instead of every picture
        failing for the rest of the turn. A picture that ran out of the card's memory (OUT_OF_MEMORY - "CUDA out
        of memory") is never one: the card is there, the workflow is too big for it. True when the cards were
        read. When that read found the card there (an eGPU blip that was back before the read, its ComfyUI
        broken all the same - every picture fails), a second such failure on the same engine within
        DEVICE_BLIP_S while a guest's turn is on it gives that engine back (_blip_release): the door kept for the
        turn and the line's restart (8.13) start a fresh one for the same turn, its clock paused meanwhile.
        `prompt_id`: the failed picture's (the same failure heard twice - the watcher's socket and the history
        look - counts once). Only a failure naming a broken engine (ENGINE_BROKEN: a CUDA error, cuDNN / cuBLAS internal
        failures, NVML, a device lost) counts toward that give-back - not a CUDA error that leaves the engine working
        (CUDA_NOT_STICKY: "no kernel image is available", an invalid configuration argument...), which reads the cards
        but never counts; a workflow's own device mismatch (WORKFLOW_DEVICE: "Expected all tensors to be on the same
        device", a generator for another device, "Input type ... and weight type ... should be the same") is the
        workflow, never a card read nor counted. A broken failure less than DEVICE_LOOK_S after a read that found the
        card there (whatever failure read it) counts as the first of a pair."""
        if (not isinstance(text, str) or not DEVICE_ERROR.search(text) or OUT_OF_MEMORY.search(text)
                or WORKFLOW_DEVICE.search(text)):
            return False
        # (a non-sticky CUDA error - the workflow's, a node's - still reads the cards, but never counts: CUDA_NOT_STICKY)
        broken = bool(ENGINE_BROKEN.search(text)) and not CUDA_NOT_STICKY.search(text)
        pid = str(prompt_id) if prompt_id is not None else None
        with self.lock:
            card = next((c for c in self.cards.values() if c.port is not None and c.port == port), None)
            if card is None or not self.turns or card.error is not None:
                return False
            now = self.now()
            # (failures on this engine after a read that found the card there, not long ago: (time, prompt id))
            recent = [x for x in card.dev_errors if 0 <= now - x[0] < DEVICE_BLIP_S]
            card.dev_errors = recent
            if pid is not None and any(p == pid for _t, p in recent):
                return False                       # (that picture's failure was counted already)
            last = self.device_looks.get(card.id)
            look = last is None or not 0 <= now - last < DEVICE_LOOK_S
            if look:
                self.device_looks[card.id] = now
            elif not broken:
                return False
            elif not recent:
                # (A read less than DEVICE_LOOK_S ago - maybe for another failure, a workflow's - found the card there:
                # this broken failure is the first of a pair, as if it had read the cards itself. The real blip's
                # give-back then comes at the next one, not a minute later.)
                if card.error is None and not self.closed:
                    card.dev_errors = [(now, pid)]
                return False
        if look:
            self.eff.log(f"share: a picture on the {card.name} failed with a card error ({_clean(text, 160)}); "
                         "reading the cards again")
            self.ensure_cards(force=True)
        with self.lock:
            if card.error is None and card.port == port and self.turns and not self.closed and broken:
                if recent:
                    # (Again, and the card is there: this ComfyUI is broken, not the card gone - a fresh one.)
                    self._blip_release(card, self.now())
                    self._bump()
                else:
                    # (the card is there: an eGPU blip that was over by the read, or a broken ComfyUI)
                    card.dev_errors = [(self.now(), pid)]
        self._flush()
        return look

    def _blip_release(self, card, now) -> None:
        """(Under the lock) pictures on the card's engine keep failing with a CUDA / device error though the card
        reads present (an eGPU blip that was back before the read): during a guest's turn - not one ending -, that
        engine is given back once (its person's pictures still waiting in it saved first, to run on the fresh one).
        Its door is kept for the turn, so the line starts a fresh ComfyUI for the same turn, the clock paused
        meanwhile (engine_down / _want_engine "restart", 8.13). The owner's own pictures, or no turn: nothing."""
        t, port = card.turn, card.port
        if (t is None or t.drain or self._like_owner(t.person) or port is None or card.blip_port == port
                or card.released_port == port or not self.turns or self.closed):
            return
        card.blip_port = port
        card.dev_errors = []
        cid, tid, person, name = card.id, t.id, t.person, card.name

        def release():
            try:
                q = self.eff.queue(port)
                pend = [it for it in (q[1] if q else []) if _tag(it) == person]
                # (Theirs that ComfyUI has already started - it takes the next one at once - dies with the engine: it is
                # saved too, as a fresh picture, and stopped, so it runs on the fresh one.)
                run = [it for it in (q[0] if q else []) if _tag(it) == person]
                with self.lock:
                    c = self.cards.get(cid)
                    if c is not None and c.turn is not None and c.turn.id == tid and (pend or run):
                        now = self.now()
                        # (Past SAVED_PER_CARD the running one - ComfyUI's next, the oldest - is kept first, then the
                        # waiting ones in order; one already saved isn't counted twice. She hears how many couldn't be
                        # kept: they are cancelled with the engine.)
                        have = self.saved.get((person, cid), [])
                        ids = {s["prompt_id"] for s in have}
                        new = [it for it in pend if str(it[1]) not in ids]
                        room = max(0, SAVED_PER_CARD - len(have))
                        keep = new[:max(0, room - len(run))]
                        kept = self._stash(person, cid, keep, False, now)
                        kept += self._stash(person, cid, run, True, now)     # (inserted first: runs first)
                        lost = len(new) + len(run) - kept
                        if lost > 0:
                            self._notice(person, "saved_failed", cid, f"The {name}'s picture engine is starting fresh: "
                                         f"{_plural(lost, 'picture')} of yours couldn't be kept ({SAVED_PER_CARD} saved "
                                         "pictures is the most per card), so " + ("it was" if lost == 1 else
                                                                                  "they were") + " cancelled.",
                                         reason="limit", lost=lost)
                        self._bump()
                    else:
                        pend, run = [], []
                if pend:
                    self.eff.delete(port, [str(it[1]) for it in pend])
                for it in run:
                    self.eff.interrupt(port, str(it[1]))
            except Exception as e:  # noqa: BLE001 - the give-back still goes
                self.eff.log(f"share: saving pictures before a fresh picture engine failed: {e}")
            self.eff.log(f"share: pictures on the {name} keep failing with a card error though the card is there; "
                         f"giving its picture engine (port {port}) back so a fresh one starts")
            self.eff.release_engine(port)
        self._post(release)

    def engine_kept_by_owner(self, port, reason="offline", pid=None) -> None:
        """(host.py, giving back an engine that lost its card - `reason` "offline" - or kept failing with a card error -
        "blip": its one look at the agent's engines, before the door closes and after) the owner's own ComfyUI window
        still holds it, so the agent keeps that process: any start for the card would only adopt it again. Until it has
        gone (owner_kept_gone) the card reads "error" (his why: close that window), no turn is offered on it, no start
        adopts it, and a guest's turn still on it ends now with its time owed (a blip: the fresh ComfyUI the line would
        start can't come while his window holds the broken one). He is told to close it - owner notice
        "offline_window", once per engine; withdrawn as that process goes. `pid`: that process's (host.py's later look
        tells it from another engine given the same port), or None."""
        with self.lock:
            c = next((c for c in self.cards.values() if c.port == port), None) or next(
                (c for c in self.cards.values() if c.port is None and c.last_port == port), None)
            if c is None or not self.turns:
                return
            if c.owner_kept == port:
                if pid is not None and c.owner_kept_pid is None:
                    c.owner_kept_pid = pid
                return                             # (told already: the look after the give-back finds it again)
            c.owner_kept, c.owner_kept_why, c.owner_kept_pid = port, reason, pid
            t = c.turn
            if t is not None and not t.drain and not self._like_owner(t.person) and not self.closed:
                self._engine_gone(c, t, "crash")
            if reason != "blip":
                text = (f"The {c.name} went offline while your own ComfyUI window had it open. Close that window so "
                        "the next turn starts a fresh ComfyUI.")
            else:
                text = (f"Pictures on the {c.name} kept failing with a card error while your own ComfyUI window had it "
                        "open. Close that window so the next turn starts a fresh ComfyUI.")
            self._notice(OWNER_ID, "offline_window", c.id, text, port=port, reason=reason)
            self._bump()
        self._flush()

    def _owner_kept_clear(self, card) -> None:
        """(Under the lock) the broken process the owner's window held has gone: the card can be used again, and his
        "close that window" notice is withdrawn."""
        card.owner_kept = card.owner_kept_why = card.owner_kept_pid = None
        self._unnotice(OWNER_ID, ("offline_window",), card.id)
        self._bump()

    def owner_kept_ports(self) -> dict:
        """(host.py's look at the agent's engines) {port: pid or None} of the broken processes the owner's windows hold
        (engine_kept_by_owner)."""
        with self.lock:
            return {c.owner_kept: c.owner_kept_pid for c in self.cards.values() if c.owner_kept is not None}

    def owner_kept_gone(self, port) -> None:
        """(host.py) that broken process has gone - his window let go of it, and it was stopped or ended: the card is
        shared again (whoever is next gets a fresh ComfyUI through its kept door)."""
        with self.lock:
            for c in self.cards.values():
                if c.owner_kept is not None and c.owner_kept == port:
                    self._owner_kept_clear(c)
                    if c.turn is None:
                        self._pick(c)
        self._flush()

    def release_reason(self, port) -> str:
        """Why the line asks for that engine to be given back (Effects.release_engine), for the host's log: "offline"
        (its card went offline), "blip" (pictures on it kept failing with a card error though the card is there)
        or "gaming"."""
        with self.lock:
            for c in self.cards.values():
                if c.port == port:
                    if (c.error is not None and c.error_kind == "offline") or c.lost_port == port:
                        return "offline"
                    if c.blip_port == port:
                        return "blip"
            return "gaming"

    # ------------------------------------------------------------------ the owner (4.8)
    def _owner_present(self, card) -> bool:
        if card.lease_presence or card.owner_running:
            return True
        return any(n and cid == card.id and self._p(p).get("counts_as_me") for (p, cid), n in self.ws.items())

    def _presence_changed(self, card, now) -> None:
        """(Under the lock) the owner's presence on the card appeared or ended: owner_take decides."""
        present = self._owner_present(card)
        h = card.hold
        if present:
            card.presence_gone = None
            if h is not None:
                h["seen"] = True
            policy = self._s("owner_take")
            if policy in ("after_job", "now") and h is None:
                card.hold = {"kind": "presence", "since": round(now, 1), "until": None,
                             "how": "graceful" if policy == "after_job" else "now", "seen": True}
                t = card.turn
                if t is not None and not self._like_owner(t.person):
                    self._end(card, t, "bumped", card.hold["how"])
                self._bump()
        elif h is not None and h["kind"] == "presence" and card.presence_gone is None:
            card.presence_gone = now
            self._bump()

    def lease_presence(self, devices) -> None:
        """The owner's own leases (a Suite window, Bootleg Claude) on image engines, by device, as
        the agent's `engines` list shows them (after a poke)."""
        devices = set(devices or ())
        with self.lock:
            now = self.now()
            changed = False
            for c in self.cards.values():
                was = c.lease_presence
                c.lease_presence = c.id in devices
                if was != c.lease_presence:
                    changed = True
                    self._presence_changed(c, now)
            if changed:
                self._bump()                       # (the owner's view: owner_window - an open admin page asks)
        self._flush()

    def poke(self, body: dict, out: dict | None = None) -> str | None:
        """The agent's note after another program's lease change (4.9): presence on that card now,
        and a short note for the owner's new window. change "stopped": the owner's forced stop of that
        engine (the AI Suite's Stop) - the line doesn't start it again by itself; "swept": an engine
        nobody held any more was stopped by the agent's sweep - not the owner's Stop: a turn that needs
        it gets it started again, as after a crash (the look at the agent's engines that follows the poke
        closes its door: engine_down). `out` (a dict): "card" - the card the poke was taken for, or None
        (host.py then looks for a "stopped" one in the agent's port map: a card that also runs chat, whose
        picture engine is still starting with no port here yet - owner_stopped)."""
        port, change = body.get("port"), body.get("change")
        note = None
        with self.lock:
            now = self.now()
            # (By the engine's port: the owner's window on the very ComfyUI this host shares. A chat
            # engine's lease on the same card - Bootleg Claude - isn't a picture window; the look at
            # the agent's engines that follows sorts every card out by kind.)
            card = next((c for c in self.cards.values() if c.port is not None and c.port == port), None) \
                if isinstance(port, int) and not isinstance(port, bool) else None
            if change == "stopped":
                if card is None and isinstance(port, int) and not isinstance(port, bool):
                    # (A holder's request may have found the engine gone first - engine_down cleared the port
                    # and asked for a restart, as for a crash: the card whose engine that port was, by its
                    # device. Not just any engine on that device - Bootleg Claude's chat engine shares it.
                    # An engine still starting for a turn on a card that never had one here yet: by the
                    # device alone, on a picture-only card - no chat engine there to mistake it for.)
                    dev = body.get("device")
                    card = next((c for c in self.cards.values() if c.port is None and c.last_port == port
                                 and (not isinstance(dev, str) or dev == c.id)), None)
                    if card is None and isinstance(dev, str):
                        c = self.cards.get(dev)
                        # (... or whose own start answered a failure just now - the Stop ended it before this
                        # poke came: start_end, a few seconds)
                        se = c.start_end if c is not None else None
                        if (c is not None and c.port is None and c.last_port is None and "chat" not in c.services
                                and c.turn is not None and not c.turn.drain
                                and (self._starting(c.turn, now)
                                     or (se is not None and se[0] == c.turn.id and c.turn.started is None
                                         and 0 <= now - se[1] < STOP_POKE_LATE_S))):
                            card = c
                if card is not None:
                    # (A forced stop on this computer - the owner's "Stop" in the AI Suite: the line doesn't
                    # start that engine again by itself, docs 8.13 is for crashes.)
                    card.no_restart, card.no_restart_at = True, now
                    t = card.turn
                    if card.port is None and t is not None and not t.drain and not self._like_owner(t.person) \
                            and self.turns and not self.closed and (t.restarting or t.started is None):
                        # (taken for a crash a moment ago: it is the owner's stop - the turn ends with its time
                        # owed and the card is his until Give it back)
                        self._engine_gone(card, t, "owner")
                    elif card.port is None and t is not None and t.drain and not self._like_owner(t.person) \
                            and self.turns and not self.closed:
                        # (a turn draining whose door has already closed - the engine's going was taken for a
                        # crash: as _drain_engine_lost would have, had it known - the card is his)
                        self._owner_stop_hold(card, now, t.person)
            if card is not None and change == "added":
                was = card.lease_presence
                card.lease_presence = True
                if not was:
                    self._presence_changed(card, now)
                    self._bump()                   # (the owner's view: owner_window)
                t = card.turn
                if t is not None and not self._like_owner(t.person):
                    who = self._name(t.person)
                    policy = self._s("owner_take")
                    if policy == "first":
                        note = f"{who} has the {card.name}; your pictures go first."
                    elif policy == "after_job":
                        note = f"{who}'s picture finishes first, then the {card.name} is yours."
                    else:
                        note = f"{who}'s picture was stopped and saved for them; the {card.name} is yours."
            if isinstance(out, dict):
                out["card"] = card.id if card is not None else None
        self._flush()
        return note

    def owner_action(self, body) -> tuple:
        """POST /v1/share/owner (the owner, on the host computer): use_now | gaming | give_back | pause |
        resume, for one card or "all"."""
        if not isinstance(body, dict):
            return 400, {"error": 'Send {"card": "<id>" | "all", "action": "use_now" | "gaming" | "give_back" | '
                                  '"pause" | "resume"}.'}
        action, target = body.get("action"), body.get("card", "all")
        how = body.get("how") or "after_job"
        until = body.get("until") or "manual"
        if action not in ("use_now", "gaming", "give_back", "pause", "resume"):
            return 400, {"error": "Unknown action. Use use_now, gaming, give_back, pause or resume."}
        if how not in ("after_job", "now"):
            return 400, {"error": 'how must be "after_job" or "now".'}
        if until not in ("manual", "apps_closed", "minutes"):
            return 400, {"error": 'until must be "manual", "apps_closed" or "minutes".'}
        minutes = body.get("minutes")
        if until == "minutes":
            if isinstance(minutes, bool) or not isinstance(minutes, (int, float)) or not 1 <= minutes <= 24 * 60:
                return 400, {"error": "minutes must be from 1 to 1440."}
        self.ensure_cards()
        affected, ports = [], []
        with self.lock:
            now = self.now()
            if target == "all":
                cards = [c for c in self.cards.values() if c.listed]
            else:
                c = self.cards.get(target)
                if c is None or not c.listed:
                    return 404, {"error": "That card isn't shared on this host."}
                cards = [c]
            until_t = (now + float(minutes) * MINUTE) if until == "minutes" else None
            if action in ("pause", "resume"):
                self._pause(None if target == "all" else cards[0], action == "pause", until_t, now)
                self._save_settings()
                st = cards[0].id if cards else None
                return 200, {"ok": True, "state": self._state(cards[0], now) if cards else "paused",
                             "paused": self.paused_all is not None or (bool(cards) and cards[0].paused is not None),
                             "card": st}
            for c in cards:
                t = c.turn
                if action == "give_back":
                    # (Given back to sharing: an engine the owner stopped himself - "Stop", or "Close it" during
                    # Gaming - may be started for the next turn again, as after a crash.)
                    c.no_restart, c.no_restart_at = False, None
                    if c.hold is not None:
                        c.hold = None
                        c.presence_gone = None
                        c.owner_up = False         # (his engine is the line's again: a later Gaming gives it back)
                        self._drop_hold_notices(c)     # (his Stop's "stop_hold", "has waited": over)
                        self._pick(c)
                    continue
                kind = "use_now" if action == "use_now" else "gaming"
                if action == "gaming":
                    g = self._s("game_action")
                    d_how = "now" if g == "stop_now" else "graceful"
                else:
                    d_how = "now" if how == "now" else "graceful"
                if c.hold is not None:
                    self._drop_hold_notices(c)     # (a new hold in place of the old one: its notices were about that)
                c.hold = {"kind": kind, "since": round(now, 1), "until": until_t, "how": d_how,
                          "seen": self._owner_present(c), "noticed": False}
                c.give_to = None
                if t is not None and not self._like_owner(t.person):
                    rem = self._deadline(t, now)
                    rem_min = _mins((rem - now) if rem is not None else (t.length - ((now - t.started - t.paused_s)
                                                                                     if t.started else 0)))
                    self._end(c, t, "gaming" if kind == "gaming" else "bumped", d_how)
                    if t.drain["reason"] not in BUMP_KINDS:
                        what = "their turn was already ending"       # (leave, done, time...: not bumped)
                    elif t.started is None:
                        what = "kept their place"                    # (their turn hadn't started: nothing used)
                    else:
                        what = f"bumped, {rem_min} min saved"
                    affected.append({"name": self._name(t.person), "what": what})
                    if d_how == "graceful" and c.port is not None:
                        ports.append((c, t.person))
                elif kind == "gaming" and c.port is not None:
                    port = c.port
                    self._post(lambda p=port: self.eff.release_engine(p))
            self._save_settings()                  # (the holds outlive a crash during a long game: share.json)
            self._bump()
            state = self._state(cards[0], now) if cards else None
        self._flush()
        waiting_for = None
        for c, person in ports:
            q = self.eff.queue(c.port) if c.port is not None else None
            if q and any(_tag(it) == person for it in q[0]):
                waiting_for = f"{self._name(person)}'s picture"
                with self.lock:
                    xs = sorted(c.job_times)
                if xs:
                    waiting_for += f" (about {max(5, int(xs[len(xs) // 2]))} s)"
                break
        if action == "give_back":
            with self.lock:
                state = self._state(cards[0], self.now()) if cards else None
        return 200, {"ok": True, "state": state, "waiting_for": waiting_for, "affected": affected}

    def _pause(self, card, on: bool, until_t, now, explicit: bool = True) -> None:
        """(Under the lock) pause / resume one card (or all, card None): nobody new starts, current turns
        finish normally. The owner's own Resume of everything also lifts each card's pause; a timed pause
        of everything running out (`explicit` False) leaves those alone."""
        if card is None:
            targets = [c for c in self.cards.values() if c.listed]
            self.paused_all = {"since": round(now, 1), "until": until_t} if on else None
            if not on:
                if explicit:
                    for c in targets:
                        c.paused = None
                targets = [c for c in targets if not self._paused(c)]     # (the ones that really resume)
        else:
            targets = [card]
            card.paused = {"since": round(now, 1), "until": until_t} if on else None
            if not on and self._paused(card):
                targets = []                       # (everything is still paused: nothing resumes)
        # (Not whoever "Who can use my cards" keeps out meanwhile - Only my VIPs: they were told that, and
        # a resume doesn't make the card theirs; _access_notices tells them when it does. Nor the person whose
        # turn is running or offered on it: a pause lets it finish normally - nothing to tell them.)
        people = {t.person: t.card for t in self.tickets.values() if t.card in {c.id for c in targets}
                  and t.state not in ("active", "ready") and not self._access_kept(t.person)}
        for p, cid in people.items():
            if on:
                self._notice(p, "card_paused", cid, self._owner_pause_text(self.cards[cid]))
            else:
                self._notice(p, "card_resumed", cid, f"The {self._card_name(cid)} is shared again.")
        if not on:
            for c in targets:
                self._pick(c)
        for c in targets:
            self._arm(c, now)                      # (a paused card's turn isn't cut for someone who can't have it)
        self._bump()

    # ------------------------------------------------------------------ the owner's admin actions
    def admin_action(self, body) -> tuple:
        if not isinstance(body, dict):
            return 400, {"error": 'Send {"action": "end_turn" | "add_time" | "move" | "remove" | "give_turn", ...}.'}
        action = body.get("action")
        if action in ("allow", "allow_today", "not_now"):
            return 400, {"error": "\"Ask me first\" isn't available on this host yet."}
        if action in ("approve_booking", "decline_booking"):
            return 400, {"error": "Bookings aren't available on this host yet."}
        if action not in ("end_turn", "add_time", "move", "remove", "give_turn"):
            return 400, {"error": "Unknown action. Use end_turn, add_time, move, remove or give_turn."}
        with self.lock:
            now = self.now()
            tk = self.tickets.get(body.get("ticket")) if body.get("ticket") else None
            card = self.cards.get(body.get("card")) if body.get("card") else (self.cards.get(tk.card) if tk else None)
            if card is None:
                return 404, {"error": "That card isn't shared on this host."}
            t = card.turn
            if action == "end_turn":
                if t is None:
                    return 409, {"error": f"Nobody has a turn on the {card.name} right now."}
                how = "graceful" if self._s("finish") == "let_finish" else "now"
                self._end(card, t, "owner", how)
            elif action == "add_time":
                m = body.get("minutes", 10)
                if isinstance(m, bool) or not isinstance(m, (int, float)) or not 1 <= m <= 240:
                    return 400, {"error": "minutes must be from 1 to 240."}
                if t is None or t.drain:
                    return 409, {"error": f"Nobody has a turn on the {card.name} right now."}
                if t.deadline is not None:
                    t.deadline += float(m) * MINUTE
                else:
                    t.length += float(m) * MINUTE
                if t.deadline is not None and t.warned and self._deadline(t, now) - now > self._s("warn_minutes") * MINUTE:
                    t.warned = False
                self._notice(t.person, "time_added", card.id, f"The owner gave you {_plural(int(m), 'more minute')} "
                             f"on the {card.name}.")
            elif action in ("move", "remove", "give_turn"):
                if action == "give_turn" and tk is None and isinstance(body.get("person"), str):
                    tk = self._ticket_of(body["person"], card.id)
                    if tk is None and body["person"] in self._names():
                        tk = self._new_ticket(body["person"], card.id, None, now)
                if tk is None or tk.card != card.id:
                    return 404, {"error": "That place in line isn't there any more."}
                if action == "remove":
                    # (The place first: a turn that ends at once - one that hadn't started - must not put
                    # them back in line for their saved pictures.)
                    self._remove(tk, f"The owner took you out of the line for the {card.name}.")
                    if t is not None and t.ticket == tk.id:
                        if t.drain is not None and t.drain["reason"] in BUMP_KINDS:
                            # (Out of the line: not first when it's back - the owner ended their turn.)
                            t.drain["reason"] = "owner"
                        self._end(card, t, "owner", "graceful" if self._s("finish") == "let_finish" else "now")
                    self.left[(tk.person, card.id)] = (now, "removed")   # (their open page doesn't put them back)
                    self._pick_all()               # (one card each: nobody may wait behind someone any more)
                elif action == "move":
                    to = body.get("to")
                    if isinstance(to, bool) or not isinstance(to, int) or to < 1:
                        return 400, {"error": "to must be a place in line (1 = next)."}
                    if tk.state not in ("waiting", "away"):
                        return 409, {"error": "That person has the card now."}
                    # (A free card waiting for a place restored after a restart - or for whom his Give turn, read back,
                    # went to - holds it for them: that place is the card's holder in every view, not in the line, so
                    # "to" counts the line as shown (_shown_order) and the held place stays first, still waited for.
                    # Moving that place itself into the line lets go of it unless it stays 1st. Give turn now is the
                    # way past it.)
                    rw = self._restored_wait(card, now) if card.turn is None else None
                    held = rw if rw is not tk else None
                    order = [x for x in self.line_order(card.id, now) if x is not tk and x is not held]
                    order.insert(min(to, len(order) + 1) - 1, tk)
                    shown = order.index(tk) + 1
                    if held is not None:
                        order.insert(0, held)
                    base = min(x.order for x in order)
                    for i, x in enumerate(order):
                        x.order = base + i * 0.001
                        if not (x is rw and order[0] is rw):
                            x.bumped_at = None     # (the owner's order is the order: no hand-back goes first now)
                        x.yields.clear()           # (... nor a "let the next person go first")
                    self._notice(tk.person, "moved", card.id, f"The owner moved you to {ordinal(shown)} "
                                 f"in line for the {card.name}.")
                    if card.turn is None:
                        # (A free card: whoever is first in his order gets it now - a held place keeps waiting, _pick.)
                        self._pick(card)
                else:  # give_turn
                    if t is not None and t.person == tk.person:
                        return 409, {"error": "That person has the card now."}
                    card.give_to, card.give_wait = tk.person, False
                    if t is not None:
                        self._end(card, t, "given", "graceful")
                    elif card.hold is None:
                        self._pick(card)
            self._bump()
        self._flush()
        return 200, {"ok": True}

    # ------------------------------------------------------------------ the guests' actions
    @_flushing
    def join(self, person, card_id, kind="image", app=None) -> tuple:
        self.ensure_cards()
        with self.lock:
            now = self.now()
            self._seen(person, now)
            if person == OWNER_ID:
                return 400, {"error": "You're the owner: your pictures always go first, no line needed."}
            if card_id == "any":
                return 400, {"error": "Waiting for whichever card frees first isn't available on this host yet."}
            if kind not in (None, "image"):
                return 400, {"error": "Only picture cards have a line on this host (chat needs no place in line)."}
            card = self.cards.get(card_id)
            if card is None or not card.listed:
                return 404, {"error": "That card isn't shared on this host."}
            why = self._refusal(person, now)
            if why:
                return 403, {"error": why}
            if self._like_owner(person):
                return 200, {"ok": True, "ticket": None, "state": "active", "position": None, "eta": None,
                             "engine_running": self._engine_open(card, person)}
            if not self.turns:
                return 200, {"ok": True, "ticket": None, "state": "active", "position": None, "eta": None,
                             "engine_running": self._engine_open(card, person)}
            tk = self._ticket_of(person, card.id)
            if tk is None:
                bad = self._join_refusal(person, card, now)
                if bad:
                    return bad[0], {"error": bad[1]}
                tk = self._new_ticket(person, card.id, _clean(app), now)
                self._joined(card, tk, now)
            else:
                if app:
                    tk.app = _clean(app)
                self._unpark(tk)
                if card.turn is None:
                    # (A free card: whoever is first gets it now - them, back after a missed turn, or a place
                    # restored after a restart that has just checked in - as a door request would, _admit.)
                    self._pick(card)
            ans = self._ticket_answer(card, tk, now)
        self._flush()
        return 200, ans

    def _engine_open(self, card, person) -> bool:
        """(Under the lock) may that computer use the card's engine now - is it running, and not on its way
        out (the owner gaming on the card), held for the owner after his own Stop of its engine (an engine
        up under that hold is his), held back (sharing paused) or broken (error)? The holder of a turn may
        use it whenever it runs."""
        if card.port is None:
            return False
        t = card.turn
        if t is not None and t.person == person and not t.drain:
            return True
        if self._access_kept(person):
            return False                           # ("Only my VIPs" and they aren't one: their place waits)
        return not (self._hold_closed(card) or card.error is not None or self._paused(card)
                    or (card.lost_port is not None and card.lost_port == card.port) or card.owner_kept is not None)

    def _ticket_answer(self, card, tk, now) -> dict:
        t = card.turn
        if t is not None and t.person == tk.person:
            state = "draining" if t.drain else ("ready" if t.started is None else "active")
        else:
            state = "waiting" if tk.state in ("waiting", "away") else tk.state
        return {"ok": True, "ticket": self._ticket_view(card, tk, now, True), "state": state,
                "position": self._position(tk, now), "eta": self.etas(card, now).get(tk.id),
                "engine_running": self._engine_open(card, tk.person), "proxy_port": card.proxy_port}

    @_flushing
    def leave(self, person, ticket_id=None, card_id=None) -> tuple:
        with self.lock:
            now = self.now()
            self._seen(person, now)
            tk = self.tickets.get(ticket_id) if ticket_id else None
            if tk is None and card_id:
                tk = self._ticket_of(person, card_id)
            if tk is None or tk.person != person:
                return 404, {"error": "You aren't in that line (any more)."}
            card = self.cards.get(tk.card)
            self.left[(person, tk.card)] = (now, "leave")    # (their open page doesn't put them back in line)
            dropped = len(self.saved.pop((person, tk.card), []) or [])
            if dropped:
                self.held_dirty.add((person, tk.card))
            t = card.turn if card else None
            if t is not None and t.person == person:
                if t.started is None and t.inflight == 0 and not t.drain:
                    card.turn = None
                    self._unnotice(person, ("your_turn", "resumed"), card.id)    # ("Start within 2:00": over)
                    self.tickets.pop(tk.id, None)
                    self._pick(card)
                else:
                    self._end(card, t, "leave", "graceful" if self._s("finish") == "let_finish" else "now")
                    t.drain["reason"] = "leave"
            else:
                self.tickets.pop(tk.id, None)
                if card is not None:
                    self._arm(card, now)
            for c in self.cards.values():           # (one card each: someone may take another card now)
                self._pick(c)
            self._recheck(card)
            self._bump()
        self._flush()
        return 200, {"ok": True, "dropped_saved": dropped}

    @_flushing
    def start(self, person, ticket_id=None, card_id=None) -> tuple:
        with self.lock:
            now = self.now()
            self._seen(person, now)
            tk = self.tickets.get(ticket_id) if ticket_id else None
            if tk is None and card_id:
                tk = self._ticket_of(person, card_id)
            if tk is None or tk.person != person:
                return 404, {"error": "You aren't in that line (any more)."}
            card = self.cards[tk.card]
            self._unpark(tk)
            if card.turn is None:
                self._pick(card)                   # (a free card: whoever is first gets it now, as in join)
            t = card.turn
            if t is None or t.person != person or t.drain:
                return 409, {"error": f"It isn't your turn on the {card.name} yet.", "position": self._position(tk, now)}
            if t.started is None:
                if now > self._ready_limit(t) and t.inflight == 0 and not self._starting(t, now):
                    self._missed(card, t, now)
                    self._bump()
                    return 409, {"error": "Your turn's start time ran out, so the card went to the next person."}
                self._start(card, t, now)
            ans = {"ok": True, "turn": self._turn_view(card, t, now, person), "proxy_port": card.proxy_port}
        self._flush()
        return 200, ans

    @_flushing
    def done(self, person, card_id=None) -> tuple:
        with self.lock:
            now = self.now()
            self._seen(person, now)
            cards = [self.cards[card_id]] if card_id in self.cards else list(self.cards.values())
            for card in cards:
                t = card.turn
                if t is not None and t.person == person and not t.drain:
                    # (Done is like Leave for the page that is still open: its next request or socket
                    # doesn't put them back in line; only their own join does - "Get back in line".)
                    self.left[(person, card.id)] = (now, "done")
                    if t.started is None and t.inflight == 0 and not self.saved.get((person, card.id)):
                        card.turn = None
                        self._unnotice(person, ("your_turn", "resumed"), card.id)
                        tk = self.tickets.pop(t.ticket, None)
                        self._notice(person, "turn_ended", card.id, f"You're done on the {card.name}.", why="done",
                                     saved=0)
                        self._pick_all()
                        self._recheck(card)
                    else:
                        self._end(card, t, "done", "graceful" if self._s("finish") == "let_finish" else "now")
                    self._bump()
                    break
            else:
                return 409, {"error": "You don't have a turn on that card right now."}
        self._flush()
        return 200, {"ok": True}

    @_flushing
    def let_next_go(self, person, ticket_id=None, card_id=None) -> tuple:
        with self.lock:
            now = self.now()
            self._seen(person, now)
            tk = self.tickets.get(ticket_id) if ticket_id else None
            if tk is None and card_id:
                tk = self._ticket_of(person, card_id)
            if tk is None or tk.person != person or tk.state not in ("waiting", "away"):
                return 404, {"error": "You aren't waiting in that line."}
            order = self.line_order(tk.card, now)
            i = order.index(tk)
            if i + 1 >= len(order):
                return 409, {"error": "Nobody is behind you in line."}
            if not self._rate(person, "letgo", LETGO_PER_HOUR, 3600, now):
                return 429, {"error": "You can let the next person go first 3 times an hour."}
            other = order[i + 1]
            # (Places swap, nothing else does: a VIP's or a hand-back's own rank, and minutes owed after a
            # bump, stay with their person. The pick honours it once: `yields`, see _choose.)
            tk.yields.add(other.id)
            other.yields.discard(tk.id)
            self._notice(other.person, "moved", tk.card, f"{self._name(person)} let you go first: you're "
                         f"{ordinal(i + 1)} in line for the {self._card_name(tk.card)}.")
            self._bump()
            pos = self._position(tk, now)
        return 200, {"ok": True, "position": pos}

    def check_again(self, person, card_id=None) -> tuple:
        """Check again (2.2 "error"): the card's problem is cleared and the cards are read again - one
        that is still offline goes straight back to "error"; an engine that couldn't start may be
        started again by whoever's turn it is."""
        with self.lock:
            now = self.now()
            if not self._rate(person, "check", 1, CHECK_AGAIN_S, now):
                card = self.cards.get(card_id) if isinstance(card_id, str) else None
                return 429, {"error": "The card was checked less than a minute ago.",
                             "state": self._state(card, now) if card else None}
            # (Only the card named: one computer's Check again never clears another card's problem.)
            card = self.cards.get(card_id) if isinstance(card_id, str) else None
            if card is None or not card.listed:
                return 404, {"error": "That card isn't shared on this host."}
            if card.error is not None and card.error_kind == "offline":
                self.quiet_problem[card.id] = card.error
            card.error = card.error_kind = None
            card.start_fails = 0
            card.auto_fails = 0                    # (checked again: the line's next start is a fresh try)
            self.device_looks.pop(card.id, None)
        try:
            self.ensure_cards(force=True)
        finally:
            with self.lock:
                self.quiet_problem.pop(card.id, None)
        with self.lock:
            now = self.now()
            if card.turn is None and card.lost_port is not None and card.lost_port == card.port:
                # (The ComfyUI that lost its card is still up - given back now if it wasn't yet; the next turn
                # waits for a fresh one, _pick.)
                self._release_offline(card)
            if card.owner_kept is not None:
                # (His window held its broken ComfyUI: one look whether that process has gone by now - owner_kept_gone.)
                self._post(self.eff.engines_look)
            self._pick(card)
            self._bump()
            ans = {"ok": True, "state": self._state(card, now)}
        self._flush()
        return 200, ans

    def act(self, person, card_id, action) -> dict:
        """POST /__aihost/act from the overlay / waiting page on a card's door: {"ok": true, ...} or
        {"ok": false, "error"}."""
        if action == "leave":
            code, ans = self.leave(person, card_id=card_id)
        elif action == "done":
            code, ans = self.done(person, card_id)
        elif action == "let_next_go":
            code, ans = self.let_next_go(person, card_id=card_id)
        elif action == "check_again":
            code, ans = self.check_again(person, card_id)
        elif action == "rejoin":
            code, ans = self.join(person, card_id)
        else:
            return {"ok": False, "error": "Unknown action. Use leave, done, let_next_go, check_again or rejoin."}
        if code != 200:
            return dict(ans, ok=False)
        return dict(ans, ok=True)

    # ------------------------------------------------------------------ engine-start / stop of a computer
    @_flushing
    def engine_start_check(self, person, device) -> tuple:
        """Before a computer's engine-start (docs 5.2): (None, card id or None) - go ahead (it gets a
        ref and, in Take turns, a place in line), or (status, answer) - 403 / 409 with "sharing"."""
        self.ensure_cards()
        with self.lock:
            now = self.now()
            if not self.turns:
                return None, device
            self._seen(person, now)
            why = self._refusal(person, now)
            if why:
                return 403, {"error": why}
            if self._like_owner(person):
                return None, device
            if not device:
                mine = next((c.id for c in self.cards.values() if c.turn and c.turn.person == person), None)
                mine = mine or next((t.card for t in self.tickets.values() if t.person == person), None)
                free = next((c.id for c in self.cards.values() if c.listed and c.turn is None and not c.hold
                             and not self._paused(c) and not self._tickets(c.id)), None)
                device = mine or free or next((c.id for c in self.cards.values() if c.listed), None)
            card = self.cards.get(device)
            if card is None:
                return None, device                # (not a card the line knows: the agent judges it)
            tk = self._ticket_of(person, card.id)
            if tk is None:
                if not card.listed:
                    return 403, {"error": f"The {card.name} isn't shared on this host."}
                bad = self._join_refusal(person, card, now)
                if bad:
                    return bad[0], {"error": bad[1]}
                tk = self._new_ticket(person, card.id, None, now)
                self._joined(card, tk, now)
            else:
                self._unpark(tk)
                if card.turn is None:
                    self._pick(card)               # (a free card: whoever is first gets it now, as in join)
            t = card.turn
            holder = t is not None and t.person == person and not t.drain
            # (Anyone else only adopts an engine that runs and is open to them: never one the owner is
            # gaming on - it is on its way out -, one held back by a pause, or a card that isn't working;
            # and only to get ready while they wait. With "Let people set up a picture while they wait"
            # off there's nothing for them to do on it: the 409 with their place in line, not a use of
            # the engine that would keep it until it lapses.)
            ok = holder or (bool(self._s("get_ready")) and self._engine_open(card, person))
            if ok:
                ans = None
                if holder and card.port is None:
                    # (A cold start of the holder's own: their show-up time waits for it, docs 8.12.)
                    t.starting_until = now + ENGINE_START_S
            else:
                pos = self._position(tk, now)
                ans = (409, {"error": self._wait_text(person, card, now),
                             "sharing": {"ticket": tk.id, "card": card.id, "state": "waiting", "position": pos,
                                         "eta": self.etas(card, now).get(tk.id)}})
            self._bump()
        self._flush()
        return ans if ans else (None, device)

    def gaming_refusal(self, person, card_id):
        """(A computer's engine-start through the host has just finished) is the owner gaming on that card
        now - pressed while the start was under way -, or holding it after his own Stop of its engine? Then
        its engine goes back at once (engine_up) and the computer gets the 409 "sharing" answer a start
        asked then gets: {"error", "sharing"}; else None. (The holder of a turn outside a drain never has
        one: Gaming and the owner's Stop end every turn on the card.)"""
        with self.lock:
            card = self.cards.get(card_id)
            if (not self.turns or card is None or self._like_owner(person) or card.hold is None
                    or not (card.hold["kind"] == "gaming" or card.hold.get("stopped"))):
                return None
            t = card.turn
            if t is not None and t.person == person and not t.drain:
                return None
            now = self.now()
            tk = self._ticket_of(person, card.id)
            return {"error": self._wait_text(person, card, now),
                    "sharing": {"ticket": tk.id if tk else None, "card": card.id, "state": "waiting",
                                "position": self._position(tk, now) if tk else None,
                                "eta": self.etas(card, now).get(tk.id) if tk else None}}

    def engine_let_go(self, person, port) -> None:
        """That computer's engine-stop / release of the card's engine (its window closed): a waiting
        place is given up; a turn with nothing queued or saved ends now, otherwise its pictures finish
        (the absent rule ends it, 8.1)."""
        with self.lock:
            now = self.now()
            card = next((c for c in self.cards.values() if c.port == port), None)
            if card is None or not self.turns:
                return
            t = card.turn
            if t is not None and t.person == person and not t.drain:
                busy = any(tg == person for _i, tg in card.jobs["running"] + card.jobs["pending"])
                if t.started is None and t.inflight == 0 and not self.saved.get((person, card.id)):
                    card.turn = None
                    self._unnotice(person, ("your_turn", "resumed"), card.id)
                    self.tickets.pop(t.ticket, None)
                    self._pick_all()
                    self._recheck(card)
                elif not busy and not self.saved.get((person, card.id)):
                    self._end(card, t, "done", "graceful")
                else:
                    t.absent_next = now + HOLDER_ABSENT_S
            else:
                tk = self._ticket_of(person, card.id)
                if tk is not None and tk.state in ("waiting", "away") and not self.saved.get((person, card.id)):
                    self.tickets.pop(tk.id, None)
                    self._arm(card, now)
                    self._pick_all()               # (one card each: nobody may wait behind someone any more)
            self._bump()
        self._flush()

    def conn(self, person, card_id, delta: int, ws: bool = False) -> None:
        """A connection of that computer to the card's door opened (+1) or closed (-1)."""
        with self.lock:
            now = self.now()
            key = (person, card_id)
            self.conns[key] = max(0, self.conns.get(key, 0) + delta)
            if ws:
                before = self.ws.get(key, 0)
                self.ws[key] = max(0, before + delta)
                card = self.cards.get(card_id)
                if card is not None:
                    t = card.turn
                    if (delta > 0 and t is not None and t.person == person and not t.drain
                            and self.saved.get(key) and t.saved_wait_until is not None):
                        tid = t.id
                        self._post(lambda: self._submit_saved(card_id, tid))
                    if self._p(person).get("counts_as_me") and (before == 0) != (self.ws[key] == 0):
                        self._presence_changed(card, now)
            self._seen(person, now)
            card = self.cards.get(card_id)
            if card is not None and card.turn is not None and card.turn.person == person:
                was = card.turn.absent_next
                card.turn.absent_next = now + HOLDER_ABSENT_S if self.conns[key] == 0 else None
                if was is None and card.turn.absent_next is not None:
                    self._wake()                   # (the clock learns of the new look-again time, 8.1)
        self._flush()

    def seen(self, person) -> None:
        with self.lock:
            self._seen(person, self.now())
            for c in self.cards.values():
                t = c.turn
                if t is not None and t.person == person and t.absent_next is not None:
                    t.absent_next = self.now() + HOLDER_ABSENT_S
        self._flush()

    def forget(self, person) -> None:
        """That computer was unpaired: its places and turns go (its saved pictures are kept a day)."""
        with self.lock:
            for c in self.cards.values():
                if c.turn is not None and c.turn.person == person:
                    self._end(c, c.turn, "forget", "now")
            for t in [t for t in self.tickets.values() if t.person == person]:
                if not (self.cards.get(t.card) and self.cards[t.card].turn and self.cards[t.card].turn.ticket == t.id):
                    self.tickets.pop(t.id, None)
            self.notices.pop(person, None)
            for k in [k for k in self.left if k[0] == person]:
                del self.left[k]
            self._pick_all()
            self._bump()
        self._flush()

    def chat_refusal(self, person) -> str | None:
        """Why that computer may not chat through /ollama now (no "think" / "tools" in the words)."""
        with self.lock:
            now = self.now()
            if person == OWNER_ID or self._like_owner(person):
                return None
            why = self._refusal(person, now, kind="chat")
            if why:
                return why
            host = self.eff.host_name()
            access = self._s("access")
            if access == "nobody":
                return f"{host} isn't sharing chat right now."
            if access == "vip_only" and not self._vip(person):
                return f"Right now {host} shares chat only with its VIPs."
            if self.paused_all is not None:
                # (Never the owner's own message: free text could say "think" or "tools", and Bootleg
                # Claude would then retry without them.)
                return f"Sharing on {host} is paused by the owner."
            return None

    def setting(self, key):
        """The value the board acts on (an option not built yet: its default)."""
        with self.lock:
            return self._s(key)

    def ticket_brief(self, person, card_id) -> dict | None:
        """{ticket, card, state, position, eta} of that computer on the card (an engine-start answer's
        "sharing"), or None."""
        with self.lock:
            now = self.now()
            card = self.cards.get(card_id)
            tk = self._ticket_of(person, card_id) if card else None
            if tk is None:
                return None
            a = self._ticket_answer(card, tk, now)
            return {"ticket": tk.id, "card": card.id, "state": a["state"], "position": a["position"], "eta": a["eta"]}

    def me(self, person) -> dict:
        with self.lock:
            p = self._p(person)
            return {"api": 1, "vip": bool(p.get("vip")), "counts_as_me": bool(p.get("counts_as_me")),
                    "can_use": p.get("can_use") or "both", "pass_until": None,
                    "blocked_until": p.get("blocked_until"), "mode": "turns" if self.turns else "all"}

    # ------------------------------------------------------------------ people and settings
    def people_view(self) -> dict:
        names = self._names()
        with self.lock:
            now = self.now()
            out = []
            for cid, n in names.items():
                if cid == OWNER_ID or n.get("role") == "admin":
                    continue
                p = self._p(cid)
                online = (now - self.contact.get(cid, 0) < PRESENCE_S
                          or any(v for (pp, _c), v in self.conns.items() if pp == cid))
                b = p.get("blocked_until")
                if isinstance(b, (int, float)) and b <= now:
                    b = None
                out.append({"id": cid, "name": n.get("name"), "nick": p.get("nick"), "vip": bool(p.get("vip")),
                            "counts_as_me": bool(p.get("counts_as_me")), "can_use": p.get("can_use") or "both",
                            "blocked_until": b, "online": bool(online), "last_seen": n.get("last_seen"),
                            "today_minutes": int(self._used_s(cid, now) // MINUTE)})
            return {"people": out}

    def put_person(self, cid, upd) -> tuple:
        names = self._names()
        n = names.get(cid)
        if n is None or cid == OWNER_ID or n.get("role") == "admin":
            return 404, {"error": "There's no such computer paired with this host."}
        if not isinstance(upd, dict) or not upd:
            return 400, {"error": 'Send what to change, e.g. {"vip": true}.'}
        with self.lock:
            now = self.now()
            p = dict(self._p(cid))
            for k, v in upd.items():
                if k not in PERSON_ITEMS or k == "pass":
                    return 400, {"error": f"Unknown field '{_clean(k, 40)}'.", "key": k}
                if k == "blocked_until":
                    if v is None or v is False or v == "off":
                        p[k] = None
                    elif v == "hour":
                        p[k] = round(now + 3600)
                    elif v == "tomorrow":
                        lt = time.localtime(now + 86400)
                        p[k] = round(time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, 0, 0, -1)))
                    elif v == "manual":
                        p[k] = "manual"
                    elif (isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)
                          and now < v <= min(now + BLOCK_PUT_MAX_S, BLOCK_MAX)):
                        p[k] = float(v)
                    else:
                        return 400, {"error": "Block: use null, \"hour\", \"tomorrow\", \"manual\" or a time within "
                                              "the next year.", "key": k}
                    continue
                ok, val = check_value(PERSON_ITEMS[k], v)
                if not ok:
                    return 400, {"error": val, "key": k}
                p[k] = val
            old = self._p(cid)
            before = self._kept_now()
            self.people[cid] = p
            if bool(old.get("vip")) != bool(p.get("vip")):
                # (with "Only my VIPs": their place waits from now on - or may be offered the card again)
                self._access_notices(before)
            blocked = self._blocked(cid, now) and not self._blocked_with(old, now)
            for c in self.cards.values():
                if blocked:
                    self._unnotice(cid, ("next_up",), c.id)       # ("You're next" isn't so while blocked)
                t = c.turn
                if t is not None and t.person == cid and not t.drain:
                    if blocked:
                        self._end(c, t, "blocked", "now")
                    elif p["can_use"] not in ("both", "pictures"):
                        self._end(c, t, "owner", "now")
                    elif p["counts_as_me"] and not old.get("counts_as_me"):
                        self._end(c, t, "forget", "graceful")
            if p["counts_as_me"]:
                for t in [t for t in self.tickets.values() if t.person == cid and t.state in ("waiting", "away")]:
                    self.tickets.pop(t.id, None)
            for c in self.cards.values():
                self._pick(c)
                self._arm(c, now)
            self._save_settings()
            self._bump()
            person = dict(p, id=cid, name=n.get("name"))
        self._flush()
        if blocked:
            try:
                self.eff.cut(cid)
            except Exception:  # noqa: BLE001
                pass
        return 200, {"ok": True, "person": person}

    @staticmethod
    def _blocked_with(p, now) -> bool:
        b = p.get("blocked_until")
        return b == "manual" or (isinstance(b, (int, float)) and b > now)

    def settings_view(self, owner: bool) -> dict:
        with self.lock:
            if owner:
                return {"settings": dict(self.settings), "schema": schema(False)}
            pub = {k: v for k, v in self.settings.items() if ITEMS[k]["public"]}
            return {"settings": pub, "schema": schema(True)}

    def put_settings(self, upd) -> tuple:
        if not isinstance(upd, dict) or not upd:
            return 400, {"error": 'Send the settings to change, e.g. {"turn_minutes": 20}.', "key": None}
        with self.lock:
            clean = {}
            for k, v in upd.items():
                item = ITEMS.get(k)
                if item is None:
                    return 400, {"error": f"Unknown setting '{_clean(k, 40)}'.", "key": k}
                if not item["active"]:
                    if v == self.settings.get(k):
                        continue                   # (unchanged: a whole form sent back)
                    return 400, {"error": f"{item['label']}: this option isn't available on this host yet.", "key": k}
                ok, val = check_value(item, v)
                if not ok:
                    return 400, {"error": val, "key": k}
                clean[k] = val
            was_access, before = self._s("access"), self._kept_now()
            self.settings.update(clean)
            now = self.now()
            if self._s("access") != was_access:
                self._access_notices(before)
            for c in self.cards.values():
                self._pick(c)
                self._arm(c, now)
            self._save_settings()
            self._bump()
            ans = {"ok": True, "settings": dict(self.settings)}
        self._flush()
        return 200, ans

    def _access_notices(self, before: dict) -> None:
        """(Under the lock) "Who can use my cards" changed, or someone's VIP mark: everyone waiting in a line
        who can't be offered a card any more - "Nobody right now", or "Only my VIPs" and they aren't one -
        is told, their place kept (card_paused, like a pause - a turn already running finishes normally);
        whoever can be again is told the card is shared again (card_resumed) - or, when the owner has
        paused it meanwhile, that it's paused. `before`: _kept_now() from before the change.
        A turn offered to someone kept out now that hasn't started (nothing of theirs admitted) is taken back:
        they wait in their place again (minutes owed after a bump stay theirs), are told with the rest, and
        the card goes to whoever is next (the caller's _pick). Their connections to the card's engine are
        cut - every request of theirs is refused from now on (_admit's `kept`), so an open tab of theirs
        doesn't keep the engine up meanwhile."""
        for c in self.cards.values():
            t = c.turn
            if (t is None or t.drain or t.started is not None or t.inflight or t.submitting
                    or not self._access_kept(t.person)):
                continue
            c.turn = None
            tk = self.tickets.get(t.ticket)
            if tk is not None:
                tk.state, tk.skipped = "waiting", False
            lst = self.notices.get(t.person)
            if lst:                                # ("Start within 2:00" is about a turn that isn't theirs now)
                self.notices[t.person] = [n for n in lst if not (n["kind"] in ("your_turn", "resumed")
                                                                 and n.get("card") == c.id)]
            self._recheck(c)
        holding = {c.turn.ticket for c in self.cards.values() if c.turn is not None}
        for tk in sorted(self.tickets.values(), key=lambda x: x.order):
            if tk.id in holding:
                continue
            c = self.cards.get(tk.card)
            if c is None or not c.listed:
                continue
            was, kept = before.get(tk.id), self._access_kept(tk.person)
            if kept == was:
                continue                           # (nothing changed for them: nothing said)
            if kept:
                self._unnotice(tk.person, ("next_up",), c.id)     # ("You're next" isn't so any more)
                self._notice(tk.person, "card_paused", c.id, kept)
                if c.port is not None:
                    port, person = c.port, tk.person
                    self._post(lambda port=port, person=person: self.eff.cut(person, port))
            elif self._paused(c):
                self._notice(tk.person, "card_paused", c.id, self._owner_pause_text(c))
            else:
                self._notice(tk.person, "card_resumed", c.id, f"The {c.name} is shared again.")
        for c in self.cards.values():
            self._recheck(c)                       # (saved pictures of someone kept out don't keep its engine now)

    # ------------------------------------------------------------------ views (6.1)
    def _state(self, card, now) -> str:
        if card is None:
            return "off"
        if not card.listed:
            return "off"
        t = card.turn
        if t is not None:
            if t.drain:
                return "draining"
            if t.started is None:
                return "ready"
            dl = self._deadline(t, now)
            warn = self._s("warn_minutes") * MINUTE
            if t.warned or (dl is not None and warn and dl - now <= warn):
                return "ending"
            return "in_use"
        if card.error or card.owner_kept is not None:
            return "error"                         # (owner_kept: his window holds its broken ComfyUI)
        if card.hold is not None:
            return "gaming" if card.hold["kind"] == "gaming" else "owner"
        if self._paused(card):
            return "paused"
        return "free"

    def _why(self, card, state, owner: bool = False) -> str | None:
        host = self.eff.host_name()
        if state == "gaming":
            return "The owner is gaming" if self._s("tell_gaming") else "The owner is using it"
        if state == "owner":
            return "The owner is using it — no estimate"
        if state == "paused":
            if self.paused_all is None and card.paused is None and self._s("access") == "nobody":
                return f"{host} isn't sharing its cards right now"
            msg = self._s("message")
            return "Paused by the owner" + (f" “{msg}”" if msg else "")
        if state == "error":
            # (2.2: the owner sees the reason - "RTX 5070 Ti disconnected" -, everyone else that it's down)
            if owner and card.error is None and card.owner_kept is not None:
                return ("Its ComfyUI keeps failing with a card error" if card.owner_kept_why == "blip"
                        else "Its ComfyUI lost the card") + (" — close your own ComfyUI window on it so a fresh one "
                                                             "starts")
            return (card.error if owner else None) or "Not working right now"
        if state == "free" and self._s("access") == "nobody":
            return f"{host} isn't sharing its cards right now"
        return None

    def _turn_view(self, card, t, now, viewer) -> dict:
        dl = self._deadline(t, now)
        return {"id": t.id, "card": card.id, "kind": t.kind, "started": round(t.started, 1) if t.started else None,
                "ends_at": round(dl, 1) if dl is not None else None, "ready_by": round(t.ready_by, 1) if t.ready_by else None,
                "ending": self._state(card, now) == "ending", "you": t.person == viewer,
                "clock_paused": t.pause_since is not None, "draining": bool(t.drain)}

    def _ticket_view(self, card, tk, now, you) -> dict:
        return {"id": tk.id, "card": card.id, "state": tk.state, "position": self._position(tk, now),
                "eta": self.etas(card, now).get(tk.id), "app": tk.app,
                "saved": len(self.saved.get((tk.person, card.id), [])), "joined": round(tk.joined, 1), "you": you}

    def _card_view(self, card, viewer, owner, names, now) -> dict:
        state = self._state(card, now)
        show = owner or self._s("show_names") == "names"
        t = card.turn
        holder = None
        # (After a restart a free card waits for whoever had it - _pick - until they check in or drop_at: it reads
        # "ready", held for them until then, not "free".)
        rw = self._restored_wait(card, now) if (t is None and state == "free") else None
        if rw is not None:
            state = "ready"
            you = rw.person == viewer
            holder = {"name": self._name(rw.person, names) if (show or you) else None, "vip": self._vip(rw.person),
                      # ("given": the owner's give, restored with the line, waits for its person - else the turn or
                      # hand-back that was theirs)
                      "kind": "given" if card.give_to == rw.person else "hand_back", "ends_at": None,
                      "ending": False, "you": you, "started": None,
                      "ready_by": round(rw.drop_at, 1), "starting": False, "bumping": False, "clock_paused": False,
                      "problem_drain": False, "back_position": None,
                      # (not an offered turn: the card waits for them to check in - ready_by - after a restart)
                      "restored": True}
            if owner:
                holder.update(id=rw.person, turn=None, draining=False, how=None)
        # (To someone "Who can use my cards" keeps out - Only my VIPs and they aren't one: a free card isn't
        # free to them; "paused", with why.)
        kept = None if owner else self._access_kept(viewer)
        if kept and state == "free":
            state = "paused"
        if t is not None:
            dl = self._deadline(t, now)
            you = t.person == viewer
            holder = {"name": self._name(t.person, names) if (show or you) else None, "vip": self._vip(t.person),
                      "kind": t.kind, "ends_at": round(dl, 1) if dl is not None else None,
                      "ending": state == "ending", "you": you,
                      "started": round(t.started, 1) if t.started else None,
                      "ready_by": round(t.ready_by, 1) if t.ready_by else None,
                      # (its picture engine is being started for this turn: the show-up time waits)
                      "starting": self._starting(t, now) and card.port is None,
                      # (the turn is ending because the owner needs the card - "gaming", "bumped" (Use it now, Take
                      # all) or "given" (his giving the turn to someone else) -: its person is first when it's
                      # back, with the minutes left - also while it lets their last picture finish. That reason,
                      # else False.)
                      "bumping": t.drain["reason"] if (t.drain and t.drain["reason"] in OWNER_BUMPS) else False,
                      # (its clock isn't running: the owner's own picture runs, or its engine is starting fresh)
                      "clock_paused": t.pause_since is not None,
                      # (the turn drains because the card has a problem - 2.2 "error", his window on its broken ComfyUI -
                      # and its person is owed its time. False for a turn that was already ending for its person's own
                      # reason - Done, Leave, time up, End turn - when the card dropped: no time owed, nor a place)
                      "problem_drain": bool(t.drain and t.drain["reason"] == "error"
                                            and (card.error is not None or card.owner_kept is not None)),
                      # (the viewer's own turn draining toward a hand-back - an owner bump, a card problem -: the place
                      # it comes back to, behind any older hand-back - as the "bumped" notice will say it; for a Give
                      # turn, counted after whom he gave it to. Else None.)
                      "back_position": self._back_position(card, t, now) if you else None}
            if owner:
                holder.update(id=t.person, turn=t.id, draining=bool(t.drain), how=t.drain["how"] if t.drain else None)
        etas = self.etas(card, now)
        line = []
        # (The place restored after a restart that the free card waits for is its holder above - "held for" -, not in
        # the line: whoever is next behind it reads 1st, _position.)
        for i, tk in enumerate(self._shown_order(card, now)):
            you = tk.person == viewer
            eta = etas.get(tk.id)
            e = {"ticket": tk.id if (owner or you) else None, "name": self._name(tk.person, names) if (show or you) else None,
                 "vip": self._vip(tk.person), "position": i + 1, "eta": eta,
                 # (why there's no estimate - the card's state or the person's -, else None: _no_eta)
                 "no_eta": self._no_eta(card, tk, now, rw) if eta is None else None,
                 "state": tk.state, "app": tk.app if (show or you) else None,
                 "saved": len(self.saved.get((tk.person, card.id), [])), "you": you,
                 # (first when the card's back - bumped by the owner, Gaming, a card problem; minutes owed
                 # alone are a hand-back that missed its turn: "missed", still with saved_minutes)
                 "hand_back": tk.bumped_at is not None,
                 "missed": tk.missed > 0}           # (missed a turn and kept the place, minutes owed too)
            if owner:
                e.update(id=tk.person, passes=tk.passes)
            if owner or you:
                e["saved_minutes"] = tk.saved_minutes      # ("with 9 minutes still yours")
                e["parked"] = tk.parked                    # (missed a turn: kept until they're back)
            line.append(e)
        # (Kept out: the access words whatever the card is doing - free, paused, someone else's turn offered,
        # running or ending -, as nothing of it can be theirs meanwhile. Not their own turn - it finishes
        # normally -, nor the owner's use, Gaming or a card problem, which say more.)
        bad = self._access_refusal(viewer) if kept else None
        why = (bad[1].rstrip(".") if bad and state not in ("owner", "gaming", "error")
               and not (t is not None and t.person == viewer) else self._why(card, state, owner))
        v = {"id": card.id, "name": card.name, "services": list(card.services), "state": state,
             "why": why, "paused": self._paused(card) or bool(kept), "holder": holder,
             "engine": {"running": card.port is not None, "proxy_port": card.proxy_port},
             "line": line, "bookings": []}
        if owner:
            h = card.hold
            v["hold"] = None if h is None else {"kind": h["kind"], "since": h["since"], "until": h.get("until"),
                                                "how": h.get("how")}
            v["paused_info"] = card.paused
            v["jobs"] = {"running": len(card.jobs["running"]), "waiting": len(card.jobs["pending"]),
                         "owner_running": card.owner_running, "watched": card.watch}
            v["owner_present"] = self._owner_present(card)
            # (docs 4.8 Gaming step 5: the owner's own window - a Suite lease - holds this card's picture
            # engine; the board asks "Close your ComfyUI on this card too?")
            v["owner_window"] = bool(card.lease_presence)
        # (The card has a problem - 2.2 "error", or his window holding its broken ComfyUI -: also while the turn it
        # ended still drains, its state then "draining". Check again clears a card problem. Every viewer: a guest whose
        # turn drains after it reads that their time is owed, not that their turn is over.)
        v["problem"] = card.error is not None or card.owner_kept is not None
        if not owner:
            # (They left the line, were taken out of it, were done, or the owner ended their turn: a fresh page
            # says which, 7.5 - "leave", "removed", "done" or "ended" (truthy, as before), else False.)
            gone = (viewer, card.id) in self.left and self._ticket_of(viewer, card.id) is None
            v["you_left"] = (self._left_why(viewer, card.id) or "leave") if gone else False
        return v

    def view(self, person, owner: bool = False, this_card=None) -> dict:
        names = self._names()
        with self.lock:
            now = self.now()
            self._seen(person, now)
            p = self._p(person)
            if owner:
                you = {"id": person, "name": "You", "owner": True, "vip": False, "can_use": "both",
                       "today_minutes": 0, "daily_limit": None}
            else:
                you = {"id": person, "name": self._name(person, names), "vip": bool(p.get("vip")),
                       "counts_as_me": bool(p.get("counts_as_me")), "can_use": p.get("can_use") or "both",
                       "today_minutes": int(self._used_s(person, now) // MINUTE), "daily_limit": None,
                       "blocked_until": p.get("blocked_until")}
            cards = [self._card_view(c, person, owner, names, now) for c in self.cards.values() if c.listed]
            notices = [n for n in self.notices.get(person, []) if now - n["at"] < NOTICE_AGE_S]
            ans = {"rev": self.rev, "now": round(now, 1), "access": self._s("access"),
                   "mode": "turns" if self.turns else "all", "paused": self.paused_all is not None,
                   "paused_until": (self.paused_all or {}).get("until"), "message": self._s("message") or None,
                   "host": self.eff.host_name(), "you": you, "cards": cards, "chat": [], "notices": notices}
            if this_card is not None:
                ans["this_card"] = this_card
            return ans

    def state(self, person, since=None, wait=0.0, owner=False, this_card=None) -> dict:
        """The caller's view; a long-poll: at once when rev > since, else when it changes (at most
        min(wait, LONGPOLL_MAX) seconds). Counts as contact. Looking isn't a decision point: the cards
        are read here only the first time (an open page must never keep the agent's `gpus` - nvidia-smi
        - running; joins, starts, the owner's actions and Check again read them)."""
        if self.cards_at is None:
            self.ensure_cards()
        try:
            since = int(since) if since is not None else None
        except (TypeError, ValueError):
            since = None
        try:
            wait = max(0.0, min(float(wait or 0), LONGPOLL_MAX))
        except (TypeError, ValueError):
            wait = 0.0
        if since is not None and wait > 0:
            end = time.monotonic() + wait
            with self.changed:
                self._seen(person, self.now())
            self._flush()                          # (a restored place checking in: its card is offered now)
            with self.changed:
                while self.rev <= since and not self.closed:
                    left = end - time.monotonic()
                    if left <= 0:
                        break
                    self.changed.wait(left)
        self.seen(person)
        return self.view(person, owner, this_card)

    # ------------------------------------------------------------------ the clock
    def _events(self, now) -> list:
        """(Under the lock) every scheduled event: [(time, kind, ref)]."""
        ev = []
        for c in self.cards.values():
            t = c.turn
            if t is not None and t.drain:
                d = t.drain
                if d.get("kick") or d.get("busy"):
                    # (A kick is on its way, or a drain step is running - it may wait up to ENGINE_IO on a
                    # slow engine: nothing to schedule. _drain_run wakes the clock when it is done.)
                    pass
                elif d["step"] == "inflight" and t.inflight > 0:
                    ev.append((d["started"] + INFLIGHT_WAIT_S, "drain", c.id))
                elif d["step"] == "running":
                    if d["how"] == "graceful":
                        ev.append((d["started"] + self._s("finish_max_minutes") * MINUTE, "drain", c.id))
                        if not c.watch and d.get("recheck") is not None:
                            ev.append((d["recheck"], "drain", c.id))
            elif t is not None:
                # (Saved pictures wait for the person's first window at most this long - also when the
                # turn was started by some other request.)
                if t.saved_wait_until is not None:
                    ev.append((t.saved_wait_until, "saved_wait", c.id))
                if t.started is None:
                    if t.inflight == 0:
                        # (an engine-start for the turn under way: the show-up time waits for it)
                        ev.append((max(self._ready_limit(t), t.starting_until or 0.0), "ready_timeout", c.id))
                else:
                    dl = self._deadline(t, now)
                    if dl is not None and t.pause_since is None:
                        warn = self._s("warn_minutes") * MINUTE
                        if warn and not t.warned:
                            ev.append((dl - warn, "warn", c.id))
                        ev.append((dl, "deadline", c.id))
                    waiting = bool(self._contenders(c, t.person, now))
                    # (Not while its clock is paused - the owner's pictures have the card, its engine starts fresh -:
                    # idle counts again from the unpause, _unpause_clock.)
                    if (waiting and t.idle_next is not None and self._s("idle_minutes") and not t.restarting
                            and t.pause_since is None):
                        ev.append((t.idle_next, "idle", c.id))
                    if t.absent_next is not None:
                        ev.append((t.absent_next, "absent", c.id))
            h = c.hold
            if h is not None:
                if h.get("until") is not None and not h.get("checking"):
                    ev.append((h["until"], "hold_end", c.id))
                if h["kind"] == "presence" and c.presence_gone is not None:
                    ev.append((c.presence_gone + self._s("owner_hold_minutes") * MINUTE, "hold_end", c.id))
                if h["kind"] == "use_now" and not h.get("seen"):
                    ev.append((h["since"] + USE_NOW_IDLE_S, "hold_idle", c.id))
                if not h.get("noticed") and h["kind"] != "gaming":
                    w = [tk for tk in self._tickets(c.id)]
                    if w:
                        first = min(tk.joined for tk in w)
                        ev.append((max(first, h["since"]) + HOLD_NOTICE_S, "hold_notice", c.id))
            if c.paused and c.paused.get("until") is not None:
                ev.append((c.paused["until"], "unpause", c.id))
        if self.paused_all and self.paused_all.get("until") is not None:
            ev.append((self.paused_all["until"], "unpause", None))
        for tk in self.tickets.values():
            if tk.state == "waiting" and not any(n for (p, _c), n in self.conns.items() if p == tk.person):
                ev.append((tk.last_seen + AWAY_S, "away", tk.id))
            elif tk.state == "away" and tk.away_since is not None:
                ev.append((tk.away_since + DROP_AWAY_S, "drop", tk.id))
            if tk.drop_at is not None:
                ev.append((tk.drop_at, "drop", tk.id))
        for cid, p in self.people.items():
            b = p.get("blocked_until")
            if isinstance(b, (int, float)):
                ev.append((b, "unblock", cid))      # (also one already past - a clock that ticked late: cleared once)
        if self.line_dirty is not None and self.home:
            ev.append((self.line_dirty + PERSIST_DEBOUNCE_S, "persist", None))
        elif self.home and (self.tickets or any(c.turn is not None for c in self.cards.values())):
            # (Nothing changed for a while - a long Gaming, Use it now -, but people are in line: the file is written
            # again before it would read as too old to restore after a crash, LINE_MAX_AGE_S. Never while nobody is
            # in a line.)
            ev.append((self.line_saved + LINE_REFRESH_S, "persist", None))
        # (Only times: a value read back from a hand-edited file never reaches the clock's arithmetic.)
        return [e for e in ev if _num(e[0]) is not None]

    def _rearm(self, now) -> None:
        """(Under the lock) every turn's clock looks again at who could take its card next (_arm): a deadline set
        or taken back moves rev, so open pages see the new end time."""
        moved = False
        for c in self.cards.values():
            t = c.turn
            before = t.deadline if t is not None else None
            self._arm(c, now)
            if t is not None and t.deadline != before:
                moved = True
        if moved:
            self._bump()

    def next_due(self):
        with self.lock:
            ev = self._events(self.now())
            return min((e[0] for e in ev), default=None)

    def tick(self) -> None:
        """Run everything that is due (the clock thread; tests call it after moving the fake clock).
        One event that fails is logged and passed over; the others still run."""
        persist = False
        with self.lock:
            now = self.now()
            self._rearm(now)                       # (who could take a card next may have changed: away, a block...)
            for when, kind, ref in sorted(self._events(now), key=lambda e: e[0]):
                if when > now:
                    continue
                if kind == "persist":
                    persist = True
                    continue
                try:
                    self._due(kind, ref, now)
                except Exception as e:  # noqa: BLE001 - one bad record never stops the clock
                    self.eff.log(f"share: the {kind} step failed: {type(e).__name__}: {e}")
            self._rearm(now)                       # (... and after these steps: someone went away, a block ended)
        if persist:
            self.persist()
        self._flush()

    def _due(self, kind, ref, now) -> None:
        if kind in ("away", "drop"):
            tk = self.tickets.get(ref)
            if tk is None:
                return
            if kind == "away":
                if tk.state == "waiting" and now - tk.last_seen >= AWAY_S - 1e-6:
                    tk.state, tk.away_since = "away", now
                    self._bump()
            else:
                if (tk.drop_at is not None and now >= tk.drop_at) or (tk.state == "away" and tk.away_since is not None
                                                                    and now - tk.away_since >= DROP_AWAY_S - 1e-6):
                    self._remove(tk, f"You were away too long, so you've left the line for the "
                                     f"{self._card_name(tk.card)}.")
                    self._pick_all()               # (one card each: nobody may wait behind someone any more)
            return
        if kind == "unblock":
            p = self.people.get(ref)
            if p is not None:
                p["blocked_until"] = None
                for c in self.cards.values():
                    self._pick(c)
                self._bump()
            return
        if kind == "unpause":
            c = self.cards.get(ref) if ref else None
            if c is None and ref:
                return
            self._pause(c, False, None, now, explicit=False)
            self._save_settings()
            return
        c = self.cards.get(ref)
        if c is None:
            return
        if kind in ("warn", "deadline"):
            self._arm(c, now)                      # (someone this tick saw go away, blocked...: no deadline now)
        t = c.turn
        if kind == "drain":
            if t is not None and t.drain:
                tid = t.id
                t.drain["recheck"] = None
                t.drain["kick"] = True
                self._post(lambda: self._drain_run(c.id, tid))
        elif kind == "ready_timeout":
            if t is not None and t.started is None and not t.drain and t.inflight == 0 \
                    and now >= self._ready_limit(t) and not self._starting(t, now):
                self._missed(c, t, now)
        elif kind == "saved_wait":
            if t is not None and t.saved_wait_until is not None and not t.drain:
                t.saved_wait_until = None
                tid = t.id
                self._post(lambda: self._submit_saved(c.id, tid))
        elif kind == "warn":
            if t is not None and not t.warned and not t.drain and t.deadline is not None:
                t.warned = True
                dl = self._deadline(t, now)
                nxt = self._contenders(c, t.person, now)
                order = [x for x in self.line_order(c.id, now) if x in nxt]
                other = self._name(order[0].person) if order else None
                left = _mins((dl or now) - now)
                self._notice(t.person, "turn_ending", c.id, f"{_plural(left, 'minute')} left on the {c.name}."
                             + (f" {other} is next." if other and nxt else ""), minutes_left=left, next=other)
                self._bump()
        elif kind == "deadline":
            if t is not None and not t.drain and t.started is not None:
                dl = self._deadline(t, now)
                if dl is not None and now >= dl and t.pause_since is None:
                    self._end(c, t, "time", "graceful" if self._s("finish") == "let_finish" else "now")
        elif kind in ("idle", "absent"):
            if t is not None and not t.drain and t.started is not None:
                if kind == "idle":
                    t.idle_next = None
                else:
                    t.absent_next = None
                tid = t.id
                self._post(lambda: self._idle_check(c.id, tid, kind))
        elif kind == "hold_end":
            h = c.hold
            if h is None:
                return
            timed = h.get("until") is not None and now >= h["until"]
            if timed and h["kind"] == "gaming" and not h.get("checking"):
                # (A timed Gaming ran out: one look whether a game is still up full screen before the card
                # goes back - and the line starts its engine - in the middle of it.)
                h["checking"] = True
                cid, since = c.id, h["since"]
                self._post(lambda: self._gaming_end_check(cid, since))
                return
            end = timed or (
                h["kind"] == "presence" and c.presence_gone is not None
                and now >= c.presence_gone + self._s("owner_hold_minutes") * MINUTE and not self._owner_present(c))
            if end:
                c.hold, c.presence_gone = None, None
                c.owner_up = False
                self._drop_hold_notices(c)
                if h["kind"] in ("use_now", "gaming"):
                    self._save_settings()
                self._pick(c)
                self._bump()
            elif h["kind"] == "presence" and c.presence_gone is not None and self._owner_present(c):
                c.presence_gone = None             # (the owner is back: the hold carries on, nothing is due)
        elif kind == "hold_idle":
            h = c.hold
            if h is not None and h["kind"] == "use_now" and not h.get("seen") and now >= h["since"] + USE_NOW_IDLE_S:
                c.hold = None
                c.owner_up = False
                self._drop_hold_notices(c)
                self._save_settings()
                self._notice(OWNER_ID, "hold_ended", c.id, f"The {c.name} went back to sharing: you held it for "
                             f"{_plural(int(USE_NOW_IDLE_S // 60), 'minute')} without using it.")
                self._pick(c)
                self._bump()
        elif kind == "hold_notice":
            h = c.hold
            if h is not None and not h.get("noticed"):
                h["noticed"] = True
                w = self._tickets(c.id)
                if w:
                    first = min(w, key=lambda x: x.joined)
                    # (whole minutes waited so far, rounded down: the clock may wake a moment late)
                    waited = max(1, int(max(0.0, now - max(first.joined, h["since"])) / MINUTE + 1e-9))
                    self._notice(OWNER_ID, "waiting_on_your_hold", c.id, f"{self._name(first.person)} has waited "
                                 f"{waited} min for the {c.name} you're holding. Give it back?")

    def _gaming_end_check(self, card_id, since) -> None:
        """A timed Gaming ran out (hold_end): one full-screen look (Effects.game_up - read-only, no GPU
        touched). A game still up (or it can't be told): Gaming goes on GAME_EXTEND_MINUTES more and the
        owner is told; else the card goes back to sharing."""
        try:
            game = self.eff.game_up()
        except Exception as e:  # noqa: BLE001 - can't be told: the game's side
            self.eff.log(f"share: couldn't look for a game: {e}")
            game = None
        with self.lock:
            now = self.now()
            c = self.cards.get(card_id)
            h = c.hold if c is not None else None
            if h is not None:
                h.pop("checking", None)
            if h is None or h["kind"] != "gaming" or h["since"] != since:
                self._wake()                       # (given back or changed meanwhile: nothing to do)
                return
            if h.get("until") is None or now < h["until"]:
                self._bump()                       # (made longer or untimed meanwhile)
                return
            if game is not False:
                h["until"] = now + GAME_EXTEND_MINUTES * MINUTE
                self._notice(OWNER_ID, "gaming_extended", c.id, f"A game still seems to be running, so Gaming on the "
                             f"{c.name} goes on for {GAME_EXTEND_MINUTES} more minutes. Press Done gaming when "
                             "you're finished.", until=round(h["until"], 1))
            else:
                c.hold, c.presence_gone = None, None
                c.owner_up = False
                self._drop_hold_notices(c)
                self._pick(c)
            self._save_settings()
            self._bump()
        self._flush()

    def _idle_check(self, card_id, turn_id, kind) -> None:
        """The holder may have gone idle (only while someone waits) or away (8.1): one GET /queue
        confirms nothing of theirs is running or waiting."""
        with self.lock:
            c = self.cards.get(card_id)
            t = c.turn if c else None
            if t is None or t.id != turn_id or t.drain:
                return
            port, person = c.port, t.person
            saved = bool(self.saved.get((person, card_id)))
        q = self.eff.queue(port) if port is not None else ([], [])
        busy = q is None or any(_tag(it) == person for it in q[0] + q[1])
        with self.lock:
            now = self.now()
            c = self.cards.get(card_id)
            t = c.turn if c else None
            if t is None or t.id != turn_id or t.drain:
                return
            if busy or saved:
                if busy and q is not None:
                    t.last_done = now              # (theirs were still in the queue at this look: idle counts on
                    #                                from here at the earliest - with no watcher to say when it ended)
                    t.end_unseen = not c.watch
                if kind == "idle":
                    im = self._s("idle_minutes")
                    t.idle_next = None if c.watch else (now + im * MINUTE if im else None)
                else:
                    t.absent_next = None if c.watch else now + HOLDER_ABSENT_S
                self._bump()
            elif kind == "idle" and t.end_unseen and not c.watch:
                # (No watcher: theirs left the queue at some point since the last look - maybe a moment ago. Idle
                # counts from this look, never from the one that still saw them busy.)
                t.end_unseen = False
                t.last_done = now
                t.idle_next = now + self._s("idle_minutes") * MINUTE
            elif kind == "idle" and t.pause_since is not None:
                # (Its clock is paused - the owner's pictures have the card: nobody is idle meanwhile. _unpause_clock
                # counts idle again from the moment they're done.)
                t.idle_next = None
            elif kind == "idle":
                # (from their last submit or picture - and never from before someone could take the card: _arm)
                last = max(t.last_submit or t.started, t.last_done or 0.0, t.contended_since or 0.0)
                if self._contenders(c, person, now) and now - last >= self._s("idle_minutes") * MINUTE - 1e-6:
                    self._end(c, t, "idle", "now")
                else:
                    t.idle_next = last + self._s("idle_minutes") * MINUTE
            else:
                if self.conns.get((person, card_id), 0) == 0 and now - self.contact.get(person, 0) >= HOLDER_ABSENT_S - 1e-6:
                    self._end(c, t, "left", "graceful")
                elif self.conns.get((person, card_id), 0) == 0:
                    t.absent_next = self.contact.get(person, now) + HOLDER_ABSENT_S
        self._flush()

    # ------------------------------------------------------------------ persistence (6.2)
    def _path(self, name) -> str | None:
        return os.path.join(self.home, name) if self.home else None

    def _save_settings(self) -> None:
        """(Under the lock) share.json: settings, people, pauses and the owner's Use it now / Gaming holds
        (on owner changes - a host crash during a long game keeps the Gaming hold)."""
        path = self._path(SETTINGS_FILE)
        if not path:
            return
        try:
            old = _read_json(path, {})
            data = old if isinstance(old, dict) else {}
            data.update({"version": 1, "settings": dict(self.settings),
                         "people": {k: v for k, v in self.people.items()},
                         "paused": {"all": self.paused_all,
                                    "cards": {c.id: c.paused for c in self.cards.values() if c.paused}},
                         "holds": {c.id: {k: c.hold.get(k) for k in ("kind", "since", "until", "how", "noticed",
                                                                     "stopped")}
                                   for c in self.cards.values()
                                   if c.hold is not None and c.hold["kind"] in ("use_now", "gaming")}})
            data.setdefault("house_model", None)
            data.setdefault("ctx_pins", {})
            _atomic_write(path, data)
        except OSError as e:
            self.eff.log(f"share: couldn't save {SETTINGS_FILE}: {e}")

    def persist(self) -> None:
        """share_line.json (the line, turns as hand-backs, holds, today's use) and the saved pictures."""
        if not self.home:
            return
        with self.lock:
            now = self.now()
            self.line_dirty = None
            self.line_saved = now
            self.left = {k: v for k, v in self.left.items() if now - v[0] < LEFT_KEEP_S}
            # (saved_at exactly as the clock says: a time rounded up would read as "from the future" a
            # moment later, and the whole line wouldn't be restored)
            snap = {"version": 1, "saved_at": now, "rev": self.rev, "seq": self.seq,
                    "tickets": [], "turns": [], "holds": {}, "usage": dict(self.usage, seconds=dict(self.usage["seconds"]))}
            # (A turn ending for its person's own reasons - Done, Leave, time up, idle, the owner's End turn - is
            # written down as _finish will leave it: no hand-back, nobody first after a restart; their place only
            # where _finish keeps one - back in line, at the back, for their saved pictures -, and the owner's End
            # turn says "ended" on their page. A block keeps its place, as ever.)
            ending = {c.turn.ticket: c.turn.drain["reason"] for c in self.cards.values()
                      if c.turn is not None and c.turn.drain is not None and c.turn.drain["reason"] not in BUMP_KINDS}
            left, back, extra = dict(self.left), set(), 0
            for tk in self.tickets.values():
                why = ending.get(tk.id)
                if why is not None and why != "blocked":
                    if why in ("leave", "off", "forget", "owner") or not self.saved.get((tk.person, tk.card)):
                        if why == "owner":
                            left[(tk.person, tk.card)] = (now, "ended")
                        continue
                    extra += 1
                    back.add((tk.person, tk.card))
                    # ("back": why their turn ended - read back, they are told why they are at the back of the line)
                    snap["tickets"].append({"id": tk.id, "person": tk.person, "card": tk.card, "app": tk.app,
                                            "joined": now, "order": float(self.seq + extra), "passes": 0,
                                            "bumped_at": None, "saved_minutes": None, "missed": 0, "yields": [],
                                            "parked": False, "back": why})
                    continue
                snap["tickets"].append({"id": tk.id, "person": tk.person, "card": tk.card, "app": tk.app,
                                        "joined": tk.joined, "order": tk.order, "passes": tk.passes,
                                        "bumped_at": tk.bumped_at, "saved_minutes": tk.saved_minutes,
                                        "missed": tk.missed, "yields": sorted(tk.yields), "parked": tk.parked})
            snap["seq"] = self.seq + extra
            snap["left"] = [[p, c, round(v[0], 1), v[1]] for (p, c), v in left.items() if (p, c) not in back]
            for c in self.cards.values():
                t = c.turn
                if t is not None and t.drain is not None and t.drain["reason"] not in BUMP_KINDS:
                    pass                           # (ending for its own reasons: not first after a restart)
                elif t is not None:
                    if t.started is not None:
                        # (a turn draining toward the owner's use: its minutes as they were when it began to end -
                        # as _finish counts them)
                        end = t.drain["started"] if t.drain is not None else now
                        dl = self._deadline(t, end)
                        rem = (dl - end) if dl is not None else t.length - (end - t.started - t.paused_s)
                    else:
                        rem = t.length
                    # ("bump": why it was draining toward a hand-back - "given": the owner's Give turn, whose words its
                    # person hears as the line is read back, _load_line)
                    snap["turns"].append({"card": c.id, "person": t.person, "ticket": t.ticket, "kind": t.kind,
                                          "remaining_s": max(MINUTE, rem),
                                          "bump": t.drain["reason"] if t.drain is not None else None})
                if c.hold is not None and c.hold["kind"] in ("use_now", "gaming"):
                    snap["holds"][c.id] = dict(c.hold)
            # (The owner's Give turn while the turn before it still drains: it outlives a restart - _pick waits for
            # whom he gave it to; the one it bumped is a hand-back behind them.)
            snap["give_to"] = {c.id: c.give_to for c in self.cards.values() if c.give_to}
            # (Each card with a line: its door's ports - opened again at once after a restart, restored_doors - and its
            # name, for the words said as the line is read back.)
            snap["doors"] = {c.id: list(c.door) for c in self.cards.values()
                             if c.door is not None and self._has_line(c.id)}
            snap["names"] = {c.id: c.name for c in self.cards.values()
                             if self._has_line(c.id) or c.owner_kept is not None}
            # (The broken ComfyUI the owner's window holds - engine_kept_by_owner -: [engine port, its pid or None,
            # "offline" | "blip"]. Read back whatever the line's age - the host looks at the agent's engines once as it
            # starts, which clears it if that process has gone -, so a restart never lets a turn adopt it.)
            snap["owner_kept"] = {c.id: [c.owner_kept, c.owner_kept_pid, c.owner_kept_why] for c in self.cards.values()
                                  if c.owner_kept is not None}
            dirty, self.held_dirty = self.held_dirty, set()
            held = {k: [dict(s) for s in self.saved.get(k, [])] for k in dirty}
        try:
            _atomic_write(self._path(LINE_FILE), snap)
        except OSError as e:
            self.eff.log(f"share: couldn't save {LINE_FILE}: {e}")
        hdir = self._path(HELD_DIR)
        for (person, card_id), items in held.items():
            path = os.path.join(hdir, _held_name(person, card_id))
            try:
                if items:
                    os.makedirs(hdir, exist_ok=True)
                    _atomic_write(path, {"person": person, "card": card_id, "items": items})
                elif os.path.isfile(path):
                    os.remove(path)
            except OSError as e:
                self.eff.log(f"share: couldn't save saved pictures: {e}")

    def _load(self) -> None:
        """share.json, the saved pictures, and share_line.json when under LINE_MAX_AGE_S old: places come
        back "away" with RESTORE_CHECKIN_S to check in; whoever held a turn comes back first with their
        minutes."""
        if not self.home:
            return
        now = self.now()
        # Every field read back is checked (the files may be hand-edited or cut short); a bad record is
        # left out, a bad value falls back - one bad file never stops the host server or its clock.
        for part, name in ((self._load_settings, SETTINGS_FILE), (self._load_held, HELD_DIR),
                           (self._load_line, LINE_FILE)):
            try:
                part(now)
            except Exception as e:  # noqa: BLE001
                self.eff.log(f"share: {name} couldn't be read back ({type(e).__name__}: {e}); left out")
                if part == self._load_line:
                    self.tickets.clear()
                    for c in self.cards.values():
                        h = self._json_holds.get(c.id)          # (share.json's holds stand)
                        c.hold = dict(h) if h else None

    @staticmethod
    def _id_ok(v) -> bool:
        """A computer's or a ticket's id as this host makes them."""
        return isinstance(v, str) and bool(re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", v))

    @staticmethod
    def _card_ok(v) -> bool:
        """A card id (the agent's device id) - text, nothing more is assumed."""
        return isinstance(v, str) and 0 < len(v) <= 200

    def _load_settings(self, now) -> None:
        data = _read_json(self._path(SETTINGS_FILE), None)
        if not isinstance(data, dict):
            return
        self.settings, notes = load_settings(data.get("settings"))
        for n in notes:
            self.eff.log(n)
        ppl = data.get("people")
        if isinstance(ppl, dict):
            self.people = {str(k): load_person(v) for k, v in ppl.items() if re.fullmatch(r"[A-Za-z0-9_-]{1,64}", str(k))}
        pz = data.get("paused") if isinstance(data.get("paused"), dict) else {}

        def pause_of(v):
            # (A pause whose end can't be read stays on until the owner resumes: the safe reading.)
            if not isinstance(v, dict):
                return None
            until = _num(v.get("until"))
            if until is not None and until <= now:
                return None
            return {"since": _num(v.get("since")) or now, "until": until}
        self.paused_all = pause_of(pz.get("all"))
        cards = pz.get("cards") if isinstance(pz.get("cards"), dict) else {}
        for cid, v in cards.items():
            p = pause_of(v)
            if p is not None and self._card_ok(cid):
                self._card(cid, create=True).paused = p
        # (share.json has had the holds since round 13 - written at once on every owner change. When it has
        # them, they are the ones: the line file's, written up to PERSIST_DEBOUNCE_S later, may still have a
        # hold he has just given back - Done gaming, then a crash within 2 s.)
        self._json_holds_known = isinstance(data.get("holds"), dict)
        holds = data.get("holds") if isinstance(data.get("holds"), dict) else {}
        for cid, h in holds.items():
            h = self._hold_of(h, now)
            if h is not None and self._card_ok(cid):
                self._card(cid, create=True).hold = h
                self._json_holds[cid] = dict(h)

    def _hold_of(self, h, now):
        """A Use it now / Gaming hold read back from a file, or None (a timed one already over is none; a hold
        whose end can't be read is kept until the owner gives the card back - but the hold his own Stop of the
        card's engine took ("stopped"), older than USE_NOW_RESTORE_MAX_S, is none: the next day the card is
        shared again. A Use it now he chose "until I give it back" stays, however old)."""
        if not (isinstance(h, dict) and h.get("kind") in ("use_now", "gaming")):
            return None
        until = _num(h.get("until"))
        if until is not None and until <= now and h["kind"] == "use_now":
            return None
        since = _num(h.get("since"))
        if (h["kind"] == "use_now" and h.get("stopped") is True and until is None and since is not None
                and now - since > USE_NOW_RESTORE_MAX_S):
            return None
        # (A timed Gaming already over still comes back for its end: the hold_end step looks for a game once.)
        out = {"kind": h["kind"], "since": since or now, "until": until,
               "how": h.get("how") if h.get("how") in ("graceful", "now") else "graceful", "seen": True,
               "noticed": h.get("noticed") is True}
        if h["kind"] == "use_now" and h.get("stopped") is True:
            out["stopped"] = True
        return out

    def _load_held(self, now) -> None:
        hdir = self._path(HELD_DIR)
        if not os.path.isdir(hdir):
            return
        for fn in os.listdir(hdir):
            if not fn.endswith(".json"):
                continue
            d = _read_json(os.path.join(hdir, fn), None)
            if not isinstance(d, dict) or not isinstance(d.get("items"), list):
                continue
            if not (self._id_ok(d.get("person")) and isinstance(d.get("card"), str) and d.get("card")):
                continue
            key = (d["person"], d["card"])
            items = []
            for s in d["items"]:
                created = _num(s.get("created")) if isinstance(s, dict) else None
                if (created is None or not isinstance(s.get("body"), dict) or not isinstance(s.get("prompt_id"), str)
                        or not s["prompt_id"] or not now - created < HELD_KEEP_S):
                    continue
                attempts = _whole(s.get("attempts", 0), 0, 1000)
                items.append(dict(s, person=key[0], card=key[1], created=created,
                                  attempts=attempts if attempts is not None else 0,
                                  source=s.get("source") if s.get("source") in ("carry", "ready") else "carry"))
            items = items[:SAVED_PER_CARD]
            if items:
                self.saved[key] = items
            if len(items) != len(d["items"]):
                self.held_dirty.add(key)

    def _load_owner_kept(self, snap, saved_at, now) -> None:
        """(Loading) the broken ComfyUIs the owner's windows held as the host stopped (engine_kept_by_owner, persist):
        each card reads "error" again - no turn offered on it, no start adopting that process - and he is told again to
        close that window, until host.py's look at the agent's engines as it starts (owner_kept_ports) finds it gone.
        Read whatever the line file's age (up to OWNER_KEPT_KEEP_S)."""
        kept = snap.get("owner_kept") if isinstance(snap.get("owner_kept"), dict) else {}
        if not kept or not -LINE_CLOCK_SLACK_S <= now - saved_at < OWNER_KEPT_KEEP_S:
            return
        for cid, v in kept.items():
            if not (self._card_ok(cid) and isinstance(v, list) and len(v) == 3):
                continue
            port = _whole(v[0], 1, 65535)
            if port is None:
                continue
            pid = _whole(v[1], 1, 2 ** 32) if v[1] is not None else None
            why = v[2] if v[2] in ("offline", "blip") else "offline"
            c = self._card(cid, create=True)
            c.owner_kept, c.owner_kept_pid, c.owner_kept_why = port, pid, why
            name = c.name
            if isinstance(snap.get("names"), dict) and isinstance(snap["names"].get(cid), str) and c.name == c.id:
                name = snap["names"][cid][:200] or name
            text = (f"The {name} went offline while your own ComfyUI window had it open. Close that window so the next "
                    "turn starts a fresh ComfyUI." if why != "blip" else
                    f"Pictures on the {name} kept failing with a card error while your own ComfyUI window had it open. "
                    "Close that window so the next turn starts a fresh ComfyUI.")
            with self.lock:
                self._notice(OWNER_ID, "offline_window", cid, text, port=port, reason=why)

    def _load_line(self, now) -> None:
        snap = _read_json(self._path(LINE_FILE), None)
        saved_at = _num(snap.get("saved_at")) if isinstance(snap, dict) else None
        if saved_at is None:
            return
        self._load_owner_kept(snap, saved_at, now)
        # (A few seconds "from the future" are a clock that stepped back a little, or an older copy that
        # rounded the time up: still this line.)
        if not -LINE_CLOCK_SLACK_S <= now - saved_at < LINE_MAX_AGE_S:
            return
        self.rev = (_whole(snap.get("rev"), 0, 10 ** 12) or 1) + 1
        self.seq = _whole(snap.get("seq"), 0, 10 ** 12) or 0
        turns = {}
        given_from = []                             # [(card, person)]: turns the owner's Give turn was draining
        for x in snap.get("turns") if isinstance(snap.get("turns"), list) else []:
            if isinstance(x, dict) and isinstance(x.get("card"), str) and isinstance(x.get("person"), str):
                turns[(x["card"], x["person"])] = _num(x.get("remaining_s")) or MINUTE
                if x.get("bump") == "given":
                    given_from.append((x["card"], x["person"]))
        back = []                                   # [(ticket, why)]: places written "at the back" (persist)
        for x in snap.get("tickets") if isinstance(snap.get("tickets"), list) else []:
            if not (isinstance(x, dict) and self._id_ok(x.get("id")) and self._id_ok(x.get("person"))
                    and isinstance(x.get("card"), str) and x.get("card")):
                continue
            joined = _num(x.get("joined"))
            order = _num(x.get("order"))
            tk = Ticket(x["id"], x["person"], x["card"], _clean(x.get("app")) if isinstance(x.get("app"), str) else None,
                        joined if joined is not None else now, order if order is not None else float(self.seq + 1))
            tk.passes = _whole(x.get("passes", 0), 0, 1000) or 0
            tk.missed = _whole(x.get("missed", 0), 0, 1) or 0
            # (Minutes owed: a VIP's 3 × 120 min turn too - up to a day.)
            bumped_at, saved_minutes = _num(x.get("bumped_at")), _whole(x.get("saved_minutes"), 1, 1440)
            if saved_minutes is None:
                bumped_at = None                   # (a hand-back's place needs its minutes; minutes owed alone
            #                                        are a hand-back that missed its turn once, _missed)
            elif bumped_at is not None:
                # (A hand-back restored by an earlier restart kept that one's marker - saved_at - 1e6: it isn't
                # ahead of whoever held the card when this copy was written, who gets this restart's marker.)
                bumped_at = max(bumped_at, saved_at - 1e5)
            tk.bumped_at, tk.saved_minutes = bumped_at, saved_minutes
            tk.parked = x.get("parked") is True
            ys = x.get("yields")
            tk.yields = {y for y in ys if self._id_ok(y)} if isinstance(ys, list) else set()
            rem = turns.get((tk.card, tk.person))
            if rem is not None:
                tk.bumped_at = saved_at - 1e6       # (first: they held the card)
                tk.saved_minutes = min(1440, _mins(max(MINUTE, rem)))
            tk.state, tk.away_since = "away", now
            tk.last_seen = now - AWAY_S
            tk.drop_at = now + RESTORE_CHECKIN_S
            if self._ticket_of(tk.person, tk.card) is not None:
                continue                            # (one place per person per card)
            self.tickets[tk.id] = tk
            self._card(tk.card, create=True)
            if x.get("back") in ("done", "time", "idle", "left") and rem is None:
                back.append((tk, x["back"]))
        names = snap.get("names") if isinstance(snap.get("names"), dict) else {}
        for cid, nm in names.items():
            c = self.cards.get(cid)
            if c is not None and c.name == c.id and isinstance(nm, str) and 0 < len(nm) <= 200:
                c.name = nm                         # (until the cards are read: the words said below)
        doors = snap.get("doors") if isinstance(snap.get("doors"), dict) else {}
        for cid, v in doors.items():
            # (a door for a restored line: opened again at once, restored_doors)
            ports = [_whole(p, 1, 65535) for p in v] if isinstance(v, list) and len(v) == 2 else [None]
            if None not in ports and cid in self.cards and any(t.card == cid for t in self.tickets.values()):
                self.cards[cid].door = (ports[0], ports[1])
        gives = snap.get("give_to") if isinstance(snap.get("give_to"), dict) else {}
        for cid, p in gives.items():
            # (the owner's Give turn, made while the turn before it drained: only to someone whose place came back)
            if self._id_ok(p) and cid in self.cards and self._ticket_of(p, cid) is not None:
                self.cards[cid].give_to, self.cards[cid].give_wait = p, True
        for tk, why in back:
            # (Their turn was ending for their own reason as the host stopped; their saved pictures put them back in
            # line - at the back, as the end of that turn would have: they hear why, as they would have then.)
            name = self._card_name(tk.card)
            n = len(self.saved.get((tk.person, tk.card), []))
            first = {"done": f"You're done on the {name}.",
                     "time": f"Your turn on the {name} is over.",
                     "idle": f"Your turn on the {name} ended: you hadn't run anything for a while and someone was "
                             "waiting.",
                     "left": f"Your turn on the {name} ended because this computer stopped using it."}[why]
            rest = (f" You're back in line for your {_plural(n, 'saved picture')} — "
                    f"{'it runs' if n == 1 else 'they run'} first thing on your next turn." if n else
                    " You're back in line.")
            with self.lock:                         # (a notice wakes the long-polls: under the lock)
                self._notice(tk.person, "turn_ended", tk.card, first + rest, why=why, saved=n, back=True)
        holds = snap.get("holds") if isinstance(snap.get("holds"), dict) and not self._json_holds_known else {}
        for cid, h in holds.items():
            # (Only from a share.json older than the holds in it - _load_settings. A hold whose end can't be
            # read is kept until the owner gives the card back.)
            h = self._hold_of(h, now)
            if h is not None and self._card_ok(cid):
                self._card(cid, create=True).hold = h
        u = snap.get("usage")
        if isinstance(u, dict) and u.get("day") == self.usage["day"] and isinstance(u.get("seconds"), dict):
            self.usage["seconds"] = {str(k): _num(v) for k, v in u["seconds"].items()
                                     if _num(v) is not None and _num(v) >= 0}
        for x in snap.get("left") if isinstance(snap.get("left"), list) else []:
            # ([person, card, when] from an older copy - a Leave -, or [person, card, when, why])
            if (isinstance(x, list) and len(x) in (3, 4) and self._id_ok(x[0]) and isinstance(x[1], str)
                    and _num(x[2]) is not None and now - _num(x[2]) < LEFT_KEEP_S):
                why = x[3] if len(x) == 4 and x[3] in LEFT_WHYS else "leave"
                self.left[(x[0], x[1])] = (_num(x[2]), why)
        for cid, person in given_from:
            # (The turn his Give turn was draining as the host stopped: its person hadn't heard why yet - _finish says it
            # at the drain's end. They hear it now, as they would have then: given to whom, and their place after them,
            # counted on the line as it was read back.)
            c = self.cards.get(cid)
            tk = self._ticket_of(person, cid)
            if c is None or not c.give_to or c.give_to == person or tk is None or tk.saved_minutes is None:
                continue
            order = [x for x in self.line_order(cid, now) if x.person != c.give_to]
            pos = order.index(tk) + 1 if tk in order else 1
            where = "You're next after them" if pos <= 1 else f"You're {ordinal(pos)} in line after them"
            who = self._name(c.give_to) if self._s("show_names") == "names" else "someone else"
            with self.lock:                         # (a notice wakes the long-polls: under the lock)
                self._notice(person, "bumped", cid, f"The owner gave the {self._card_name(cid)} to {who}, so your turn "
                             f"is paused. {where}, with {_plural(tk.saved_minutes, 'minute')} still yours.",
                             by="owner", saved_minutes=tk.saved_minutes,
                             saved=len(self.saved.get((person, cid), [])), restored=True)

    # ------------------------------------------------------------------ the way out
    def in_use(self) -> bool:
        """Does anyone have a place in a line or a turn? (A restart of the host server "if idle" waits.)"""
        with self.lock:
            if not self.turns:
                return False
            return bool(self.tickets) or any(c.turn is not None for c in self.cards.values())

    def closing_notice(self) -> bool:
        """The host server is about to stop (the AI Suite closing, sharing turned off - docs 8.10): everyone
        with a place in line or a turn is told, while their long-polls can still carry it. True when
        anyone was. (shutdown() comes after: it keeps their pictures and writes the line down.)"""
        with self.lock:
            if self.closed or not self.turns:
                return False
            host = self.eff.host_name()
            who = {(tk.person, tk.card) for tk in self.tickets.values()}
            who |= {(c.turn.person, c.id) for c in self.cards.values() if c.turn is not None}
            sent = False
            for person, cid in sorted(who):
                if self._like_owner(person):
                    continue
                c = self.cards.get(cid)
                t = c.turn if c is not None else None
                mine = t is not None and t.person == person
                why = t.drain["reason"] if (mine and t.drain is not None) else None
                if why in ("leave", "forget", "off"):
                    continue                       # (they left, were unpaired, or the card isn't shared: nothing kept)
                have = self.saved.get((person, cid), [])
                n = len(have)
                if mine and c.port is not None and (why is None or self._drain_keeps(why)):
                    # (their pictures still in ComfyUI are kept on the way out too - shutdown - when the end of their
                    # turn would keep them; one already saved isn't counted twice)
                    ids = {s["prompt_id"] for s in have}
                    n += sum(1 for i, tg in c.jobs["running"] + c.jobs["pending"] if tg == person and i not in ids)
                # (A place is kept over a restart only when its computer checks in soon after - _load_line: the way to
                # keep it is said here, while their windows can still hear it. Only a place the restart keeps: a turn
                # ending for its person's own reason comes back - at the back - only for saved pictures, the owner's
                # End turn never; persist.)
                own = why is not None and why not in BUMP_KINDS + ("blocked",)
                # (... and never a place the owner took away while that turn drained - Remove: its ticket is gone)
                place = (not mine or t.ticket in self.tickets) and (not own or (n > 0 and why != "owner"))
                text = (f"{host} stopped sharing for now"
                        + (f" — your {_plural(n, 'saved picture')} {'is' if n == 1 else 'are'} kept" if n else "")
                        + (f". If it's back within {_plural(int(RESTORE_CHECKIN_S // 60), 'minute')}, open your app "
                           "again to keep your place." if place else "."))
                self._notice(person, "card_paused", cid, text, closing=True)
                sent = True
            if sent:
                self._bump()
            return sent

    def shutdown(self) -> None:
        """The host server is stopping (docs 5.2): every turn ends with its leftovers saved (pictures
        waiting in ComfyUI and the one running), the line is written down (holders come back first)."""
        with self.lock:
            work = []
            for c in self.cards.values():
                t = c.turn
                # (A turn already ending keeps what its drain would: nothing after a Leave - nor, with "Cancel
                # them", after Done, time up...)
                if (t is not None and c.port is not None and not self._like_owner(t.person)
                        and (t.drain is None or self._drain_keeps(t.drain["reason"]))):
                    work.append((c.id, c.port, t.person))
        for card_id, port, person in work:
            try:
                q = self.eff.queue(port)
                if not q:
                    continue
                pend = [it for it in q[1] if _tag(it) == person]
                run = [it for it in q[0] if _tag(it) == person]
                with self.lock:
                    now = self.now()
                    self._stash(person, card_id, pend, False, now)
                    self._stash(person, card_id, run, True, now)
                if pend:
                    self.eff.delete(port, [str(it[1]) for it in pend])
                for it in run:
                    self.eff.interrupt(port, str(it[1]))
            except Exception as e:  # noqa: BLE001
                self.eff.log(f"share: saving pictures on the way out failed: {e}")
        self.persist()
        with self.lock:
            self.closed = True
            self.changed.notify_all()


def _held_name(person, card_id) -> str:
    p = re.sub(r"[^A-Za-z0-9_-]", "_", str(person))[:64]
    return f"{p}.{hashlib.sha256(str(card_id).encode('utf-8')).hexdigest()[:8]}.json"


def _clean(s, limit: int = 60):
    if s is None:
        return None
    return re.sub(r"[\x00-\x1f\x7f]", "", str(s)).strip()[:limit] or None


def error_text(data) -> str:
    """"<exception type>: <exception message>" of a ComfyUI execution_error's data (a WebSocket message's,
    or a history entry's status message), cut to 2000 characters; "" when it has neither."""
    if not isinstance(data, dict):
        return ""
    parts = [str(data.get(k))[:1000] for k in ("exception_type", "exception_message")
             if isinstance(data.get(k), (str, int, float)) and str(data.get(k)).strip()]
    return ": ".join(parts)[:2000]


def history_error(entry) -> str:
    """The execution_error text (error_text) of one /history/<prompt id> entry whose picture failed, or ""."""
    st = entry.get("status") if isinstance(entry, dict) else None
    if not isinstance(st, dict) or st.get("status_str") != "error":
        return ""
    for m in st.get("messages") if isinstance(st.get("messages"), list) else []:
        if isinstance(m, (list, tuple)) and len(m) == 2 and m[0] == "execution_error":
            return error_text(m[1])
    return ""


# ============================================================================ the clock
class Clock:
    """The one timer thread: runs the board's due events, then sleeps until the next one (with
    nothing scheduled: no time-out at all)."""

    def __init__(self, board: Board):
        self.board = board
        self.cond = threading.Condition()
        self.woken = False
        self.closed = False
        self.thread = None
        board.wake = self.poke

    def poke(self) -> None:
        with self.cond:
            self.woken = True
            self.cond.notify_all()
        if self.thread is None and not self.closed:
            self.start()

    def start(self) -> None:
        with self.cond:
            if self.thread is not None or self.closed:
                return
            self.thread = threading.Thread(target=self._run, daemon=True, name="share-clock")
        self.thread.start()

    def close(self) -> None:
        with self.cond:
            self.closed = True
            self.cond.notify_all()

    def _run(self) -> None:
        overdue = 0
        hold_until = 0.0                  # (monotonic) no tick before this - however often it is woken
        while True:
            with self.cond:
                # Never more often than CLOCK_MIN_GAP_S (a burst of changes is looked at together), and
                # after a few looks at something that stays due, once a CLOCK_OVERDUE_S: waits that a
                # wake-up cuts short are waited out again.
                while not self.closed:
                    left = hold_until - time.monotonic()
                    if left <= 0:
                        break
                    self.cond.wait(left)
                if self.closed:
                    return
                self.woken = False
            last = time.monotonic()
            try:
                self.board.tick()
                due = _num(self.board.next_due())
                wait = None if due is None else max(0.0, min(due - self.board.now(), 3600.0))
            except Exception as e:  # noqa: BLE001 - the clock keeps going
                self.board.eff.log(f"share: clock step failed: {e}")
                wait = 5.0
            # Something still due right after its tick is a step that is under way elsewhere, or one
            # nothing consumes: a few quick looks, then at most one a second - the clock never spins.
            overdue = overdue + 1 if wait is not None and wait <= 0.0 else 0
            if overdue > 3:
                wait = CLOCK_OVERDUE_S
                hold_until = last + CLOCK_OVERDUE_S
            else:
                hold_until = last + CLOCK_MIN_GAP_S
            with self.cond:
                if self.closed:
                    return
                if self.woken:
                    continue
                if wait is None:
                    self.cond.wait()
                else:
                    self.cond.wait(wait + 0.005)


# ============================================================================ the watcher (4.5)
class EngineWatch:
    """One loopback WebSocket to an image engine (ws://<host>:<port>/ws?clientId=aihost-watch-<port>):
    every frame ComfyUI broadcasts on a queue change ("status") calls on_change(port); pings are
    answered; binary frames ignored. A dropped socket is reconnected once; if that fails, on_dead(port)
    and the board falls back to one-shot queue reads. An execution_error it hears also calls
    on_error(port, its exception type and message) - seldom: ComfyUI 0.45 sends those only to the socket
    that queued the picture, so the host reads a picture's error from its history once it has left the
    queue (host._watch_change); this is for a ComfyUI that broadcasts them."""

    def __init__(self, host: str, port: int, on_change, on_alive, log=None, on_error=None):
        self.host, self.port = host, int(port)
        self.on_change, self.on_alive = on_change, on_alive
        self.on_error = on_error
        self.log = log or (lambda s: None)
        self.closed = False
        self.sock = None
        self.thread = threading.Thread(target=self._run, daemon=True, name=f"share-watch-{port}")
        self.thread.start()

    def close(self) -> None:
        self.closed = True
        s = self.sock
        if s is not None:
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                s.close()
            except OSError:
                pass

    def _run(self) -> None:
        retried = False
        while not self.closed:
            began = time.monotonic()
            ok = self._session()
            if self.closed:
                break
            if not ok or (retried and time.monotonic() - began < 5):
                break
            retried = True
            time.sleep(0.5)
        if not self.closed:
            try:
                self.on_alive(self.port, False)
            except Exception:  # noqa: BLE001
                pass

    def _recv(self, s, n) -> bytes:
        out = b""
        while len(out) < n:
            d = s.recv(n - len(out))
            if not d:
                raise ConnectionError("closed")
            out += d
        return out

    def _send(self, s, op: int, payload: bytes = b"") -> None:
        mask = os.urandom(4)
        n = len(payload)
        head = bytes([0x80 | op]) + (bytes([0x80 | n]) if n < 126 else bytes([0x80 | 126]) + n.to_bytes(2, "big"))
        s.sendall(head + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(payload)))

    def _session(self) -> bool:
        """One connection: False when it never got a WebSocket, True when it had one (and it ended)."""
        try:
            s = socket.create_connection((self.host, self.port), timeout=5)
        except OSError:
            return False
        self.sock = s
        up = False
        try:
            key = base64.b64encode(os.urandom(16)).decode()
            s.sendall((f"GET /ws?clientId=aihost-watch-{self.port} HTTP/1.1\r\nHost: {self.host}:{self.port}\r\n"
                       f"Upgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Key: {key}\r\n"
                       "Sec-WebSocket-Version: 13\r\nUser-Agent: ai-host\r\n\r\n").encode("latin-1"))
            buf = b""
            while b"\r\n\r\n" not in buf and len(buf) < 65536:
                d = s.recv(4096)
                if not d:
                    return False
                buf += d
            head, _, rest = buf.partition(b"\r\n\r\n")
            parts = head.split(b"\r\n", 1)[0].split()
            if len(parts) < 2 or parts[1] != b"101":
                return False
            s.settimeout(None)
            up = True
            self.on_alive(self.port, True)
            self.on_change(self.port)
            pend = rest
            while not self.closed:
                while len(pend) < 2:
                    d = s.recv(65536)
                    if not d:
                        return True
                    pend += d
                b0, b1 = pend[0], pend[1]
                n, off = b1 & 0x7F, 2
                if n == 126:
                    while len(pend) < 4:
                        pend += self._recv(s, 4 - len(pend))
                    n, off = int.from_bytes(pend[2:4], "big"), 4
                elif n == 127:
                    while len(pend) < 10:
                        pend += self._recv(s, 10 - len(pend))
                    n, off = int.from_bytes(pend[2:10], "big"), 10
                if b1 & 0x80:
                    off += 4                     # (servers don't mask; skip one if it did)
                while len(pend) < off + n:
                    d = s.recv(min(1 << 20, off + n - len(pend)))
                    if not d:
                        return True
                    pend += d
                payload, pend = pend[off:off + n], pend[off + n:]
                op = b0 & 0x0F
                if op == 0x8:
                    try:
                        self._send(s, 0x8)
                    except OSError:
                        pass
                    return True
                if op == 0x9:
                    self._send(s, 0xA, payload[:125])
                    continue
                if op == 0x1:
                    try:
                        msg = json.loads(payload.decode("utf-8"))
                    except (UnicodeDecodeError, ValueError):
                        continue
                    if isinstance(msg, dict) and msg.get("type") == "execution_error" and self.on_error is not None:
                        data = msg.get("data") if isinstance(msg.get("data"), dict) else {}
                        try:
                            self.on_error(self.port, error_text(data), data.get("prompt_id"))
                        except Exception as e:  # noqa: BLE001 - the watcher keeps listening
                            self.log(f"share: a failed picture's error couldn't be looked at: {e}")
                    if isinstance(msg, dict) and msg.get("type") in ("status", "execution_start", "execution_success",
                                                                     "execution_interrupted", "execution_error",
                                                                     "execution_cached"):
                        self.on_change(self.port)
            return True
        except (OSError, ConnectionError, ValueError):
            return up
        finally:
            try:
                s.close()
            except OSError:
                pass
            self.sock = None
