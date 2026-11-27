"""Phase-2 unit tests for share.py (docs/gpu-sharing.md 9, phase 2): pick_next (owner / give / hand-back /
VIP passes / least used), the turn clock (no deadline until someone waits, the late joiner's grace, the
clock paused for owner pictures), wait estimates, the race cases (a submit just before / after the drain
starts, the owner's "right away" during a graceful drain, a double join, the show-up time against a late
connection), restoring the line from a snapshot under / over 10 minutes old, settings and the schema,
and a grep of every message for the words that trip Visual Builder and Bootleg Claude.

  D:\\ComfyUI_windows_portable\\python_embeded\\python.exe node\\tests\\test_phase2_share.py [-v]

A FAKE clock and fake effects (a tiny in-memory ComfyUI queue); work runs at once on the caller's
thread. No sockets, no processes, nothing outside a throwaway folder."""
from __future__ import annotations

import ast
import os
import re
import shutil
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
NODE = os.path.dirname(HERE)
for p in (HERE, NODE):
    if p not in sys.path:
        sys.path.insert(0, p)

import share  # noqa: E402

T0 = 1_800_000_000.0
M = 60.0
PORT = 9001


class Clock:
    def __init__(self):
        self.t = T0

    def __call__(self):
        return self.t

    def advance(self, s):
        self.t += s


class Eff(share.Effects):
    """An in-memory ComfyUI queue + records of every effect."""

    def __init__(self):
        self.running, self.pending, self.history = [], [], {}
        self.subs, self.deleted, self.interrupted, self.released, self.changed, self.cut_ = [], [], [], [], [], []
        self.ws = {}
        self.num = 0
        self.submit_status = 200
        self.names_ = {"host": {"name": "this host", "role": "admin"}}
        self.cards_ = [{"id": "gpu0", "name": "RTX 5070 Ti", "services": ["image"]},
                       {"id": "gpu1", "name": "RTX 4050", "services": ["image", "chat"]}]
        self.logs = []

    def add(self, cid, name):
        self.names_[cid] = {"name": name, "role": "user", "last_seen": None}

    def cards(self):
        return self.cards_

    def names(self):
        return dict(self.names_)

    def host_name(self):
        return "STUDIO-PC"

    def queue(self, port):
        return [list(i) for i in self.running], [list(i) for i in self.pending]

    def delete(self, port, ids):
        self.deleted += list(ids)
        self.pending = [i for i in self.pending if i[1] not in ids]
        return True

    def interrupt(self, port, pid):
        self.interrupted.append(pid)
        if self.running and self.running[0][1] == pid:
            self.history[pid] = "interrupted"
            self.running = []
        return True

    def submit(self, port, body):
        self.subs.append(body)
        if self.submit_status != 200:
            return self.submit_status, {"error": {"message": "Model not found"}}
        self.pending.append([body.get("number", 0), body["prompt_id"], body["prompt"], body.get("extra_data") or {},
                             ["9"]])
        return 200, {"prompt_id": body["prompt_id"], "number": body.get("number", 0)}

    def ws_ids(self, port, person):
        return list(self.ws.get(person, []))

    def next_number(self, port):
        self.num += 1
        return 10 ** 9 + self.num

    def cut(self, person, port=None):
        self.cut_.append(person)

    def release_engine(self, port):
        self.released.append(port)

    def engine_changed(self, port):
        self.changed.append(port)

    def log(self, text):
        self.logs.append(text)

    # the fake engine's own progress
    def run_next(self):
        if self.pending and not self.running:
            self.pending.sort(key=lambda i: i[0])
            self.running = [self.pending.pop(0)]

    def finish(self):
        if self.running:
            self.history[self.running[0][1]] = "success"
            self.running = []


def item(pid, person=None, number=10 ** 9):
    return [number, pid, {"1": {"class_type": "X"}}, {"aihost_person": person} if person else {}, ["9"]]


class Base(unittest.TestCase):
    PEOPLE = (("a", "Ann"), ("b", "Bob"), ("c", "Cat"), ("d", "Dan"), ("e", "Eve"), ("f", "Fay"))
    HOME = False

    def setUp(self):
        self.clock = Clock()
        self.eff = Eff()
        for cid, name in self.PEOPLE:
            self.eff.add(cid, name)
        self.home = tempfile.mkdtemp(prefix="share_p2_") if self.HOME else None
        self.b = self.board()
        self.b.engine_up("gpu0", PORT, PORT + 1000)

    def board(self):
        b = share.Board(self.eff, home=self.home, now=self.clock, spawn=lambda fn: fn(), turns=True)
        b.ensure_cards()
        return b

    def tearDown(self):
        if self.home:
            shutil.rmtree(self.home, ignore_errors=True)

    # helpers
    def join(self, cid, card="gpu0", adv=1.0, present=True):
        """cid gets in line; `present`: its window stays connected (else it goes "away" after AWAY_S)."""
        self.clock.advance(adv)
        s, j = self.b.join(cid, card)
        self.assertEqual(s, 200, j)
        if present and (cid, card) not in self.b.conns:
            self.b.conn(cid, card, +1)
        return j

    def holder(self, card="gpu0"):
        t = self.b.cards[card].turn
        return t.person if t else None

    def state(self, card="gpu0"):
        return self.b._state(self.b.cards[card], self.clock())

    def order(self, card="gpu0"):
        return [t.person for t in self.b.line_order(card)]

    def set(self, **kw):
        s, j = self.b.put_settings(kw)
        self.assertEqual(s, 200, j)

    def vip(self, *cids):
        for cid in cids:
            s, j = self.b.put_person(cid, {"vip": True})
            self.assertEqual(s, 200, j)

    def start(self, cid, card="gpu0"):
        """The person's window connects (first admitted request starts the turn)."""
        d = self.b.admit(cid, card, "html")
        self.assertEqual(d.kind, "allow", d)

    def finish_turn(self, card="gpu0"):
        """End the current turn now (the holder is done)."""
        t = self.b.cards[card].turn
        s, j = self.b.done(t.person, card)
        self.assertEqual(s, 200, j)

    def picks(self, n, card="gpu0"):
        """Who gets the card, turn after turn (each takes it and is done at once)."""
        out = []
        for _ in range(n):
            h = self.holder(card)
            if h is None:
                break
            out.append(h)
            self.start(h, card)
            self.finish_turn(card)
        return out


