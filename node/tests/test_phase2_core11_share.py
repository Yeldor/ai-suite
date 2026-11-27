"""Phase-2 core fixes, round 11 (share.py): one test per defect fixed from the phase-2 test reports
("TEST core" D1-D16 and note b, "TEST ui-seam" 1/3/5/6, Card.error, the let_next_go owed minutes, the
"kept their place" wording). Each test fails on share.py.bak11 (the copy from before these fixes); the
few marked GUARD pass on both and keep behaviour that must not change.

  D:\\ComfyUI_windows_portable\\python_embeded\\python.exe node\\tests\\test_phase2_core11_share.py [-v]

A FAKE clock and fake effects (test_phase2_share's), except the two Clock tests, which run the real
clock thread for about a second each. No sockets, no processes, nothing outside a throwaway folder."""
from __future__ import annotations

import json
import os
import sys
import threading
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
NODE = os.path.dirname(HERE)
for p in (HERE, NODE):
    if p not in sys.path:
        sys.path.insert(0, p)

import share  # noqa: E402
from test_phase2_share import Base, Eff, M, PORT, T0, item  # noqa: E402


def kinds(notices):
    return [n["kind"] for n in notices]


# ============================================================================ D2: the clock never spins
class ClockSpin(unittest.TestCase):
    def setUp(self):
        self.saved = {k: getattr(share, k) for k in ("MINUTE", "AWAY_S")}

    def tearDown(self):
        for k, v in self.saved.items():
            setattr(share, k, v)

    def _count_ticks(self, b, seconds=1.0):
        ticks = []
        orig = b.tick
        b.tick = lambda: (ticks.append(1), orig())[1]
        clk = share.Clock(b)
        clk.start()
        try:
            time.sleep(seconds)
        finally:
            clk.close()
        return len(ticks)

    def test_d2_no_spin_while_a_drain_step_waits_on_a_slow_engine(self):
        """TEST core D2: a graceful drain past finish_max while its step waits on a slow GET /queue: the
        clock must not re-fire the same overdue event (it measured 194 ticks and threads a second)."""
        share.MINUTE = 0.05
        eff = Eff()
        eff.add("a", "Ann")
        eff.add("b", "Bob")
        spawned = []

        def spawn(fn):
            spawned.append(1)
            threading.Thread(target=fn, daemon=True).start()
        b = share.Board(eff, home=None, spawn=spawn, turns=True)
        b.ensure_cards()
        b.engine_up("gpu0", PORT, PORT + 1000)
        b.put_settings({"finish": "let_finish", "finish_max_minutes": 1, "idle_minutes": 0})
        b.join("a", "gpu0")
        b.conn("a", "gpu0", +1)
        b.admit("a", "gpu0", "html")
        b.join("b", "gpu0")
        b.conn("b", "gpu0", +1)
        eff.running = [item("pa", "a")]
        release = threading.Event()
        calls = []

        def slow_queue(port):
            calls.append(1)
            if len(calls) >= 2:              # (the snapshot answers; the graceful look hangs)
                release.wait(3.0)
            return [list(i) for i in eff.running], [list(i) for i in eff.pending]
        eff.queue = slow_queue
        b.done("a", "gpu0")
        time.sleep(0.2)
        before = len(spawned)
        try:
            n = self._count_ticks(b, 1.0)
        finally:
            release.set()
        self.assertLess(n, 20, f"the clock ticked {n} times (and started {len(spawned) - before} threads) in 1 s")

    def test_d2_guard_an_event_nothing_consumes_is_looked_at_once_a_second(self):
        """The clock's own guard: an event that stays due after its tick (a step under way elsewhere, a
        record nothing consumes) is looked at a few times, then at most once a second."""
        share.AWAY_S = 0
        eff = Eff()
        eff.add("a", "Ann")
        eff.add("h", "Hal")
        b = share.Board(eff, home=None, turns=True)
        b.ensure_cards()
        b.engine_up("gpu0", PORT, PORT + 1000)
        b.join("h", "gpu0")
        b.conn("h", "gpu0", +1)
        b.admit("h", "gpu0", "html")
        b.join("a", "gpu0")                  # (no connection: its "away" look is due at once)
        b._due = lambda kind, ref, now: None  # (nothing consumes it)
        n = self._count_ticks(b, 1.0)
        self.assertLess(n, 20, f"{n} ticks in 1 s for one event that stays due")


