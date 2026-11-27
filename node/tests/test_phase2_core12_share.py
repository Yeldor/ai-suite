"""Phase-2 core fixes, round 12 (share.py): one test per item fixed from the round-3 reports - "TEST core"
N2-N6 and N8 plus its note (I'm done is remembered like Leave), "TEST pages" 1 and 5, "TEST phase3" 1
(nobody adopts an engine the owner is gaming on; also paused / error) and the "(1 people)" wording,
"TEST critic" 1, 2, 4, 5, 6, 8, 9, 10 and 11. Each test fails on share.py.bak12 (the copy from before
these fixes); the few marked GUARD pass on both and keep behaviour that must not change.

Round 13 changed three expectations on purpose (marked in the tests): the owner's own Stop holds the card
for him (no hand-back turn is offered until Give it back), "I'm done" says the turn is over, and a failed
start lets the show-up time start over (docs 8.12 "retried once").

  D:\\ComfyUI_windows_portable\\python_embeded\\python.exe node\\tests\\test_phase2_core12_share.py [-v]

A FAKE clock and fake effects (test_phase2_share's, plus a record of Effects.start_for_turn), except the
RealClock tests, which run the real clock thread for a second or two each. No sockets, no processes,
nothing outside a throwaway folder."""
from __future__ import annotations

import json
import os
import re
import shutil
import sys
import tempfile
import threading
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
NODE = os.path.dirname(HERE)
for p in (HERE, NODE):
    if p not in sys.path:
        sys.path.insert(0, p)

import share  # noqa: E402
from test_phase2_share import Base, Clock, Eff, M, PORT, T0, item  # noqa: E402

TRAP = re.compile(r"busy|try again in a moment|\bthink|\btools?\b", re.I)


class Eff12(Eff):
    """test_phase2_share's fake effects, plus a record of the starts the board asks for (docs 8.13)."""

    def __init__(self):
        super().__init__()
        self.turn_starts = []

    def start_for_turn(self, card_id, person, turn_id):
        self.turn_starts.append((card_id, person, turn_id))


class B12(Base):
    def setUp(self):
        self.clock = Clock()
        self.eff = Eff12()
        for cid, name in self.PEOPLE:
            self.eff.add(cid, name)
        self.home = tempfile.mkdtemp(prefix="share_c12_") if self.HOME else None
        self.b = self.board()
        self.b.engine_up("gpu0", PORT, PORT + 1000)

    def tick(self, s=0.0):
        self.clock.advance(s)
        self.b.tick()

    def cardv(self, person, card="gpu0", owner=False):
        return next(c for c in self.b.view(person, owner=owner)["cards"] if c["id"] == card)

    def notes(self, person, kind):
        return [n for n in self.b.notices.get(person, []) if n["kind"] == kind]

    def door_goes_down(self, port=PORT, card="gpu0"):
        """The host closing the card's door with a line (ProxyManager.close): kept, then engine_down."""
        self.assertTrue(self.b.keep_door(card))
        self.b.engine_down(port)


# ============================================================================ TEST core N2 / N3 / N4
class StartFails(B12):
    def test_n2_one_start_failure_each_for_two_turns_isnt_two_in_a_row(self):
        """8.12 retries once for each person's turn: A's failure and B's failure are one each."""
        self.set(showup_minutes=2, missed="remove", idle_minutes=0)
        self.b.engine_down(PORT)
        self.join("a")
        self.join("b")
        self.assertEqual(self.holder(), "a")
        self.b.engine_failed("a", "gpu0", "out of memory")
        self.tick(3 * M)                                      # A never shows up: out
        self.assertEqual(self.holder(), "b")
        self.b.engine_failed("b", "gpu0", "out of memory")
        self.assertIsNone(self.b.cards["gpu0"].error, "one failure each for two people put the card in error")

    def test_n2_guard_two_failures_in_one_turn_still_error(self):
        """GUARD: twice in a row for the same turn: the card is "error"."""
        self.b.engine_down(PORT)
        self.join("a")
        self.b.engine_failed("a", "gpu0", "out of memory")
        self.b.engine_failed("a", "gpu0", "out of memory")
        self.assertEqual(self.state(), "error")