# ============================================================================ pick_next (2.5)
class PickNext(Base):
    def test_table(self):
        """Table-driven: (joins in order, VIPs, settings, bumped person) -> the order of turns."""
        cases = [
            ("first come", "abc", "", {}, None, list("abc")),
            ("VIPs ahead, passes capped at 2", "abdef", "def", {}, None, list("deab") + ["f"]),
            ("vip_max_pass 0: VIPs only win ties", "abd", "d", {"vip_max_pass": 0}, None, list("abd")),
            ("VIP first anyway when nobody is passed", "dab", "d", {}, None, list("dab")),
            ("vip_ahead off", "abd", "d", {"vip_ahead": False}, None, list("abd")),
            ("VIPs among themselves: first come", "def", "def", {}, None, list("def")),
            ("hand-back first (beats VIPs)", "abdc", "d", {}, "c", list("cdab")),
        ]
        for name, joins, vips, settings, bumped, want in cases:
            with self.subTest(name):
                self.setUp()
                self.vip(*vips)
                if settings:
                    self.set(**settings)
                # someone holds the card first, so everyone below waits in line
                self.eff.add("h", "Holder")
                self.join("h")
                self.start("h")
                for cid in joins:
                    self.join(cid)
                if bumped:
                    tk = self.b._ticket_of(bumped, "gpu0")
                    tk.bumped_at, tk.saved_minutes = self.clock(), 4
                self.finish_turn()
                got = self.picks(len(want))
                self.assertEqual(got, want)
                self.tearDown()

    def test_vip_passes_counted_and_shown(self):
        self.join("h")
        self.start("h")
        for cid in "abde":
            self.join(cid)
        self.vip("d", "e")
        self.assertEqual(self.order(), list("deab"), "predicted order (positions) already shows the passes")
        self.finish_turn()
        self.assertEqual(self.holder(), "d")
        self.assertEqual([self.b._ticket_of(x, "gpu0").passes for x in "ab"], [1, 1])

    def test_least_used_today(self):
        self.set(line_order="least_used")
        self.join("h")
        self.start("h")
        self.join("a")
        self.join("b")
        self.b.usage["seconds"]["a"] = 40 * M
        self.assertEqual(self.order(), ["b", "a"])
        self.set(line_order="first")
        self.assertEqual(self.order(), ["a", "b"])

    def test_give_turn_and_owner_first(self):
        self.join("h")
        self.start("h")
        self.join("a")
        self.join("b")
        tb = self.b._ticket_of("b", "gpu0").id
        s, j = self.b.admin_action({"action": "give_turn", "ticket": tb})
        self.assertEqual(s, 200, j)
        # the holder's turn drains (graceful), then the given person goes first; the holder comes back first
        self.assertEqual(self.holder(), "b")
        self.assertEqual(self.b.cards["gpu0"].turn.kind, "given")
        self.assertEqual(self.order()[0], "h", "the holder who was moved aside comes back first (hand-back)")
        # Counts as me: never in a line, always let in
        s, j = self.b.put_person("c", {"counts_as_me": True})
        self.assertEqual(s, 200, j)
        s, j = self.b.join("c", "gpu0")
        self.assertEqual((j["state"], j["ticket"]), ("active", None))
        self.assertEqual(self.b.admit("c", "gpu0", "submit").kind, "allow")
        self.assertEqual(self.b.submit_begin("c", "gpu0"), ("allow", None, False), "tagged, not renumbered")

    def test_one_card_each_and_blocked(self):
        self.b.engine_up("gpu1", PORT + 1, PORT + 1001)
        self.join("a", "gpu0")
        self.start("a", "gpu0")
        self.join("b", "gpu0")
        self.join("a", "gpu1")
        self.assertIsNone(self.holder("gpu1"), "someone waits: a can't hold two cards")
        s, j = self.b.leave("b", card_id="gpu0")
        self.assertEqual(self.holder("gpu1"), "a", "nobody else waits any more")
        # a blocked person keeps the place but isn't picked, and is refused at the door
        self.join("c", "gpu1")
        s, j = self.b.put_person("c", {"blocked_until": "hour"})
        self.assertEqual(s, 200, j)
        self.assertEqual(self.b.admit("c", "gpu1", "html").kind, "refuse")
        self.assertIn("paused your use until", self.b.admit("c", "gpu1", "html").text)
        self.assertIn("c", self.eff.cut_, "a blocked computer's connections are cut")
        self.assertIsNotNone(self.b._ticket_of("c", "gpu1"))