# ============================================================================ D2 / D3 / D11 / D16 (fake clock)
class ClockEvents(Base):
    def test_d2_no_drain_event_while_its_step_runs(self):
        self.set(finish="let_finish", finish_max_minutes=1, idle_minutes=0)
        self.join("a")
        self.start("a")
        self.join("b")
        self.eff.running = [item("pa", "a")]
        self.b.done("a", "gpu0")
        t = self.b.cards["gpu0"].turn
        self.assertEqual(t.drain["step"], "running")
        t.drain["busy"] = True                        # (a step is waiting on the engine)
        self.clock.advance(2 * M)
        with self.b.lock:
            ev = [e for e in self.b._events(self.clock()) if e[1] == "drain"]
        self.assertEqual(ev, [], "a drain step is running: nothing of that drain may be due")

    def test_d11_window_closing_wakes_the_clock(self):
        self.join("a")
        self.start("a")
        self.join("b")
        woke = []
        self.b.wake = lambda: woke.append(1)
        self.b.conn("a", "gpu0", -1)
        self.assertIsNotNone(self.b.cards["gpu0"].turn.absent_next)
        self.assertTrue(woke, "absent_next was set without waking the clock")

    def test_d3_one_failing_event_doesnt_stop_the_others(self):
        self.join("h")
        self.start("h")
        self.join("a", present=False)                 # away after AWAY_S (first)
        until = T0 + share.AWAY_S + 60
        s, j = self.b.put_person("c", {"blocked_until": until})
        self.assertEqual(s, 200, j)
        orig = self.b._due

        def bad(kind, ref, now):
            if kind == "away":
                raise ValueError("a bad record")
            return orig(kind, ref, now)
        self.b._due = bad
        self.clock.t = until                          # (both due: a's away look first, then c's block ends)
        self.b.tick()
        self.assertIsNone(self.b.people["c"]["blocked_until"], "the block that ran out after it wasn't lifted")
        self.assertTrue(any("failed" in x for x in self.eff.logs), self.eff.logs)

    def test_d16_same_cards_move_no_rev_and_looking_reads_no_cards(self):
        saved = share.CARDS_TTL
        share.CARDS_TTL = 0
        try:
            rev = self.b.rev
            self.b.ensure_cards()
            self.assertEqual(self.b.rev, rev, "the same cards read again woke every long-poll")
            calls = []
            orig = self.eff.cards
            self.eff.cards = lambda: (calls.append(1), orig())[1]
            self.b.state("a")
            self.b.state("a", since=0, wait=0)
            self.assertEqual(calls, [], "a look at the state ran the agent's `gpus` (nvidia-smi)")
            self.eff.cards_[0]["name"] = "RTX 5070 Ti SUPER"
            self.b.ensure_cards()
            self.assertGreater(self.b.rev, rev, "a renamed card is a change")
        finally:
            share.CARDS_TTL = saved