class Blocked(B12):
    def test_n3_a_blocked_holders_drain_isnt_turned_into_a_hand_back(self):
        self.set(finish="let_finish", finish_max_minutes=5, idle_minutes=0)
        self.join("a")
        self.start("a")
        self.join("b")
        self.eff.running = [item("ra", "a")]
        deferred = []
        self.b.spawn = deferred.append                       # (the drain waits until it is run below)
        s, j = self.b.put_person("a", {"blocked_until": "hour"})
        self.assertEqual(s, 200, j)
        t = self.b.cards["gpu0"].turn
        self.assertEqual(t.drain["reason"], "blocked")
        s, j = self.b.owner_action({"card": "gpu0", "action": "use_now", "how": "now"})
        self.assertEqual(s, 200, j)
        self.assertEqual(t.drain["reason"], "blocked", "a block isn't a bump")
        self.assertEqual(j["affected"], [{"name": "Ann", "what": "their turn was already ending"}])
        self.b.spawn = lambda fn: fn()
        for fn in deferred:
            fn()
        self.eff.running = []
        self.tick(6 * M)
        tk = self.b._ticket_of("a", "gpu0")
        self.assertIsNotNone(tk, "a blocked person keeps their place")
        self.assertEqual((tk.bumped_at, tk.saved_minutes), (None, None), "a blocked holder became a hand-back")
        self.assertEqual(self.notes("a", "bumped"), [])

    def test_n3_guard_a_bump_still_switches_to_gaming(self):
        """GUARD: one bump kind still becomes another (Use it now's drain, then Gaming)."""
        self.set(finish="let_finish", finish_max_minutes=5, idle_minutes=0)
        self.join("a")
        self.start("a")
        self.join("b")
        self.eff.running = [item("ra", "a")]
        self.b.owner_action({"card": "gpu0", "action": "use_now", "how": "after_job"})
        t = self.b.cards["gpu0"].turn
        self.assertEqual(t.drain["reason"], "bumped")
        self.b.owner_action({"card": "gpu0", "action": "gaming"})
        self.assertEqual(t.drain["reason"], "gaming")


class OneCardEach(B12):
    def test_n4_owner_removing_the_only_waiter_frees_the_other_card(self):
        self.set(one_card_each=True, idle_minutes=0)
        self.b.engine_up("gpu1", PORT + 1, PORT + 1001)
        self.join("a")
        self.start("a")                                       # A holds gpu0
        self.join("b")                                        # B waits for gpu0
        self.join("a", "gpu1")                                # A waits for the free gpu1 (B waits on someone)
        self.assertIsNone(self.holder("gpu1"))
        tk = self.b._ticket_of("b", "gpu0")
        s, j = self.b.admin_action({"action": "remove", "ticket": tk.id})
        self.assertEqual(s, 200, j)
        self.assertEqual(self.holder("gpu1"), "a", "nobody waits behind A any more: gpu1 should go to A")


# ============================================================================ TEST core N5 (the real clock)
class RealClock(unittest.TestCase):
    def setUp(self):
        self.eff = Eff12()
        self.eff.add("a", "Ann")
        self.ticks = []

    def board(self):
        b = share.Board(self.eff, home=None, spawn=lambda fn: threading.Thread(target=fn, daemon=True).start(),
                        turns=True)
        b.ensure_cards()
        b.engine_up("gpu0", PORT, PORT + 1000)
        orig = b.tick
        b.tick = lambda: (self.ticks.append(time.monotonic()), orig())[1]
        clk = share.Clock(b)
        clk.start()
        self.addCleanup(clk.close)
        return b

    def _poke(self, b, every, stop):
        while not stop.is_set():
            b.wake()
            time.sleep(every)

    def test_n5_wake_ups_dont_beat_the_minimum_gap(self):
        """About 1000 wake-ups a second with nothing due: at most CLOCK_MIN_GAP_S apart (50 a second)."""
        b = self.board()
        stop = threading.Event()
        threading.Thread(target=self._poke, args=(b, 0.001, stop), daemon=True).start()
        time.sleep(0.2)
        n0 = len(self.ticks)
        time.sleep(1.0)
        n = len(self.ticks) - n0
        stop.set()
        self.assertLessEqual(n, 55, f"{n} ticks in 1 s")

    def test_n5_wake_ups_dont_beat_the_overdue_back_off(self):
        """An overdue event nothing consumes, and 20 wake-ups a second: still about one look a second."""
        b = self.board()
        orig = b._events
        b._events = lambda now: orig(now) + [(now - 5, "nothing", "gpu0")]
        stop = threading.Event()
        threading.Thread(target=self._poke, args=(b, 0.05, stop), daemon=True).start()
        time.sleep(0.5)
        n0 = len(self.ticks)
        time.sleep(2.0)
        n = len(self.ticks) - n0
        stop.set()
        self.assertLessEqual(n, 4, f"{n} ticks in 2 s")

    def test_n5_guard_a_wake_up_is_still_seen_at_once(self):
        """GUARD: with nothing overdue, a change is looked at within a few hundredths of a second."""
        b = self.board()
        time.sleep(0.2)
        n0 = len(self.ticks)
        b.wake()
        end = time.monotonic() + 0.5
        while len(self.ticks) == n0 and time.monotonic() < end:
            time.sleep(0.005)
        self.assertGreater(len(self.ticks), n0)