# ============================================================================ the turn clock (2.6)
class TurnClock(Base):
    def setUp(self):
        super().setUp()
        self.set(idle_minutes=0)                    # (the idle rule has its own tests below)

    def test_no_deadline_until_someone_waits_then_grace(self):
        self.join("a")
        self.start("a")
        t = self.b.cards["gpu0"].turn
        self.clock.advance(30 * M)
        self.b.tick()
        self.assertIsNone(t.deadline, "nobody waits: no deadline, never cut off")
        self.assertEqual(self.state(), "in_use")
        self.join("b")
        # a has used more than its 15 minutes: a short grace, not an instant cut (warn 2 -> 2 minutes)
        self.assertAlmostEqual(t.deadline - self.clock(), 2 * M, delta=1)
        self.assertEqual(self.b.etas(self.b.cards["gpu0"])[self.b._ticket_of("b", "gpu0").id], [0, 5])
        # b leaves: the deadline goes again
        self.b.leave("b", card_id="gpu0")
        self.assertIsNone(t.deadline)

    def test_deadline_from_start_warning_and_hand_on(self):
        self.join("a")
        self.start("a")
        start = self.clock()
        self.join("b", adv=5 * M)
        t = self.b.cards["gpu0"].turn
        self.assertAlmostEqual(t.deadline, start + 15 * M, delta=0.01)
        self.clock.t = t.deadline - 2 * M
        self.b.tick()
        self.assertEqual(self.state(), "ending")
        n = self.b.notices["a"][-1]
        self.assertEqual((n["kind"], n["minutes_left"], n["next"]), ("turn_ending", 2, "Bob"))
        self.assertEqual(n["text"], "2 minutes left on the RTX 5070 Ti. Bob is next.")
        self.clock.t = t.deadline + 0.01
        self.b.tick()
        self.assertEqual(self.holder(), "b")
        self.assertEqual(self.state(), "ready")
        self.assertEqual(self.b.notices["b"][-1]["kind"], "your_turn")
        self.assertIn("It's your turn on the RTX 5070 Ti! Start within 2:00", self.b.notices["b"][-1]["text"])

    def test_clock_pauses_for_owner_pictures(self):
        self.join("a")
        self.start("a")
        self.join("b", adv=1 * M)
        t = self.b.cards["gpu0"].turn
        d0 = t.deadline
        self.clock.advance(2 * M)
        self.b.queue_seen(PORT, [item("own-1")], [])          # the owner's own picture (untagged)
        self.assertIsNotNone(t.pause_since)
        self.clock.advance(4 * M)
        self.b.tick()
        self.assertEqual(self.holder(), "a")
        self.b.queue_seen(PORT, [], [])
        self.assertIsNone(t.pause_since)
        self.assertAlmostEqual(t.deadline, d0 + 4 * M, delta=0.01, msg="the 4 owner minutes are added back")
        self.assertAlmostEqual(t.paused_s, 4 * M, delta=0.01)

    def test_idle_hand_on_only_while_someone_waits(self):
        self.set(idle_minutes=3)
        self.join("a")
        self.start("a")
        self.clock.advance(10 * M)
        self.b.tick()
        self.assertEqual(self.holder(), "a", "nobody waits: idle doesn't matter")
        self.join("b")
        self.clock.advance(30)                      # (a's grace deadline is 2 minutes away)
        self.b.tick()
        # (round 17, critic evening P3-4: idle counts from when someone could take the card - a holder quiet while
        # nobody waited gets the whole idle time from b's join)
        self.assertEqual(self.holder(), "a", "a was cut the moment b joined")
        self.clock.advance(3 * M)
        self.b.tick()
        self.assertEqual(self.holder(), "b", "idle 3 minutes while someone waits: the card goes on")
        n = [x for x in self.b.notices["a"] if x["kind"] == "turn_ended"][-1]
        self.assertTrue(n["text"].startswith("You hadn't run anything for 3 minutes and someone was waiting, "
                                             "so the card went to Bob."), n)

    def test_idle_waits_for_a_running_picture(self):
        self.set(idle_minutes=3)
        self.join("a")
        self.start("a")
        self.b.submit_begin("a", "gpu0")
        tid = self.b.cards["gpu0"].turn.id
        self.eff.pending.append(item("p1", "a"))
        self.b.submit_end("gpu0", tid, True)
        self.eff.run_next()
        self.join("b")
        self.clock.advance(4 * M)
        self.b.tick()
        self.assertEqual(self.holder(), "a", "its picture still runs")

    def test_show_up_time_and_missed(self):
        self.join("h")
        self.start("h")
        self.join("a")
        self.join("b")
        self.finish_turn()
        self.assertEqual(self.holder(), "a")
        self.clock.advance(2 * M + 1)
        self.b.tick()
        self.assertEqual(self.holder(), "b", "a missed it: the next person")
        missed = [n for n in self.b.notices["a"] if n["kind"] == "missed"]
        self.assertEqual(missed[-1]["text"], "You missed your turn, so you've moved back one place.")
        self.assertEqual(self.order(), ["a"])
        self.clock.advance(2 * M + 1)
        self.b.tick()                                           # b misses too, a gets it again
        self.assertEqual(self.holder(), "a")
        self.clock.advance(2 * M + 1)
        self.b.tick()
        self.assertIsNone(self.b._ticket_of("a", "gpu0"), "the second miss: out of the line")