# ============================================================================ D3: files read back
class Files(Base):
    HOME = True

    def write(self, name, obj):
        path = os.path.join(self.home, name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(obj, f)

    def test_d3_bad_saved_picture_file_doesnt_stop_the_host(self):
        self.write(os.path.join("share_held", "a.12345678.json"), {"person": "a", "card": "gpu0", "items": [
            {"prompt_id": "x", "body": {}, "created": "yesterday"},
            {"prompt_id": "y", "body": {"prompt": {}}, "created": T0, "attempts": "two"}]})
        b2 = self.board()                             # (raised ValueError: the host couldn't start)
        got = b2.saved[("a", "gpu0")]
        self.assertEqual([s["prompt_id"] for s in got], ["y"], "the good picture kept, the bad one left out")
        self.assertEqual(got[0]["attempts"], 0)

    def test_d3_bad_ticket_values_fall_back(self):
        self.write("share_line.json", {
            "version": 1, "saved_at": self.clock(), "rev": 5, "seq": 3,
            "tickets": [{"id": "t_1", "person": "a", "card": "gpu0", "joined": self.clock(), "order": 1,
                         "bumped_at": "soon", "saved_minutes": "lots", "app": 12},
                        {"id": "t_2", "person": "b", "card": "gpu0", "joined": self.clock(), "order": 2,
                         "bumped_at": 5.0, "saved_minutes": 3}],
            "turns": [], "holds": {}})
        b2 = self.board()
        b2.engine_up("gpu0", PORT, PORT + 1000)
        b2.conn("a", "gpu0", +1)
        b2.admit("a", "gpu0", "html")                 # (raised TypeError on every admit)
        b2.etas(b2.cards["gpu0"])
        ta, tb = b2._ticket_of("a", "gpu0"), b2._ticket_of("b", "gpu0")
        self.assertEqual((ta.bumped_at, ta.saved_minutes, ta.app), (None, None, None))
        # (round 16, TEST core 5: a hand-back's marker older than saved_at - 1e5 - an earlier restart's - is
        # brought up to that, so it isn't ahead of whoever held the card when this copy was written)
        self.assertEqual((tb.bumped_at, tb.saved_minutes), (self.clock() - 1e5, 3))

    def test_d3_bad_hold_until_keeps_the_clock_going(self):
        self.write("share_line.json", {
            "version": 1, "saved_at": self.clock(), "rev": 5, "seq": 0, "tickets": [], "turns": [],
            "holds": {"gpu0": {"kind": "use_now", "since": self.clock(), "until": "later", "how": 7}}})
        b2 = self.board()
        due = b2.next_due()
        b2.tick()                                     # (raised TypeError on every tick)
        self.assertTrue(due is None or isinstance(due, float), repr(due))
        h = b2.cards["gpu0"].hold
        self.assertEqual((h["until"], h["how"]), (None, "graceful"), "kept as the owner's hold, until given back")

    def test_d3_guard_restore_still_restores(self):
        """GUARD: a good snapshot comes back as before (holder first with its minutes, everyone away)."""
        self.join("a")
        self.start("a")
        self.join("b", adv=3 * M)
        self.b.persist()
        self.clock.advance(M)
        b2 = self.board()
        self.assertEqual([t.person for t in b2.line_order("gpu0")], ["a", "b"])
        self.assertEqual(b2._ticket_of("a", "gpu0").saved_minutes, 12, "15 min from its start, 3 used")


# ============================================================================ who goes next
class Picks(Base):
    def test_d4_one_card_each_free_card_goes_when_the_other_turn_ends(self):
        self.b.engine_up("gpu1", PORT + 1, PORT + 1001)
        self.join("a")
        self.start("a")
        self.join("b")
        self.join("a", "gpu1")
        self.assertIsNone(self.holder("gpu1"), "one card each: a waits while b waits")
        self.finish_turn("gpu0")
        self.assertEqual(self.holder("gpu0"), "b")
        self.assertEqual(self.holder("gpu1"), "a", "a holds nothing now: the free gpu1 must go to a")

    def test_d4_one_card_each_after_the_only_waiter_is_dropped(self):
        self.set(idle_minutes=0, turn_minutes=60)
        self.b.engine_up("gpu1", PORT + 1, PORT + 1001)
        self.join("a")
        self.start("a")
        self.join("b", present=False)
        self.join("a", "gpu1")
        self.assertIsNone(self.holder("gpu1"))
        self.clock.advance(share.AWAY_S + 1)
        self.b.tick()
        self.clock.advance(share.DROP_AWAY_S + 1)
        self.b.tick()
        self.assertIsNone(self.b._ticket_of("b", "gpu0"))
        self.assertEqual(self.holder("gpu1"), "a", "nobody waits behind a any more")

    def test_d9_least_used_ties_count_as_passes(self):
        for c, n in (("v1", "V1"), ("v2", "V2"), ("v3", "V3"), ("r", "R")):
            self.eff.add(c, n)
        self.set(line_order="least_used", vip_max_pass=1)
        self.vip("v1", "v2", "v3")
        self.join("a")
        self.start("a")
        self.join("r")
        for v in ("v1", "v2", "v3"):
            self.join(v)
        order = self.order()
        self.assertLessEqual(order.index("r") + 1, 2, f"R passed by more than 1 VIP: {order}")

    def test_d9_guard_vip_max_pass_zero_is_ties_only(self):
        """GUARD: 0 passes - VIPs only win ties (first come: a regular who came first goes first)."""
        self.eff.add("v", "Vee")
        self.set(vip_max_pass=0)
        self.vip("v")
        self.join("a")
        self.start("a")
        self.join("r")
        self.join("v")
        self.assertEqual(self.order(), ["r", "v"])

    def test_d14_restored_place_keeps_its_check_in_time(self):
        self.HOME = True
        import tempfile
        import shutil
        self.home = tempfile.mkdtemp(prefix="share_c11_")
        try:
            self.b = self.board()
            self.b.engine_up("gpu0", PORT, PORT + 1000)
            self.join("a")
            self.start("a")
            self.join("b")
            self.b.persist()
            self.clock.advance(30)
            b2 = self.board()
            b2.engine_up("gpu0", PORT, PORT + 1000)
            b2.conn("b", "gpu0", +1)
            # (round 15, critic P2-2: the card waits for A, whose turn was restored - B checking in first
            # doesn't take it; test_phase2_core15_share RestoredHolderKeepsTheCard)
            self.assertEqual(b2.admit("b", "gpu0", "html").kind, "view")
            self.assertIsNone(b2.cards["gpu0"].turn)
            self.clock.advance(M)
            b2.tick()
            self.assertIsNotNone(b2._ticket_of("a", "gpu0"), "a dropped 1 min after the restart (5 to check in)")
            self.clock.advance(share.RESTORE_CHECKIN_S)
            b2.tick()
            self.assertIsNone(b2._ticket_of("a", "gpu0"), "never checked in: gone after its check-in time")
            t = b2.cards["gpu0"].turn
            self.assertEqual(t.person if t else None, "b", "B gets the card once A's check-in time is over")
        finally:
            shutil.rmtree(self.home, ignore_errors=True)
            self.home = None


# ============================================================================ the turn clock
class TurnClock(Base):
    def setUp(self):
        super().setUp()
        self.set(turn_minutes=15, warn_minutes=2, idle_minutes=0)

    def dl(self):
        t = self.b.cards["gpu0"].turn
        d = self.b._deadline(t, self.clock())
        return None if d is None else round((d - T0) / M, 3)

    def test_d12_owner_picture_running_when_the_first_person_joins(self):
        self.clock.t = T0 - 1
        self.join("a", adv=1)                         # T0
        self.start("a")
        self.clock.t = T0 + 5 * M
        self.b.queue_seen(PORT, [item("own1")], [])
        self.clock.t = T0 + 10 * M - 1
        self.join("b")                                # T0 + 10 min
        self.clock.t = T0 + 20 * M
        self.b.queue_seen(PORT, [], [])
        self.assertEqual(self.dl(), 30.0, "5 min used before the owner's picture, 10 left after it ended at 20")

    def test_d12_guard_grace_for_a_late_joiner(self):
        """GUARD: no pause - a late joiner's grace is now + max(warn, 1) minutes (2.6)."""
        self.clock.t = T0 - 1
        self.join("a", adv=1)
        self.start("a")
        self.clock.t = T0 + 20 * M - 1
        self.join("b")
        self.assertEqual(self.dl(), 22.0)

    def test_d13_paused_card_with_a_turn_gives_no_estimate(self):
        self.join("a")
        self.start("a")
        self.join("b")
        self.b.owner_action({"card": "gpu0", "action": "pause"})
        self.assertEqual(list(self.b.etas(self.b.cards["gpu0"]).values()), [None])

    def test_d15_timed_pause_of_everything_leaves_a_cards_own_pause(self):
        self.b.owner_action({"card": "gpu0", "action": "pause"})
        self.b.owner_action({"card": "all", "action": "pause", "until": "minutes", "minutes": 60})
        self.join("a", "gpu1")
        self.clock.advance(61 * M)
        self.b.tick()
        self.assertIsNone(self.b.paused_all)
        self.assertIsNotNone(self.b.cards["gpu0"].paused, "the card's own pause went with the timed one")
        self.assertEqual(self.holder("gpu1"), "a", "the other card is shared again")
        self.b.owner_action({"card": "all", "action": "resume"})
        self.assertIsNone(self.b.cards["gpu0"].paused, "the owner's own Resume all lifts every pause")


# ============================================================================ ending turns, owner actions
class Ends(Base):
    def setUp(self):
        super().setUp()
        self.set(turn_minutes=15, idle_minutes=0, finish="let_finish", finish_max_minutes=3)

    def test_d6_use_now_during_a_leave_drain_doesnt_bring_the_leaver_back(self):
        self.join("a")
        self.start("a")
        self.join("b")
        self.eff.running = [item("pa", "a")]
        self.assertEqual(self.b.leave("a", card_id="gpu0")[0], 200)
        s, j = self.b.owner_action({"card": "gpu0", "action": "use_now", "how": "now"})
        self.assertEqual(s, 200, j)
        self.assertIsNone(self.b._ticket_of("a", "gpu0"), "a left, yet is back first in line")
        self.assertEqual(j["affected"], [{"name": "Ann", "what": "their turn was already ending"}])

    def test_d6_use_now_during_a_done_drain_isnt_a_bump(self):
        self.join("a")
        self.start("a")
        self.join("b")
        self.eff.running = [item("pa", "a")]
        self.b.done("a", "gpu0")
        self.b.owner_action({"card": "gpu0", "action": "use_now", "how": "after_job"})
        self.eff.running = []
        self.b.queue_seen(PORT, [], [])
        tk = self.b._ticket_of("a", "gpu0")
        self.assertTrue(tk is None or tk.saved_minutes is None, "a was done, yet got minutes owed")

    def test_d6_use_now_during_a_time_drain_isnt_a_bump(self):
        self.set(turn_minutes=5, warn_minutes=0)
        self.join("a")
        self.start("a")
        self.join("b")
        self.eff.running = [item("pa", "a")]
        self.clock.advance(5 * M + 1)
        self.b.tick()
        self.assertEqual(self.b.cards["gpu0"].turn.drain["reason"], "time")
        self.b.owner_action({"card": "gpu0", "action": "use_now", "how": "now"})
        tk = self.b._ticket_of("a", "gpu0")
        self.assertIsNotNone(tk, "its stopped picture is saved: back in line at the end")
        self.assertEqual((tk.bumped_at, tk.saved_minutes), (None, None), "its time was up: nothing owed")

    def test_d6_guard_bump_kinds_switch(self):
        """GUARD: a turn draining for Gaming that the owner then takes with Use it now stays a bump."""
        self.join("a")
        self.start("a")
        self.join("b")
        self.eff.running = [item("pa", "a")]
        self.set(game_action="let_finish")
        self.b.owner_action({"card": "gpu0", "action": "gaming"})
        self.b.owner_action({"card": "gpu0", "action": "use_now", "how": "now"})
        tk = self.b._ticket_of("a", "gpu0")
        self.assertIsNotNone(tk.saved_minutes)

    def test_d7_owner_remove_on_the_holder_with_leftovers_isnt_undone(self):
        self.join("a")
        self.start("a")
        self.join("b")
        self.eff.pending = [item("pa2", "a")]
        ta = self.b._ticket_of("a", "gpu0").id
        self.assertEqual(self.b.admin_action({"action": "remove", "ticket": ta})[0], 200)
        self.assertIsNone(self.b._ticket_of("a", "gpu0"), "removed by the owner, back in line by itself")

    def test_d8_leave_with_stop_now_keeps_no_saved_picture(self):
        self.set(finish="stop_now")
        self.join("a")
        self.start("a")
        self.join("b")
        self.eff.running = [item("pa", "a")]
        self.assertEqual(self.b.leave("a", card_id="gpu0")[0], 200)
        self.assertEqual(self.eff.interrupted, ["pa"])
        self.assertEqual(self.b.saved.get(("a", "gpu0"), []), [], "a left, yet its stopped picture was kept")

    def test_d8_guard_stop_now_for_time_keeps_the_stopped_picture(self):
        """GUARD: 'Stop it right away (saved for their next turn)' - a turn whose time is up keeps it."""
        self.set(finish="stop_now", turn_minutes=5, warn_minutes=0)
        self.join("a")
        self.start("a")
        self.join("b")
        self.eff.running = [item("pa", "a")]
        self.clock.advance(5 * M + 1)
        self.b.tick()
        self.assertEqual(self.eff.interrupted, ["pa"])
        self.assertEqual(len(self.b.saved.get(("a", "gpu0"), [])), 1)

    def test_d5_overflow_past_the_saved_limit_is_told(self):
        self.join("a")
        self.start("a")
        self.join("b")
        n = share.SAVED_PER_CARD + 3
        self.eff.pending = [item(f"p{i}", "a", 10 ** 9 + i) for i in range(n)]
        self.b.done("a", "gpu0")
        self.assertEqual(len(self.b.saved[("a", "gpu0")]), share.SAVED_PER_CARD)
        ended = [x for x in self.b.notices["a"] if x["kind"] == "turn_ended"][-1]
        self.assertIn("3 waiting pictures couldn't be kept", ended["text"])

    def test_d5_holder_submits_count_against_jobs_per_person(self):
        self.set(jobs_per_person=2)
        self.join("a")
        self.start("a")
        ans = self.b.submit_begin("a", "gpu0", 2)
        self.assertEqual(ans[0], "too_many", ans)
        self.assertIn("the most this host takes from one computer", ans[1])
        self.assertNotRegex(ans[1].lower(), r"busy|try again in a moment")
        kind, turn, renumber = self.b.submit_begin("a", "gpu0", 1)
        self.assertEqual((kind, renumber), ("allow", True))
        self.b.submit_end("gpu0", turn, True)

    def test_kept_their_place_for_a_turn_that_hadnt_started(self):
        self.join("a")                                # (ready: it hasn't started)
        self.join("b")
        s, j = self.b.owner_action({"card": "gpu0", "action": "use_now", "how": "now"})
        self.assertEqual(s, 200, j)
        self.assertEqual(j["affected"], [{"name": "Ann", "what": "kept their place"}])

    def test_kept_their_place_guard_started_turn_is_bumped_with_minutes(self):
        """GUARD: a started turn still reads "bumped, N min saved"."""
        self.join("a")
        self.start("a")
        self.join("b", adv=M - 1)
        self.clock.advance(6 * M)
        s, j = self.b.owner_action({"card": "gpu0", "action": "use_now", "how": "now"})
        self.assertEqual(j["affected"], [{"name": "Ann", "what": "bumped, 9 min saved"}])


# ============================================================================ D10: let the next person go
class LetGo(Base):
    def test_d10_a_vip_ends_up_behind(self):
        self.eff.add("v", "Vee")
        self.vip("v")
        self.join("a")
        self.start("a")
        self.join("b")
        self.join("v")
        self.assertEqual(self.order(), ["v", "b"])
        s, j = self.b.let_next_go("v", self.b._ticket_of("v", "gpu0").id)
        self.assertEqual((s, j["position"]), (200, 2), j)
        self.assertEqual(self.order(), ["b", "v"])
        self.finish_turn()
        self.assertEqual(self.holder(), "b", "the pick honours it")
        self.start("b")
        self.finish_turn()
        self.assertEqual(self.holder(), "v")

    def test_d10_owed_minutes_stay_with_their_person(self):
        self.join("a")
        self.start("a")
        self.join("b")
        self.b.owner_action({"card": "gpu0", "action": "use_now", "how": "now"})
        ta = self.b._ticket_of("a", "gpu0")
        owed = ta.saved_minutes
        self.assertIsNotNone(owed)
        s, j = self.b.let_next_go("a", ta.id)
        self.assertEqual(s, 200, j)
        tb = self.b._ticket_of("b", "gpu0")
        self.assertEqual((tb.saved_minutes, tb.bumped_at), (None, None), "b now holds a's owed minutes")
        self.assertEqual(ta.saved_minutes, owed)
        self.assertEqual(self.order(), ["b", "a"])

    def test_d10_guard_twice_in_a_row(self):
        """GUARD: letting the next person go first twice moves one place each time."""
        self.join("h")
        self.start("h")
        for c in "abcd":
            self.join(c)
        ta = self.b._ticket_of("a", "gpu0").id
        self.assertEqual(self.b.let_next_go("a", ta)[1]["position"], 2)
        self.assertEqual(self.b.let_next_go("a", ta)[1]["position"], 3)
        self.assertEqual(self.order(), ["b", "c", "a", "d"])


# ============================================================================ ui-seam 1: leaving sticks
class Leaving(Base):
    def test_ui1_leave_isnt_undone_by_the_next_request(self):
        self.join("h")
        self.start("h")
        self.join("a")
        self.assertEqual(self.b.leave("a", card_id="gpu0")[0], 200)
        for cls in ("read", "html", "ws", "submit", "mutate"):
            d = self.b.admit("a", "gpu0", cls)
            self.assertNotEqual(d.kind, "allow", cls)
            self.assertIsNone(self.b._ticket_of("a", "gpu0"), f"a {cls} request put a back in line")
        d = self.b.admit("a", "gpu0", "html")
        self.assertEqual(d.kind, "wait")
        self.assertIn("You left the line", d.text)
        self.assertEqual(self.b.submit_begin("a", "gpu0")[0], "refuse")
        self.assertEqual(self.b.act("a", "gpu0", "rejoin")["ok"], True)
        self.assertIsNotNone(self.b._ticket_of("a", "gpu0"), "Get back in line works")
        self.b.leave("a", card_id="gpu0")
        self.b.join("a", "gpu0")
        self.assertIsNotNone(self.b._ticket_of("a", "gpu0"), "joining again works")

    def test_ui1_owner_remove_isnt_undone_by_the_waiting_page(self):
        self.join("h")
        self.start("h")
        self.join("c")
        tc = self.b._ticket_of("c", "gpu0").id
        self.assertEqual(self.b.admin_action({"action": "remove", "ticket": tc})[0], 200)
        self.b.admit("c", "gpu0", "html")
        self.assertIsNone(self.b._ticket_of("c", "gpu0"))

    def test_ui1_reads_never_join_a_walk_in(self):
        self.join("h")
        self.start("h")
        self.assertEqual(self.b.admit("w", "gpu0", "read").kind, "view")
        self.assertIsNone(self.b._ticket_of("w", "gpu0"), "a look took a place in line")
        self.b.admit("w", "gpu0", "html")
        self.assertIsNotNone(self.b._ticket_of("w", "gpu0"), "GUARD: ComfyUI's page still joins a walk-in")

    def test_ui1_left_is_remembered_across_a_restart(self):
        import tempfile
        import shutil
        self.home = tempfile.mkdtemp(prefix="share_c11_")
        try:
            self.b = self.board()
            self.b.engine_up("gpu0", PORT, PORT + 1000)
            self.join("h")
            self.start("h")
            self.join("a")
            self.b.leave("a", card_id="gpu0")
            self.b.persist()
            b2 = self.board()
            b2.engine_up("gpu0", PORT, PORT + 1000)
            b2.admit("a", "gpu0", "html")
            self.assertIsNone(b2._ticket_of("a", "gpu0"))
        finally:
            shutil.rmtree(self.home, ignore_errors=True)
            self.home = None


# ============================================================================ note (b), ui-seam 3 / 5, keep_door
class Admission(Base):
    def test_note_b_unknown_card_lets_nothing_through(self):
        d = self.b.admit("a", "gpu9", "submit")
        self.assertNotEqual(d.kind, "allow")
        self.assertEqual(self.b.submit_begin("a", "gpu9")[0], "refuse")
        self.assertEqual(self.b.admit("a", None, "html").kind, "wait")

    def test_ui3_saved_pictures_go_when_the_turn_starts_without_a_socket(self):
        self.join("h")
        self.start("h")
        self.join("b")
        s, ans = self.b.save_picture("b", "gpu0", {"prompt": {"1": {}}, "prompt_id": "s1"})
        self.assertEqual(s, 200, ans)
        self.finish_turn()
        self.assertEqual(self.holder(), "b")
        self.assertEqual(self.b.admit("b", "gpu0", "read").kind, "allow")       # (started by a plain look)
        self.assertIsNotNone(self.b.cards["gpu0"].turn.started)
        self.clock.advance(share.SAVED_WS_WAIT_S + 1)
        self.b.tick()
        self.assertIn("s1", [x["prompt_id"] for x in self.eff.subs], "the saved picture never went")

    def test_ui5_your_turn_notice_retired_once_started(self):
        self.join("h")
        self.start("h")
        self.join("b")
        self.finish_turn()
        self.assertIn("your_turn", kinds(self.b.notices["b"]))
        self.start("b")
        self.assertNotIn("your_turn", kinds(self.b.notices["b"]), "'Start within 2:00' after it has started")

    def test_keep_door_while_a_line_exists_and_line_empty_said(self):
        self.join("a")
        self.start("a")
        self.join("b")
        self.assertTrue(self.b.keep_door("gpu0"))
        self.assertFalse(self.b.keep_door("gpu1"), "nobody in its line")
        said = []
        self.eff.line_empty = lambda cid: said.append(cid)
        self.b.leave("b", card_id="gpu0")
        self.assertEqual(said, [])
        self.b.leave("a", card_id="gpu0")
        self.assertEqual(said, ["gpu0"])


# ============================================================================ Card.error (2.2, 7.7, 8.12)
class CardError(Base):
    def setUp(self):
        super().setUp()
        self.set(idle_minutes=0)

    def test_card_offline_pauses_turns_with_time_owed_then_check_again(self):
        self.join("a")
        self.start("a")
        self.join("b")
        self.eff.cards_[0]["state"] = "missing"
        self.b.ensure_cards(force=True)
        card = self.b.cards["gpu0"]
        self.assertEqual(self.state(), "error")
        self.assertIsNone(self.holder())
        # (round 16, TEST core 2: the ComfyUI that lost its card is given back and the next turn waits for its door
        # to close - here as host.py's release does: the door kept for the line, then engine_down)
        self.assertEqual(self.eff.released, [PORT])
        self.assertTrue(self.b.keep_door("gpu0"))
        self.b.engine_down(PORT)
        ta = self.b._ticket_of("a", "gpu0")
        self.assertIsNotNone(ta.saved_minutes, "time is owed")
        # (round 17: "time is owed" only to whom it is - the turn it ended -; a plain place hears it is kept)
        for who, tail in (("a", "time is owed."), ("b", "your place in line is kept."), ("host", "time is owed.")):
            n = [x for x in self.b.notices[who] if x["kind"] == "card_problem"]
            self.assertEqual(len(n), 1, who)
            self.assertEqual(n[0]["text"], "The RTX 5070 Ti went offline. Turns on it are paused; " + tail)
        self.assertNotIn("bumped", kinds(self.b.notices["a"]))
        owner_card = next(c for c in self.b.view("host", True)["cards"] if c["id"] == "gpu0")
        guest_card = next(c for c in self.b.view("b")["cards"] if c["id"] == "gpu0")
        self.assertEqual(owner_card["why"], "RTX 5070 Ti disconnected")
        self.assertEqual(guest_card["why"], "Not working right now")
        self.assertEqual([x["eta"] for x in guest_card["line"]], [None, None])
        # still offline: Check again finds it so again
        s, j = self.b.check_again("b", "gpu0")
        self.assertEqual((s, j["state"]), (200, "error"))
        # back: Check again clears it, and a comes back first with its minutes
        self.eff.cards_[0]["state"] = "ok"
        self.clock.advance(share.CHECK_AGAIN_S + 1)
        s, j = self.b.check_again("b", "gpu0")
        self.assertEqual(s, 200, j)
        self.assertIsNone(card.error)
        self.assertEqual((self.holder(), card.turn.kind), ("a", "hand_back"))

    def test_engine_failing_twice_for_the_holder(self):
        self.join("a")                                # a's turn, not started
        self.b.engine_failed("a", "gpu0", "ComfyUI stopped while it was starting.")
        self.assertIsNone(self.b.cards["gpu0"].error, "the first failure is retried")
        self.b.engine_failed("b", "gpu0", "not the holder")
        self.assertIsNone(self.b.cards["gpu0"].error, "only the holder's start counts")
        self.b.engine_failed("a", "gpu0", "ComfyUI stopped while it was starting.")
        card = self.b.cards["gpu0"]
        self.assertEqual(self.state(), "error")
        self.assertIn("couldn't start", card.error)
        self.assertEqual(self.b._ticket_of("a", "gpu0").saved_minutes, 15, "its whole turn is owed")
        self.assertEqual(self.b.notices["a"][-1]["kind"], "card_problem")
        self.b.check_again("a", "gpu0")
        self.assertIsNone(card.error)
        self.assertEqual(self.holder(), "a")


if __name__ == "__main__":
    unittest.main(verbosity=2)