# ============================================================================ TEST core N6 (block times)
class BlockTimes(B12):
    def test_n6_unreadable_block_times_stay_blocks(self):
        for v in (float("nan"), float("inf"), float("-inf"), 1e300, 1e12, -5.0, 0):
            self.assertEqual(share.load_person({"blocked_until": v})["blocked_until"], "manual", v)
        self.assertEqual(share.load_person({"blocked_until": T0 + 60})["blocked_until"], T0 + 60)
        self.assertEqual(share.clock_text(1e300), "later")
        self.assertEqual(share.clock_text(float("nan")), "later")

    def test_n6_the_owner_cant_set_a_block_time_the_clock_cant_show(self):
        for v in (1e12, float("inf"), float("nan"), T0 + 400 * 86400, T0 - 10):
            s, j = self.b.put_person("b", {"blocked_until": v})
            self.assertEqual(s, 400, (v, j))
            self.assertNotRegex(j["error"], TRAP)
        s, j = self.b.put_person("b", {"blocked_until": T0 + 3600})
        self.assertEqual(s, 200, j)
        d = self.b.admit("b", "gpu0", "html")
        self.assertEqual(d.kind, "refuse")
        self.assertIn("until", d.text)

    def test_n6_a_hand_edited_huge_block_doesnt_break_that_person(self):
        home = tempfile.mkdtemp(prefix="share_c12_")
        self.addCleanup(shutil.rmtree, home, True)
        with open(os.path.join(home, share.SETTINGS_FILE), "w", encoding="utf-8") as f:
            json.dump({"version": 1, "settings": {}, "people": {"b": {"blocked_until": 1e300},
                                                                  "c": {"blocked_until": float("inf")}}}, f)
        b = share.Board(self.eff, home=home, now=self.clock, spawn=lambda fn: fn(), turns=True)
        b.ensure_cards()
        b.engine_up("gpu0", PORT, PORT + 1000)
        for who in ("b", "c"):
            d = b.admit(who, "gpu0", "html")                  # (raised OverflowError before)
            self.assertEqual(d.kind, "refuse", d)
            v = b.view(who)
            json.dumps(v, allow_nan=False)                    # (no Infinity for the pages)
            s, j = b.join(who, "gpu0")
            self.assertEqual(s, 403, j)
        json.dumps(b.people_view(), allow_nan=False)


# ============================================================================ TEST core N8 (the line on disk)
class Restore(B12):
    def _board(self, home, clock):
        b = share.Board(self.eff, home=home, now=clock, spawn=lambda fn: fn(), turns=True)
        b.ensure_cards()
        return b

    def test_n8_a_line_saved_a_moment_ago_comes_back(self):
        home = tempfile.mkdtemp(prefix="share_c12_")
        self.addCleanup(shutil.rmtree, home, True)
        clock = Clock()
        clock.t = T0 + 0.06                                   # (round(..., 1) would put it 0.04 s ahead)
        b = self._board(home, clock)
        b.engine_up("gpu0", PORT, PORT + 1000)
        self.assertEqual(b.join("a", "gpu0")[0], 200)
        self.assertEqual(b.join("b", "gpu0")[0], 200)
        b.leave("c", card_id="gpu0")                          # (not in line: nothing)
        b.persist()
        b2 = self._board(home, clock)                         # the same instant
        self.assertIsNotNone(b2._ticket_of("b", "gpu0"), "every place was lost on a restart")
        clock.t -= 3                                          # a clock that stepped back a little
        b3 = self._board(home, clock)
        self.assertIsNotNone(b3._ticket_of("b", "gpu0"))

    def test_n8_guard_a_line_from_far_ahead_or_too_old_isnt_restored(self):
        """GUARD: 10 minutes old, or far in the future: not this line."""
        home = tempfile.mkdtemp(prefix="share_c12_")
        self.addCleanup(shutil.rmtree, home, True)
        clock = Clock()
        b = self._board(home, clock)
        b.engine_up("gpu0", PORT, PORT + 1000)
        b.join("a", "gpu0")
        b.join("b", "gpu0")
        b.persist()
        clock.t = T0 - 60
        self.assertIsNone(self._board(home, clock)._ticket_of("b", "gpu0"))
        clock.t = T0 + share.LINE_MAX_AGE_S + 1
        self.assertIsNone(self._board(home, clock)._ticket_of("b", "gpu0"))