class Presence(Base):
    def test_absent_holder_turn_ends(self):
        """8.1: no connection and no long-poll for HOLDER_ABSENT_S, nothing queued or saved: the turn ends."""
        self.join("a", present=False)
        self.start("a")
        self.b.conn("a", "gpu0", +1)
        self.b.conn("a", "gpu0", -1)                  # its window closed (no engine-stop: a crash)
        self.clock.advance(share.HOLDER_ABSENT_S - 1)
        self.b.tick()
        self.assertEqual(self.holder(), "a")
        self.clock.advance(2)
        self.b.tick()
        self.assertIsNone(self.holder())
        self.assertEqual(self.b.notices["a"][-1]["why"], "left")

    def test_absent_holder_with_a_running_picture_keeps_it(self):
        self.join("a", present=False)
        self.start("a")
        self.eff.running = [item("r1", "a")]
        self.b.conn("a", "gpu0", +1)
        self.b.conn("a", "gpu0", -1)
        self.clock.advance(share.HOLDER_ABSENT_S + 1)
        self.b.tick()
        self.assertEqual(self.holder(), "a", "its picture still runs")
        self.eff.finish()
        self.clock.advance(share.HOLDER_ABSENT_S + 1)
        self.b.tick()
        self.assertIsNone(self.holder())

    def test_waiting_person_away_then_dropped(self):
        self.join("h")
        self.start("h")
        self.join("a", present=False)
        self.clock.advance(share.AWAY_S + 1)
        self.b.tick()
        self.assertEqual(self.b._ticket_of("a", "gpu0").state, "away")
        self.b.seen("a")
        self.assertEqual(self.b._ticket_of("a", "gpu0").state, "waiting", "back within 10 minutes")
        self.clock.advance(share.AWAY_S + 1)
        self.b.tick()
        self.clock.advance(share.DROP_AWAY_S + 1)
        self.b.tick()
        self.assertIsNone(self.b._ticket_of("a", "gpu0"))

    def test_unpaired_person_forgotten_saved_kept(self):
        self.join("h")
        self.start("h")
        self.join("a")
        self.b.save_picture("a", "gpu0", {"prompt": {}, "prompt_id": "s1"})
        self.b.forget("a")
        self.assertIsNone(self.b._ticket_of("a", "gpu0"))
        self.assertEqual(len(self.b.saved[("a", "gpu0")]), 1, "kept a day, in case it is paired again")
        self.b.forget("h")
        self.assertIsNone(self.holder())


# ============================================================================ wait estimates (2.7)
class Estimates(Base):
    def test_ranges(self):
        self.join("a")
        self.start("a")
        self.join("b", adv=3 * M)          # a's deadline: start + 15 min, 12 left
        self.join("c")
        e = self.b.etas(self.b.cards["gpu0"])
        tb, tc = self.b._ticket_of("b", "gpu0").id, self.b._ticket_of("c", "gpu0").id
        self.assertEqual(e[tb], [0, 15], "idle on: a could hand on at once; at most 12 min (+ 3 to let a last "
                                         "picture finish) -> 15")
        # (round 16, TEST critic saturday P3-7: with "let it finish" on, each turn ahead may run finish_max_minutes
        # (3) longer - the upper bound counts it)
        self.assertEqual(e[tc], [15, 35], "plus b's typical 15, at most 15 + 2 to show up + 3 to finish")
        self.set(idle_minutes=0)
        e = self.b.etas(self.b.cards["gpu0"])
        self.assertEqual(e[tb], [10, 15], "idle off: the rest of a's typical turn")
        # the owner holding the card: no estimate
        self.b.owner_action({"card": "gpu0", "action": "use_now", "how": "now"})
        self.assertEqual(set(map(str, self.b.etas(self.b.cards["gpu0"]).values())), {"None"})
        self.assertEqual(share.eta_text([10, 20]), "about 10–20 min")