# ============================================================================ TEST core note / TEST pages 5: I'm done
class Done(B12):
    def test_done_is_remembered_like_leave(self):
        self.join("a")
        self.start("a")
        self.join("b")
        s, j = self.b.done("a", "gpu0")
        self.assertEqual(s, 200, j)
        self.assertIsNone(self.b._ticket_of("a", "gpu0"))
        for cls in ("ws", "html", "submit"):                  # (the open page's socket, a reload, a picture)
            d = self.b.admit("a", "gpu0", cls)
            self.assertEqual(d.kind, "wait", (cls, d))
            # (round 13, TEST critic F13: after I'm done it says the turn is over, not "you left the line")
            self.assertIn("is over. Get back in line", d.text)
            self.assertIsNone(self.b._ticket_of("a", "gpu0"), f"{cls} put A back in line after I'm done")
        self.assertTrue(self.cardv("a")["you_left"])
        s, j = self.b.join("a", "gpu0")                       # "Get back in line"
        self.assertEqual(s, 200, j)
        self.assertIsNotNone(self.b._ticket_of("a", "gpu0"))
        self.assertFalse(self.cardv("a")["you_left"])
        self.assertNotIn(("a", "gpu0"), self.b.left)

    def test_done_before_the_turn_started_is_remembered_too(self):
        self.join("a")                                        # A's turn is ready (not started)
        self.join("b")
        s, j = self.b.done("a", "gpu0")
        self.assertEqual(s, 200, j)
        self.assertEqual(self.holder(), "b")
        d = self.b.admit("a", "gpu0", "ws")
        self.assertEqual(d.kind, "wait")
        self.assertIsNone(self.b._ticket_of("a", "gpu0"))

    def test_done_guard_a_look_still_works(self):
        """GUARD: reads never joined anyone; after I'm done they are still only a look."""
        self.join("a")
        self.start("a")
        self.b.done("a", "gpu0")
        self.assertEqual(self.b.admit("a", "gpu0", "read").kind, "view")


# ============================================================================ TEST pages 1 / TEST critic 10: Check again
class CheckAgain(B12):
    def rows(self, s0, s1):
        return [{"id": "gpu0", "name": "RTX 5070 Ti", "services": ["image"], "state": s0},
                {"id": "gpu1", "name": "RTX 4050", "services": ["image", "chat"], "state": s1}]

    def problems(self, person):
        return len(self.notes(person, "card_problem"))

    def test_pages1_check_again_on_a_card_still_offline_tells_nobody_again(self):
        self.join("a")
        self.start("a")
        self.join("b")
        self.join("c")
        self.eff.cards_ = self.rows("missing", "ok")
        self.b.set_cards(self.eff.cards_)
        before = {p: self.problems(p) for p in ("a", "b", "c", "host")}
        self.assertEqual(set(before.values()), {1}, before)
        for p in ("b", "c", "a"):
            self.clock.advance(1)
            s, j = self.b.check_again(p, "gpu0")
            self.assertEqual((s, j["state"]), (200, "error"), j)
        self.assertEqual({p: self.problems(p) for p in before}, before, "Check again told everyone again")
        self.assertEqual(self.cardv("host", owner=True)["why"], "RTX 5070 Ti disconnected")
        # (round 16, TEST core 2: the ComfyUI that lost its card was given back - host.py's release closes its door,
        # kept for the line - before the next turn may start on a fresh one)
        self.door_goes_down()
        # back: Check again clears it, and A (owed) is first
        self.eff.cards_ = self.rows("ok", "ok")
        self.clock.advance(share.CHECK_AGAIN_S + 1)
        s, j = self.b.check_again("b", "gpu0")
        self.assertEqual(s, 200, j)
        self.assertNotEqual(j["state"], "error")
        self.assertEqual(self.holder(), "a")

    def test_pages1_guard_a_new_reason_is_told(self):
        """GUARD: still offline, but now for another reason (turned off): that is news."""
        self.join("b")
        self.eff.cards_ = self.rows("missing", "ok")
        self.b.set_cards(self.eff.cards_)
        self.eff.cards_ = self.rows("disabled", "ok")
        s, j = self.b.check_again("b", "gpu0")
        self.assertEqual(j["state"], "error")
        self.assertEqual(self.problems("b"), 2)

    def test_c10_check_again_names_one_card_and_an_unknown_one_is_404(self):
        self.eff.cards_ = self.rows("missing", "missing")
        self.b.set_cards(self.eff.cards_)
        self.assertEqual((self.b.cards["gpu0"].error is not None, self.b.cards["gpu1"].error is not None),
                         (True, True))
        self.eff.cards_ = self.rows("ok", "ok")               # both are back; only gpu0 is checked
        s, j = self.b.check_again("a", "nope")
        self.assertEqual(s, 404, j)
        self.assertIsNotNone(self.b.cards["gpu1"].error, "an unknown card cleared every card's problem")
        self.clock.advance(share.CHECK_AGAIN_S + 1)
        s, j = self.b.check_again("b", None)
        self.assertEqual(s, 404, j)
        self.clock.advance(share.CHECK_AGAIN_S + 1)
        s, j = self.b.check_again("c", "gpu0")
        self.assertEqual(s, 200, j)
        self.assertIsNone(self.b.cards["gpu0"].error)
        self.assertIsNotNone(self.b.cards["gpu1"].error, "another card's problem was cleared")