# ============================================================================ races (phase 2 tests)
class Races(Base):
    def _hold_with_waiter(self):
        self.join("a")
        self.start("a")
        self.join("b")
        return self.b.cards["gpu0"].turn

    def test_submit_just_before_draining_is_saved_not_lost(self):
        t = self._hold_with_waiter()
        kind, tid, _r = self.b.submit_begin("a", "gpu0")            # admitted ... (in flight)
        self.assertEqual(kind, "allow")
        self.b.done("a", "gpu0")                                    # ... and the turn ends 1 ms later
        self.assertEqual(t.drain["step"], "inflight", "the drain waits for the submit admitted just before")
        self.eff.pending.append(item("late-1", "a"))                # it reaches ComfyUI
        self.b.submit_end("gpu0", tid, True)
        self.assertEqual(self.holder(), "b")
        self.assertEqual([s["prompt_id"] for s in self.b.saved[("a", "gpu0")]], ["late-1"])
        self.assertEqual(self.eff.pending, [], "taken out of ComfyUI's queue")
        self.assertIsNotNone(self.b._ticket_of("a", "gpu0"), "saved pictures: back in line by itself")

    def test_submit_just_after_draining_is_saved(self):
        t = self._hold_with_waiter()
        self.eff.running = [item("r1", "a")]
        self.b.done("a", "gpu0")                                    # graceful: r1 finishes first
        self.assertEqual(t.drain["step"], "running")
        self.assertEqual(self.b.submit_begin("a", "gpu0")[0], "save", "1 ms after: saved, not run")
        s, ans = self.b.save_picture("a", "gpu0", {"prompt": {}, "prompt_id": "after-1"})
        self.assertEqual((s, ans["number"], ans["aihost"]["saved"]), (200, -1, True))
        self.eff.finish()
        self.b.queue_seen(PORT, [], [])
        self.assertEqual(self.holder(), "b")
        self.assertIn("after-1", [s["prompt_id"] for s in self.b.saved[("a", "gpu0")]])

    def test_submit_during_own_drain_saved_even_without_get_ready(self):
        """4.3: the holder's own draining turn is view_only with submits saved, whatever get_ready says;
        someone else waiting with get_ready off gets the plain refusal instead."""
        self.set(get_ready=False)
        t = self._hold_with_waiter()
        self.eff.running = [item("r1", "a")]
        self.b.done("a", "gpu0")
        self.assertEqual(t.drain["step"], "running")
        self.assertEqual(self.b.submit_begin("a", "gpu0")[0], "save")
        kind, msg, details = self.b.submit_begin("b", "gpu0")
        self.assertEqual(kind, "refuse")
        self.assertIn("It isn't your turn on the RTX 5070 Ti yet.", msg)
        self.assertIn("Your picture wasn't run.", details)

    def test_owner_right_away_during_graceful_drain(self):
        self.join("a")
        self.start("a")
        self.join("b")
        t = self.b.cards["gpu0"].turn
        self.eff.running = [item("r1", "a")]
        self.eff.pending = [item("p1", "a")]
        self.b.done("a", "gpu0")
        self.assertEqual((t.drain["how"], t.drain["step"]), ("graceful", "running"))
        s, j = self.b.owner_action({"card": "gpu0", "action": "use_now", "how": "now"})
        self.assertEqual(s, 200, j)
        self.assertEqual(self.eff.interrupted, ["r1"], "switched to now: stopped by its id")
        saved = [x["prompt_id"] for x in self.b.saved[("a", "gpu0")]]
        self.assertIn("p1", saved)
        self.assertEqual(len(saved), 2, "the interrupted one saved under a fresh id")
        self.assertNotIn("r1", saved)
        self.assertEqual(self.state(), "owner")
        self.assertIsNone(self.holder())

    def test_double_join(self):
        j1 = self.join("a")
        j2 = self.join("a")
        self.assertEqual(j1["ticket"]["id"], j2["ticket"]["id"])
        self.assertEqual(len([t for t in self.b.tickets.values() if t.person == "a"]), 1)

    def test_show_up_timeout_against_late_connection(self):
        self.join("h")
        self.start("h")
        self.join("a")
        self.finish_turn()
        t = self.b.cards["gpu0"].turn
        self.clock.t = t.ready_by - 0.001
        self.assertEqual(self.b.admit("a", "gpu0", "ws").kind, "allow", "just in time")
        self.assertIsNotNone(t.started)
        # the other order: the time ran out (no tick yet) - the late connection doesn't win
        self.setUp()
        self.join("h")
        self.start("h")
        self.join("a")
        self.join("b")
        self.finish_turn()
        t = self.b.cards["gpu0"].turn
        self.clock.t = t.ready_by + 0.001
        d = self.b.admit("a", "gpu0", "ws")
        self.assertEqual(d.kind, "view", d)
        self.assertEqual(self.holder(), "b")

    def test_saved_pictures_resubmitted_same_id_newest_socket(self):
        self.join("h")
        self.start("h")
        self.join("a")
        s, ans = self.b.save_picture("a", "gpu0", {"prompt": {"1": {}}, "prompt_id": "keep-me", "client_id": "x"})
        self.assertEqual(s, 200, ans)
        self.assertEqual(ans["aihost"]["text"], "Saved — it starts by itself on your turn (1st in line).")
        self.eff.ws["a"] = ["aihost-a-new", "aihost-a-old"]
        self.b.conn("a", "gpu0", +1, ws=True)
        self.finish_turn()
        self.assertEqual(self.holder(), "a")
        sub = self.eff.subs[-1]
        self.assertEqual((sub["prompt_id"], sub["client_id"], sub["extra_data"]["aihost_person"]),
                         ("keep-me", "aihost-a-new", "a"))
        self.assertGreaterEqual(sub["number"], 10 ** 9)
        self.assertIsNotNone(self.b.cards["gpu0"].turn.started, "the saved picture started the turn")
        # one ComfyUI now refuses: dropped, and the person is told why
        self.eff.pending = []                       # (keep-me ran)
        self.b.done("a", "gpu0")
        self.assertIsNone(self.holder())
        self.join("c")
        self.start("c")
        self.join("b")
        self.b.save_picture("b", "gpu0", {"prompt": {}, "prompt_id": "bad-1"})
        self.eff.submit_status = 400
        self.finish_turn()
        self.assertEqual(self.holder(), "b")
        self.clock.advance(31)                      # (no window of b's: sent after SAVED_WS_WAIT_S)
        self.b.tick()
        self.assertEqual(self.b.saved.get(("b", "gpu0")), [])
        self.assertEqual(self.b.notices["b"][-1]["text"], "1 saved picture couldn't run again: Model not found.")