# ============================================================================ TEST phase3 1 + wording
class GamingCard(B12):
    def test_p3_nobody_adopts_an_engine_the_owner_is_gaming_on(self):
        self.join("a")
        self.start("a")
        self.join("b")
        s, j = self.b.owner_action({"card": "gpu0", "action": "gaming"})
        self.assertEqual(s, 200, j)
        self.assertEqual(self.b.cards["gpu0"].port, PORT, "(its engine hasn't gone yet: being given back)")
        code, ans = self.b.engine_start_check("b", "gpu0")
        self.assertEqual(code, 409, ans)
        self.assertIn("sharing", ans)
        self.assertNotRegex(ans["error"], TRAP)
        s, j = self.b.join("b", "gpu0")
        self.assertFalse(j["engine_running"], "a join answer said the gaming card's engine runs")
        s, j = self.b.join("c", "gpu0")
        self.assertFalse(j["engine_running"])
        code, ans = self.b.engine_start_check("c", "gpu0")
        self.assertEqual(code, 409, ans)

    def test_p3_paused_and_broken_cards_too_but_never_the_holder(self):
        self.join("a")
        self.start("a")
        self.join("b")
        s, j = self.b.owner_action({"card": "gpu0", "action": "pause"})
        self.assertEqual(s, 200, j)
        self.assertEqual(self.b.engine_start_check("b", "gpu0")[0], 409)
        self.assertFalse(self.b.join("b", "gpu0")[1]["engine_running"])
        self.assertEqual(self.b.engine_start_check("a", "gpu0"), (None, "gpu0"), "the holder's own turn runs on")
        self.assertTrue(self.b._ticket_answer(self.b.cards["gpu0"], self.b._ticket_of("a", "gpu0"),
                                              self.clock())["engine_running"])
        self.b.owner_action({"card": "gpu0", "action": "resume"})
        self.b.set_cards([{"id": "gpu0", "name": "RTX 5070 Ti", "services": ["image"], "state": "error"},
                          {"id": "gpu1", "name": "RTX 4050", "services": ["image", "chat"]}])
        self.assertEqual(self.b.engine_start_check("b", "gpu0")[0], 409)
        self.assertFalse(self.b.join("b", "gpu0")[1]["engine_running"])

    def test_p3_guard_a_running_engine_is_still_shared_to_look_at(self):
        """GUARD: someone else's turn on a working card: a waiting computer may adopt its engine (look)."""
        self.join("a")
        self.start("a")
        self.assertEqual(self.b.engine_start_check("b", "gpu0"), (None, "gpu0"))
        self.assertTrue(self.b.join("b", "gpu0")[1]["engine_running"])

    def test_p3_full_line_says_person(self):
        self.set(max_line=1)
        self.join("a")
        self.start("a")
        self.join("b")
        s, j = self.b.join("c", "gpu0")
        self.assertEqual(s, 409, j)
        self.assertIn("(1 person)", j["error"])
        self.set(max_line=2)
        s, j = self.b.join("c", "gpu0")
        s, j = self.b.join("d", "gpu0")
        self.assertIn("(2 people)", j["error"])


# ============================================================================ TEST critic 1: the engine for a turn
class TurnStarts(B12):
    def gaming_then_back(self):
        self.join("a")
        self.start("a")
        self.join("b")
        s, j = self.b.owner_action({"card": "gpu0", "action": "gaming"})
        self.assertEqual(s, 200, j)
        self.assertEqual(self.eff.released, [PORT])
        self.door_goes_down()                                 # (the engine given back; the door stays)
        self.assertEqual(self.eff.turn_starts, [], "nothing starts while the owner games")
        s, j = self.b.owner_action({"card": "gpu0", "action": "give_back"})
        self.assertEqual(s, 200, j)
        t = self.b.cards["gpu0"].turn
        self.assertEqual((t.person, t.kind, t.started), ("a", "hand_back", None))
        return t

    def test_c1_done_gaming_starts_the_engine_for_the_hand_back_turn(self):
        t = self.gaming_then_back()
        self.assertEqual(self.eff.turn_starts, [("gpu0", "a", t.id)])
        d = self.b.admit("a", "gpu0", "html", engine=False)   # A's page on the door while it starts
        self.assertEqual(d.kind, "view")
        self.assertEqual(len(self.eff.turn_starts), 1, "a start under way isn't asked for again")
        self.assertTrue(self.cardv("a")["holder"]["starting"])
        self.b.engine_up("gpu0", PORT + 5, PORT + 1000)       # it is up (a new port, the same door)
        self.assertFalse(self.cardv("a")["holder"]["starting"])
        self.assertEqual(self.b.admit("a", "gpu0", "html").kind, "allow")
        self.assertIsNotNone(t.started)

    def test_c1_the_holders_request_to_a_down_door_tries_once_more_then_error(self):
        t = self.gaming_then_back()
        self.b.engine_failed("a", "gpu0", "out of memory")
        self.assertIsNone(self.b.cards["gpu0"].error)
        self.b.admit("a", "gpu0", "ws", engine=False)         # the holder's next request
        self.assertEqual(self.eff.turn_starts, [("gpu0", "a", t.id)] * 2)
        self.b.engine_failed("a", "gpu0", "out of memory")
        self.b.admit("a", "gpu0", "ws", engine=False)
        self.assertEqual(len(self.eff.turn_starts), 2, "once per turn for each way it is asked")
        self.assertEqual(self.state(), "error")

    def test_c1_a_ready_turn_whose_engine_goes_down_gets_it_started(self):
        self.join("a")
        self.start("a")
        self.join("b")
        self.b.done("a", "gpu0")                              # B's turn is ready, its engine still up
        t = self.b.cards["gpu0"].turn
        self.assertEqual((t.person, t.started), ("b", None))
        self.door_goes_down()
        self.assertEqual(self.eff.turn_starts, [("gpu0", "b", t.id)])

    def test_c1_nothing_starts_without_a_kept_door_or_after_the_owners_stop(self):
        """A door that closed (nobody was in line): the person's own start does it; and an engine the
        owner stopped himself is never started again by the line."""
        self.b.engine_down(PORT)                              # (no line: the door wasn't kept)
        self.join("a")
        self.assertEqual(self.eff.turn_starts, [])
        self.b.leave("a", card_id="gpu0")
        self.b.engine_up("gpu0", PORT, PORT + 1000)
        self.join("a")
        self.start("a")
        self.join("b")
        self.b.poke({"port": PORT, "change": "stopped"})      # the owner's Stop in the AI Suite
        self.door_goes_down()
        self.assertEqual(self.eff.turn_starts, [])
        # (round 16, TEST core 3: under the owner's Stop hold a waiting guest's request is kept out - the 409 that
        # doesn't renew their hold on his engine -, no longer a look)
        d = self.b.admit("a", "gpu0", "html", engine=False)
        self.assertEqual((d.kind, d.kept), ("wait", True))
        self.assertEqual(self.eff.turn_starts, [])
        # (Round 13, TEST critic F1: the owner's own Stop holds the card for him - no turn is offered on it at
        # all until Give it back, so nothing, the guest's own app included, starts the engine under him.)
        self.assertIsNone(self.b.cards["gpu0"].turn)
        self.assertEqual(self.b.cards["gpu0"].hold["kind"], "use_now")