# ============================================================================ the owner (4.8)
class Owner(Base):
    def test_use_now_bumps_with_owed_minutes_then_give_back(self):
        self.join("a")
        self.start("a")
        self.join("b", adv=5 * M)                 # a: deadline start + 15 -> 10 min left
        self.eff.running = [item("r1", "a")]
        s, j = self.b.owner_action({"card": "gpu0", "action": "use_now", "how": "after_job"})
        self.assertEqual(s, 200, j)
        self.assertEqual(j["affected"], [{"name": "Ann", "what": "bumped, 10 min saved"}])
        self.assertEqual(self.state(), "draining", "after their current picture")
        self.eff.finish()
        self.b.queue_seen(PORT, [], [])
        self.assertEqual(self.state(), "owner")
        tk = self.b._ticket_of("a", "gpu0")
        self.assertEqual((tk.state, tk.saved_minutes), ("waiting", 10))
        self.assertEqual(self.b.notices["a"][-1]["text"], "The owner needed the RTX 5070 Ti, so your turn is "
                         "paused. You're first when it's back, with 10 minutes still yours.")
        self.assertEqual(self.order(), ["a", "b"], "the bumped person stays first")
        s, j = self.b.owner_action({"card": "gpu0", "action": "give_back"})
        self.assertEqual((self.holder(), self.b.cards["gpu0"].turn.kind), ("a", "hand_back"))
        self.assertAlmostEqual(self.b.cards["gpu0"].turn.length, 10 * M)
        self.assertTrue(self.b.notices["a"][-1]["text"].startswith("The card's back — your turn continues (10 min)"))

    def test_owner_take_after_job_on_presence(self):
        self.set(owner_take="after_job", owner_hold_minutes=2)
        self.join("a")
        self.start("a")
        self.b.queue_seen(PORT, [item("own-1")], [])       # the owner ran a picture directly
        self.assertEqual(self.state(), "owner", "nothing of a's ran: drained at once, the card is the owner's")
        self.b.queue_seen(PORT, [], [])
        self.clock.advance(2 * M - 1)
        self.b.tick()
        self.assertEqual(self.state(), "owner", "kept owner_hold_minutes after the owner's last picture")
        self.clock.advance(2)
        self.b.tick()
        self.assertEqual(self.holder(), "a", "back to a, first")

    def test_default_owner_first_cuts_nothing(self):
        self.join("a")
        self.start("a")
        self.b.queue_seen(PORT, [item("own-1")], [])
        self.assertEqual((self.holder(), self.state()), ("a", "in_use"))

    def test_gaming_ends_turns_and_frees_the_engine(self):
        self.join("a")
        self.start("a")
        self.eff.running = [item("r1", "a")]
        self.eff.pending = [item("p1", "a")]
        s, j = self.b.owner_action({"card": "gpu0", "action": "gaming"})
        self.assertEqual(s, 200, j)
        self.assertEqual(self.eff.interrupted, ["r1"], "game_action default: stopped right away, saved")
        self.assertEqual(len(self.b.saved[("a", "gpu0")]), 2)
        self.assertEqual(self.eff.released, [PORT], "guests off, the host's lease back")
        self.b.engine_down(PORT)
        self.assertEqual(self.state(), "gaming")
        j = self.join("b")
        self.assertEqual(j["state"], "waiting", "joins wait: nothing starts while gaming")
        code, ans = self.b.engine_start_check("b", "gpu0")
        self.assertEqual(code, 409)
        self.assertEqual(ans["error"], "The owner is using the RTX 5070 Ti right now. You're 2nd in line (no estimate).")
        self.set(tell_gaming=True)
        self.assertTrue(self.b.engine_start_check("b", "gpu0")[1]["error"].startswith("The owner is gaming on"))
        self.b.owner_action({"card": "gpu0", "action": "give_back"})
        self.assertEqual(self.holder(), "a", "the bumped person first")

    def test_pause_lets_turns_finish(self):
        self.join("a")
        self.start("a")
        self.join("b")
        s, j = self.b.owner_action({"card": "all", "action": "pause"})
        self.assertEqual(s, 200, j)
        self.assertEqual(self.holder(), "a", "the current turn carries on")
        self.assertEqual(self.b.notices["b"][-1]["kind"], "card_paused")
        self.finish_turn()
        self.assertEqual((self.holder(), self.state()), (None, "paused"))
        self.assertIsNotNone(self.b.chat_refusal("b"))
        self.b.owner_action({"card": "all", "action": "resume"})
        self.assertEqual(self.holder(), "b")
        # a timed pause ends by itself
        self.b.owner_action({"card": "gpu1", "action": "pause", "until": "minutes", "minutes": 30})
        self.assertEqual(self.b._state(self.b.cards["gpu1"], self.clock()), "paused")
        self.clock.advance(30 * M + 1)
        self.b.tick()
        self.assertEqual(self.b._state(self.b.cards["gpu1"], self.clock()), "free")


class OddPaths(Base):
    def test_card_unassigned_hold_unused_hold_notice_counts_as_me(self):
        # a card taken out of the image cards (8.11): its line dissolves with a notice
        self.join("a", "gpu1")
        self.join("b", "gpu1")
        self.eff.cards_ = [c for c in self.eff.cards_ if c["id"] != "gpu1"]
        self.b.ensure_cards(force=True)
        self.assertIsNone(self.b._ticket_of("b", "gpu1"))
        self.assertIn("isn't shared any more", self.b.notices["b"][-1]["text"])
        self.assertNotIn("gpu1", [c["id"] for c in self.b.view("a")["cards"]])
        # Use it now where the owner never shows up: ends after USE_NOW_IDLE_S, with an owner notice
        self.join("c")
        self.b.owner_action({"card": "gpu0", "action": "use_now"})
        self.join("d")
        self.clock.advance(share.HOLD_NOTICE_S + 1)
        self.b.tick()
        self.assertEqual(self.b.notices["host"][-1]["kind"], "waiting_on_your_hold")
        self.assertRegex(self.b.notices["host"][-1]["text"], r"has waited 10 min for the RTX 5070 Ti you're holding\. Give it back\?")
        self.clock.advance(share.USE_NOW_IDLE_S)
        self.b.tick()
        self.assertEqual(self.b.notices["host"][-1]["kind"], "hold_ended")
        self.assertIsNotNone(self.holder(), "back to sharing")
        # a "counts as me" computer's window is the owner's presence (owner_take after_job bumps the holder)
        self.set(owner_take="after_job")
        h = self.holder()
        self.start(h)
        self.b.put_person("e", {"counts_as_me": True})
        self.b.conn("e", "gpu0", +1, ws=True)
        self.assertEqual(self.state(), "owner")
        self.b.conn("e", "gpu0", -1, ws=True)
        self.clock.advance(2 * M + 1)
        self.b.tick()
        self.assertEqual(self.holder(), h, "the bumped person first again")
        # views of every kind of card don't break
        for who, owner in (("host", True), ("a", False), ("e", False)):
            self.assertIn("cards", self.b.view(who, owner))
        self.assertEqual(self.b.me("e")["counts_as_me"], True)


# ============================================================================ restore (6.2)
class Restore(Base):
    HOME = True

    def _snapshot(self):
        self.join("a")
        self.start("a")
        self.join("b", adv=3 * M)                   # a: 12 minutes left
        self.b.save_picture("b", "gpu0", {"prompt": {}, "prompt_id": "s1"})
        self.b.persist()

    def test_under_ten_minutes(self):
        self._snapshot()
        self.clock.advance(5 * M)
        b2 = self.board()
        b2.engine_up("gpu0", PORT, PORT + 1000)
        ta, tb = b2._ticket_of("a", "gpu0"), b2._ticket_of("b", "gpu0")
        self.assertEqual((ta.state, tb.state), ("away", "away"))
        self.assertEqual(ta.saved_minutes, 12, "the holder comes back first with its minutes")
        self.assertEqual([s["prompt_id"] for s in b2.saved[("b", "gpu0")]], ["s1"])
        b2.seen("a")
        with b2.lock:
            b2._pick(b2.cards["gpu0"])
        self.assertEqual((b2.cards["gpu0"].turn.person, b2.cards["gpu0"].turn.kind), ("a", "hand_back"))
        # b never checks in: gone after RESTORE_CHECKIN_S
        self.clock.advance(share.RESTORE_CHECKIN_S + 1)
        b2.tick()
        self.assertIsNone(b2._ticket_of("b", "gpu0"))

    def test_over_ten_minutes(self):
        self._snapshot()
        self.clock.advance(10 * M + 1)
        b2 = self.board()
        self.assertEqual(b2.tickets, {}, "too old: the line starts empty")
        self.assertEqual([s["prompt_id"] for s in b2.saved[("b", "gpu0")]], ["s1"], "saved pictures are kept 24 h")

    def test_settings_people_and_bad_values(self):
        self.set(turn_minutes=20, message="Gaming after 9 pm")
        self.vip("a")
        b2 = self.board()
        self.assertEqual((b2.settings["turn_minutes"], b2._vip("a")), (20, True))
        with open(os.path.join(self.home, "share.json"), "w", encoding="utf-8") as f:
            f.write('{"settings": {"access": "wide open", "turn_minutes": 7, "get_ready": "yes"}, '
                    '"people": {"a": {"vip": "maybe", "blocked_until": "soon"}}}')
        b3 = self.board()
        self.assertEqual(b3.settings["access"], "nobody", "unreadable access: the safe choice")
        self.assertEqual(b3.settings["turn_minutes"], 15)
        self.assertIs(b3.settings["get_ready"], True)
        self.assertEqual((b3._vip("a"), b3.people["a"]["blocked_until"]), (False, "manual"))