# ============================================================================ TEST critic 2: the show-up time
class ShowUp(B12):
    def setUp(self):
        super().setUp()
        self.set(showup_minutes=2, missed="remove", idle_minutes=0)
        self.b.engine_down(PORT)
        self.join("a")
        self.join("b")
        self.assertEqual(self.holder(), "a")

    def test_c2_the_holders_cold_start_isnt_counted_against_the_show_up_time(self):
        t = self.b.cards["gpu0"].turn
        self.assertEqual(self.b.engine_start_check("a", "gpu0"), (None, "gpu0"))
        self.tick(3 * M)                                      # past ready_by: still starting
        self.assertEqual(self.holder(), "a", "the turn was missed while its engine was starting")
        self.assertEqual(self.b.start("a", card_id="gpu0")[0], 200, "start still possible")
        self.assertIsNotNone(t.started)

    def test_c2_the_show_up_time_counts_from_the_engine_being_up(self):
        t = self.b.cards["gpu0"].turn
        self.b.engine_start_check("a", "gpu0")
        self.tick(3 * M)
        self.b.engine_up("gpu0", PORT, PORT + 1000)
        self.assertGreaterEqual(t.ready_by, self.clock() + 2 * M - 1e-6)
        mine = [n for n in self.b.notices["a"] if n["kind"] == "your_turn"][-1]
        self.assertEqual(mine["expires_at"], round(t.ready_by, 1), "the start-within notice follows")
        self.tick(1.5 * M)
        self.assertEqual(self.holder(), "a")
        self.tick(1 * M)
        self.assertEqual(self.holder(), "b", "the show-up time runs once the engine is up")

    def test_c2_guard_a_start_that_fails_lets_the_show_up_time_run_again(self):
        """GUARD (updated round 13, TEST core 2 / docs 8.12 "retried once"): after a failed start the show-up
        time runs again - from the failure, not from before the start - and then the turn is missed."""
        self.b.engine_start_check("a", "gpu0")
        self.tick(3 * M)
        self.b.engine_failed("a", "gpu0", "out of memory")
        self.tick(0.1)
        self.assertEqual(self.holder(), "a", "a slow start that failed made the turn missed at once")
        self.tick(2 * M)
        self.assertEqual(self.holder(), "b")


# ============================================================================ TEST critic 4: the way out
class Closing(B12):
    def test_c4_closing_notice_reaches_everyone_in_line_and_wakes_long_polls(self):
        self.join("a")
        self.start("a")
        self.join("b")
        self.join("c")
        self.b.queue_seen(PORT, [item("ra", "a")], [item("pa", "a")])     # A: 2 pictures in ComfyUI
        for _ in range(2):
            self.assertEqual(self.b.save_picture("b", "gpu0", {"prompt": {"1": {}}})[0], 200)
        rev = self.b.rev
        got = {}
        th = threading.Thread(target=lambda: got.update(v=self.b.state("c", since=rev, wait=10)), daemon=True)
        th.start()
        time.sleep(0.2)
        t0 = time.monotonic()
        self.assertTrue(self.b.closing_notice())
        th.join(5)
        self.assertLess(time.monotonic() - t0, 1.0, "the long-poll didn't return with the notice")
        text = {p: [n["text"] for n in self.notes(p, "card_paused")] for p in ("a", "b", "c", "host")}
        # (round 14, critic P3 9: the closing text also says how to keep the place)
        keep = " If it's back within 5 minutes, open your app again to keep your place."
        self.assertEqual(text["a"], ["STUDIO-PC stopped sharing for now — your 2 saved pictures are kept." + keep])
        self.assertEqual(text["b"], ["STUDIO-PC stopped sharing for now — your 2 saved pictures are kept." + keep])
        self.assertEqual(text["c"], ["STUDIO-PC stopped sharing for now." + keep])
        self.assertEqual(text["host"], [])
        self.assertIn("STUDIO-PC stopped sharing for now." + keep, [n["text"] for n in got["v"]["notices"]])
        for ts in text.values():
            for x in ts:
                self.assertNotRegex(x, TRAP)

    def test_c4_nobody_in_line_nothing_said(self):
        """An empty line: no notice (and the host doesn't wait)."""
        self.assertFalse(self.b.closing_notice())