# ============================================================================ settings + schema
class SettingsAndSchema(Base):
    def test_schema_lists_every_option(self):
        keys = [i["key"] for g in share.schema() for i in g["items"]]
        with open(os.path.join(NODE, "..", "docs", "gpu-sharing.md"), encoding="utf-8") as f:
            doc = f.read()
        sec3 = doc[doc.index("## 3. Modes and settings"):doc.index("### 3.5 Fixed rules")]
        listed = re.findall(r"^\| `([a-z_]+)` \|", sec3, re.M)
        self.assertGreater(len(listed), 50)
        self.assertEqual(sorted(set(listed) - set(keys)), [], "every §3 option is in the schema")
        for g in share.schema():
            self.assertTrue({"group", "title", "folded", "items"} <= set(g))
            for i in g["items"]:
                self.assertTrue({"key", "label", "help", "type", "choices", "min", "max", "default", "active"} <= set(i))
                self.assertIn(i["type"], ("bool", "choice", "int", "minutes", "text", "list"))
        groups = [g["group"] for g in share.schema()]
        self.assertEqual(groups[:2], ["basics", "people"])
        inactive = {i["key"] for g in share.schema() for i in g["items"] if not i["active"]}
        for k in ("bookings", "game_guard", "hours", "daily_minutes", "any_card", "private_pictures", "fair_batch"):
            self.assertIn(k, inactive)

    def test_put_rules(self):
        s, j = self.b.put_settings({"turn_minutes": 7})
        self.assertEqual((s, j["key"]), (400, "turn_minutes"))
        s, j = self.b.put_settings({"bookings": False})
        self.assertEqual(s, 400)
        self.assertIn("isn't available on this host yet", j["error"])
        s, j = self.b.put_settings({"bookings": True, "turn_minutes": 20})
        self.assertEqual(s, 200, "an inactive option sent back unchanged is fine")
        s, j = self.b.put_settings({"access": "ask"})
        self.assertEqual((s, j["key"]), (400, "access"))
        s, j = self.b.put_settings({"vip_turn_x": 1.5, "idle_minutes": 0, "message": "hi"})
        self.assertEqual(s, 200, j)
        pub = self.b.settings_view(False)
        self.assertNotIn("owner_take", pub["settings"])
        self.assertNotIn("people", [g["group"] for g in pub["schema"]])


# ============================================================================ words
TRAP_VB = re.compile(r"busy|try again in a moment", re.I)
TRAP_CHAT = re.compile(r"\bthink|\btools?\b", re.I)


def _sentences(path):
    """Every string literal in a file that reads like a sentence (has a space), docstrings left out."""
    with open(path, encoding="utf-8") as f:
        tree = ast.parse(f.read())
    docs = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.ClassDef, ast.AsyncFunctionDef)):
            b = node.body
            if b and isinstance(b[0], ast.Expr) and isinstance(getattr(b[0], "value", None), ast.Constant):
                docs.add(id(b[0].value))
    out = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docs and " " in node.value:
            out.append((node.lineno, node.value))
    return out


class Words(Base):
    def test_no_trap_words_in_messages(self):
        for name in ("share.py", "host.py"):
            for line, s in _sentences(os.path.join(NODE, name)):
                with self.subTest(f"{name}:{line}"):
                    self.assertIsNone(TRAP_VB.search(s), s)
                    self.assertIsNone(TRAP_CHAT.search(s), s)

    def test_live_messages(self):
        """The words people actually get (refusals, waits, notices, the engine-start 409)."""
        texts = []
        self.join("a")
        self.start("a")
        self.join("b")
        texts.append(self.b.engine_start_check("c", "gpu0"))
        self.b.owner_action({"card": "gpu0", "action": "gaming"})
        texts.append(self.b.engine_start_check("b", "gpu0"))
        self.b.put_person("c", {"can_use": "pictures"})
        self.b.put_person("d", {"blocked_until": "manual"})
        texts += [self.b.chat_refusal("c"), self.b.chat_refusal("d"), self.b.admit("d", "gpu0", "html").text]
        self.b.put_settings({"access": "nobody"})
        texts += [self.b.chat_refusal("e"), self.b.join("e", "gpu0")]
        texts += [n["text"] for ns in self.b.notices.values() for n in ns]
        flat = str(texts)
        self.assertIsNone(TRAP_VB.search(flat), flat)
        self.assertIsNone(TRAP_CHAT.search(flat), flat)


if __name__ == "__main__":
    unittest.main(verbosity=2)