# ============================================================================ TEST critic 5: the engine goes mid-turn
class EngineGone(B12):
    def setUp(self):
        super().setUp()
        self.set(turn_minutes=15, warn_minutes=2, idle_minutes=0)
        self.join("a")
        self.start("a")
        self.join("b")
        self.t = self.b.cards["gpu0"].turn

    def test_c5_a_crash_restarts_once_with_the_clock_paused_then_ends_with_time_owed(self):
        t = self.t
        dl0 = self.b._deadline(t, self.clock())
        self.door_goes_down()
        self.assertEqual(self.eff.turn_starts, [("gpu0", "a", t.id)], "a crash mid-turn: started again once")
        self.assertIs(self.b.cards["gpu0"].turn, t)
        self.assertFalse(t.drain)
        self.tick(3 * M)
        self.b.engine_up("gpu0", PORT + 7, PORT + 1000)
        self.assertAlmostEqual(self.b._deadline(t, self.clock()), dl0 + 3 * M, delta=1,
                               msg="the deadline moves later by the restart time")
        self.tick(1 * M)
        self.door_goes_down(PORT + 7)                         # a second crash in the same turn
        self.assertIsNot(self.b.cards["gpu0"].turn, t, "the turn ended")
        tk = self.b._ticket_of("a", "gpu0")
        self.assertIsNotNone(tk.saved_minutes, "with its time owed")
        self.assertGreaterEqual(tk.saved_minutes, 12)
        n = self.notes("a", "bumped")[-1]
        self.assertIn("picture engine stopped during your turn", n["text"])
        self.assertNotRegex(n["text"], TRAP)
        nt = self.b.cards["gpu0"].turn                        # A first again; its engine started for it
        self.assertEqual((nt.person, nt.kind), ("a", "hand_back"))
        self.assertEqual(self.eff.turn_starts[-1], ("gpu0", "a", nt.id))

    def test_c5_the_owners_stop_ends_the_turn_with_time_owed_and_starts_nothing(self):
        t = self.t
        self.b.owner_stopped(port=PORT)
        self.door_goes_down()
        self.assertIsNot(self.b.cards["gpu0"].turn, t)
        tk = self.b._ticket_of("a", "gpu0")
        self.assertIsNotNone(tk.saved_minutes)
        self.assertIn("The owner stopped the RTX 5070 Ti's picture engine", self.notes("a", "bumped")[-1]["text"])
        self.assertEqual(self.eff.turn_starts, [], "the owner's stop isn't undone by the line")

    def test_c5_a_restart_that_fails_ends_the_turn_with_time_owed(self):
        self.door_goes_down()
        self.b.engine_failed("a", "gpu0", "out of memory")
        self.assertIsNot(self.b.cards["gpu0"].turn, self.t)
        self.assertIsNotNone(self.b._ticket_of("a", "gpu0").saved_minutes)


# ============================================================================ TEST critic 6 / 8 / 9 / 11: views
class Views(B12):
    def test_c6_the_owner_sees_when_the_owners_window_holds_the_card(self):
        self.assertFalse(self.cardv("host", owner=True)["owner_window"])
        self.b.lease_presence(["gpu0"])
        self.assertTrue(self.cardv("host", owner=True)["owner_window"])
        self.assertNotIn("owner_window", self.cardv("a"))

    def test_c8_a_guests_own_line_entry_carries_its_minutes_owed(self):
        self.set(turn_minutes=15, idle_minutes=0)
        self.join("a")
        self.start("a")
        self.join("b")
        s, j = self.b.owner_action({"card": "gpu0", "action": "use_now", "how": "now"})
        self.assertEqual(s, 200, j)
        tk = self.b._ticket_of("a", "gpu0")
        self.assertGreater(tk.saved_minutes or 0, 0)
        mine = [e for e in self.cardv("a")["line"] if e["you"]]
        self.assertEqual(mine[0]["saved_minutes"], tk.saved_minutes)
        other = [e for e in self.cardv("b")["line"] if not e["you"]]
        self.assertNotIn("saved_minutes", other[0], "someone else's minutes stay theirs")

    def test_c9_a_fresh_page_is_told_the_person_left(self):
        self.join("a")
        self.start("a")
        self.join("b")
        self.join("c")
        self.assertFalse(self.cardv("b")["you_left"])
        self.b.leave("b", card_id="gpu0")
        self.assertTrue(self.cardv("b")["you_left"])
        s, j = self.b.admin_action({"action": "remove", "ticket": self.b._ticket_of("c", "gpu0").id})
        self.assertEqual(s, 200, j)
        self.assertTrue(self.cardv("c")["you_left"])
        self.assertEqual(self.cardv("d")["you_left"], False, "never in line isn't 'left'")
        self.b.join("b", "gpu0")
        self.assertFalse(self.cardv("b")["you_left"])

    def test_c11_chat_refusals_never_carry_the_owners_words(self):
        self.set(message="Rendering tonight - think before you use tools")
        s, j = self.b.owner_action({"card": "all", "action": "pause"})
        self.assertEqual(s, 200, j)
        why = self.b.chat_refusal("a")
        self.assertEqual(why, "Sharing on STUDIO-PC is paused by the owner.")
        self.assertNotRegex(why, TRAP)


if __name__ == "__main__":
    unittest.main(verbosity=2)
