"""Phase-2 core fixes, round 13 (share.py): one test per item fixed from the round-4 reports - "TEST core" 1, 2,
4 and 5, "TEST pages" 1 and 2 (the line's half), "TEST critic" F1, F2 (= core 1), F4, F5, F6, F7, F11, F13 and
F14 (F3 and core 3 are host.py's: test_phase2_core13_host). Each test fails on share.py.bak13 (the copy from
before these fixes); the few marked GUARD pass on both and keep behaviour that must not change.

  D:\\ComfyUI_windows_portable\\python_embeded\\python.exe node\\tests\\test_phase2_core13_share.py [-v]

A FAKE clock and fake effects (test_phase2_share's, plus a record of Effects.start_for_turn and a scripted
Effects.game_up). No sockets, no processes, no full-screen look at this computer, nothing outside a throwaway
folder."""
from __future__ import annotations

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
from test_phase2_core12_share import B12, Eff12  # noqa: E402
from test_phase2_share import Clock, M, PORT, item  # noqa: E402

TRAP = re.compile(r"busy|try again in a moment|\bthink|\btools?\b", re.I)


class Eff13(Eff12):
    """Eff12, plus a scripted full-screen look (docs 4.8: a timed Gaming running out mid-game)."""

    def __init__(self):
        super().__init__()
        self.game = False
        self.game_calls = 0

    def game_up(self):
        self.game_calls += 1
        return self.game


class B13(B12):
    def setUp(self):
        self.clock = Clock()
        self.eff = Eff13()
        for cid, name in self.PEOPLE:
            self.eff.add(cid, name)
        self.home = tempfile.mkdtemp(prefix="share_c13_") if self.HOME else None
        self.b = self.board()
        self.b.engine_up("gpu0", PORT, PORT + 1000)

    def other_board(self):
        """The host server started again on the same home (a restart)."""
        b = share.Board(self.eff, home=self.home, now=self.clock, spawn=lambda fn: fn(), turns=True)
        b.ensure_cards()
        return b

    def gaming_then_back(self):
        """A holds the card, B waits; Gaming (the engine is given back, its door kept for the line); then
        Done gaming: A's hand-back turn, whose engine the line starts by itself (8.13)."""
        self.join("a")
        self.start("a")
        self.join("b")
        s, j = self.b.owner_action({"card": "gpu0", "action": "gaming"})
        self.assertEqual(s, 200, j)
        self.door_goes_down()
        s, j = self.b.owner_action({"card": "gpu0", "action": "give_back"})
        self.assertEqual(s, 200, j)
        t = self.b.cards["gpu0"].turn
        self.assertEqual((t.person, t.kind, t.started), ("a", "hand_back", None))
        self.assertEqual(self.eff.turn_starts, [("gpu0", "a", t.id)])
        return t


# ============================================================================ TEST core 1 = TEST critic F2
class GamingRace(B13):
    def test_core1_the_holders_cold_start_finishing_after_gaming_is_given_back(self):
        self.b.engine_down(PORT)                              # (no line yet: no door kept)
        self.join("a")                                        # A's turn, on a card with no engine
        self.assertEqual(self.b.engine_start_check("a", "gpu0"), (None, "gpu0"))    # A's cold start begins
        s, j = self.b.owner_action({"card": "gpu0", "action": "gaming"})
        self.assertEqual(s, 200, j)
        self.assertEqual(self.eff.released, [], "nothing ran yet to give back")
        self.b.engine_up("gpu0", PORT, PORT + 1000)           # ... and finishes, Gaming already on
        self.assertEqual(self.eff.released, [PORT], "ComfyUI stays up on the card the owner is gaming on")
        self.assertIsNotNone(self.b.gaming_refusal("a", "gpu0"), "the start's answer should be the 409")

    def test_core1_a_new_guests_start_on_a_free_card_too(self):
        self.b.engine_down(PORT)
        self.assertEqual(self.b.engine_start_check("c", "gpu0"), (None, "gpu0"))
        self.b.owner_action({"card": "gpu0", "action": "gaming"})
        self.b.engine_up("gpu0", PORT + 3, PORT + 1000)
        self.assertEqual(self.eff.released, [PORT + 3])
        ans = self.b.gaming_refusal("c", "gpu0")
        self.assertEqual(ans["sharing"]["state"], "waiting")
        self.assertNotRegex(ans["error"], TRAP)

    def test_core1_the_lines_own_start_after_done_gaming_then_gaming_again(self):
        self.gaming_then_back()                               # the line's start for A is under way ...
        self.eff.released = []
        self.b.owner_action({"card": "gpu0", "action": "gaming"})     # ... and the owner games again
        self.b.engine_up("gpu0", PORT + 5, PORT + 1000)
        self.assertEqual(self.eff.released, [PORT + 5])

    def test_core1_guard_a_let_finish_drain_keeps_its_engine_until_the_picture_ends(self):
        """GUARD: Gaming with "let their picture finish": a start that adopts the running engine meanwhile
        doesn't take it from the picture; it goes when the picture is done."""
        self.set(game_action="let_finish", finish_max_minutes=5, idle_minutes=0)
        self.join("a")
        self.start("a")
        self.join("b")
        self.eff.running = [item("ra", "a")]
        self.b.owner_action({"card": "gpu0", "action": "gaming"})
        self.assertTrue(self.b.cards["gpu0"].turn.drain)
        self.b.engine_up("gpu0", PORT, PORT + 1000)           # (someone's start adopting it finishes)
        self.assertEqual(self.eff.released, [], "the picture being let finish lost its engine")
        self.eff.running = []
        self.tick(share.DRAIN_RECHECK_S + 1)
        self.assertEqual(self.eff.released, [PORT])

    def test_core1_guard_no_gaming_nothing_given_back(self):
        """GUARD: an engine coming up on a card nobody games on stays."""
        self.b.engine_down(PORT)
        self.join("a")
        self.b.engine_up("gpu0", PORT, PORT + 1000)
        self.assertEqual(self.eff.released, [])


# ============================================================================ TEST core 2 (docs 8.12 "retried once")
class Retry(B13):
    def test_core2_a_failed_line_start_is_retried_once_then_the_card_is_error(self):
        self.set(showup_minutes=2, idle_minutes=0)
        t = self.gaming_then_back()
        self.b.engine_failed("a", "gpu0", "out of memory")    # the line's start for A fails
        self.assertEqual(self.eff.turn_starts, [("gpu0", "a", t.id)] * 2, "not retried")
        self.assertIs(self.b.cards["gpu0"].turn, t)
        self.b.engine_failed("a", "gpu0", "out of memory")    # ... and once more: the card isn't working
        self.assertEqual(self.state(), "error")
        tk = self.b._ticket_of("a", "gpu0")
        self.assertIsNotNone(tk.saved_minutes, "A's minutes owed were lost")
        self.assertEqual(len(self.notes("host", "card_problem")), 1, "the owner wasn't told")
        self.assertEqual(len(self.eff.turn_starts), 2)

    def test_core2_a_slow_start_that_fails_starts_the_show_up_time_over(self):
        self.set(showup_minutes=2, missed="remove", idle_minutes=0)
        self.b.engine_down(PORT)
        self.join("a")
        self.join("b")
        self.b.engine_start_check("a", "gpu0")                # A's own cold start: 3 minutes, then it fails
        self.tick(3 * M)
        self.b.engine_failed("a", "gpu0", "out of memory")
        self.tick(0.1)
        self.assertEqual(self.holder(), "a", "a slow start that failed made the turn missed at once")
        self.tick(2 * M)
        self.assertEqual(self.holder(), "b")


# ============================================================================ TEST core 4
class OwnersStopNoTurn(B13):
    def owner_stops_the_idle_engine(self):
        self.set(showup_minutes=2, idle_minutes=0, missed="remove")
        self.b.poke({"port": PORT, "device": "gpu0", "change": "stopped"})
        self.b.engine_down(PORT)                              # (nobody in line: no door kept)
        self.assertTrue(self.b.cards["gpu0"].no_restart)
        self.join("a")
        self.join("b")
        t = self.b.cards["gpu0"].turn
        self.assertEqual(t.person, "a")
        return t

    def test_core4_a_turn_after_the_owners_stop_waits_for_its_own_start(self):
        t = self.owner_stops_the_idle_engine()
        self.assertIsNone(t.ready_by, "a show-up time runs while nothing will start the engine")
        n = self.notes("a", "your_turn")[-1]
        self.assertNotIn("Start within", n["text"])
        self.assertNotRegex(n["text"], TRAP)
        self.tick(3 * M)
        self.assertEqual(self.holder(), "a", "missed while waiting for an engine nothing starts")
        self.assertEqual(self.b.engine_start_check("a", "gpu0"), (None, "gpu0"))
        self.tick(1 * M)
        self.b.engine_up("gpu0", PORT, PORT + 1000)
        self.assertGreaterEqual(t.ready_by, self.clock() + 2 * M - 1e-6, "the show-up time counts from the engine")
        self.tick(2.1 * M)
        self.assertEqual(self.holder(), "b")

    def test_core4_guard_it_doesnt_wait_forever(self):
        """GUARD: nobody starts it at all: the turn is missed after ENGINE_START_S and a show-up time."""
        self.owner_stops_the_idle_engine()
        self.tick(share.ENGINE_START_S + 2 * M + 1)
        self.assertEqual(self.holder(), "b")


# ============================================================================ TEST core 5
class LatePoke(B13):
    def setUp(self):
        super().setUp()
        self.set(turn_minutes=15, warn_minutes=2, idle_minutes=0)
        self.join("a")
        self.start("a")
        self.join("b")
        self.t = self.b.cards["gpu0"].turn
        self.door_goes_down()                                 # the holder's request found it gone: a "crash"
        self.assertTrue(self.t.restarting)
        self.assertEqual(self.eff.turn_starts, [("gpu0", "a", self.t.id)])

    def test_core5_a_stopped_poke_after_the_crash_path_is_the_owners_stop(self):
        self.b.poke({"port": PORT, "device": "gpu0", "change": "stopped"})       # the Suite's Stop, late
        self.assertIsNot(self.b.cards["gpu0"].turn, self.t, "the owner's stop was restarted like a crash")
        tk = self.b._ticket_of("a", "gpu0")
        self.assertIsNotNone(tk.saved_minutes)
        self.assertIn("The owner stopped the RTX 5070 Ti's picture engine", self.notes("a", "bumped")[-1]["text"])
        self.assertTrue(self.b.cards["gpu0"].no_restart)
        self.assertFalse(self.b.turn_wants_engine("gpu0", "a", self.t.id))

    def test_core5_guard_another_engines_stop_changes_nothing(self):
        """GUARD: a "stopped" for some other port (Bootleg Claude's chat engine on that card) isn't this one."""
        self.b.poke({"port": PORT + 55, "device": "gpu0", "change": "stopped"})
        self.assertIs(self.b.cards["gpu0"].turn, self.t)
        self.assertTrue(self.t.restarting)
        self.assertFalse(self.b.cards["gpu0"].no_restart)


# ============================================================================ TEST pages 1 (share half)
class OwnerWindow(B13):
    def test_pages1_the_owners_window_coming_and_going_moves_rev(self):
        rev = self.b.rev
        self.b.lease_presence(["gpu0"])
        self.assertGreater(self.b.rev, rev, "an open admin page never learns owner_window")
        self.assertTrue(self.cardv("host", owner=True)["owner_window"])
        rev = self.b.rev
        self.b.lease_presence([])
        self.assertGreater(self.b.rev, rev)
        rev = self.b.rev
        self.b.poke({"port": PORT, "device": "gpu0", "change": "added"})
        self.assertGreater(self.b.rev, rev, "the poke's owner window doesn't move rev")

    def test_pages1_guard_the_same_look_again_moves_nothing(self):
        """GUARD: the engines read again with nothing changed wakes no long-poll."""
        self.b.lease_presence(["gpu0"])
        rev = self.b.rev
        self.b.lease_presence(["gpu0"])
        self.assertEqual(self.b.rev, rev)


# ============================================================================ TEST pages 2 (share half)
class EngineGoneWhileDraining(B13):
    def test_pages2_give_back_lets_the_line_start_an_engine_the_owner_closed(self):
        self.join("a")
        self.start("a")
        self.join("b")
        self.b.owner_action({"card": "gpu0", "action": "gaming"})
        self.b.owner_stopped(port=PORT)                       # "Close your ComfyUI on this card too?" Close it
        self.door_goes_down()
        self.assertEqual(self.eff.turn_starts, [])
        s, j = self.b.owner_action({"card": "gpu0", "action": "give_back"})
        self.assertEqual(s, 200, j)
        self.assertFalse(self.b.cards["gpu0"].no_restart)
        t = self.b.cards["gpu0"].turn
        self.assertEqual((t.person, t.kind), ("a", "hand_back"))
        self.assertEqual(self.eff.turn_starts, [("gpu0", "a", t.id)], "A's turn is stranded on a dead engine")

    def test_pages2_a_drain_whose_engine_goes_ends_at_once_and_tells_its_person(self):
        self.set(game_action="let_finish", finish_max_minutes=5, idle_minutes=0)
        self.join("a")
        self.start("a")
        self.join("b")
        self.eff.running = [item("ra", "a")]
        self.b.owner_action({"card": "gpu0", "action": "gaming"})
        t = self.b.cards["gpu0"].turn
        self.assertTrue(t.drain)
        self.b.owner_stopped(port=PORT)                       # Close it, while A's picture still runs
        self.door_goes_down()
        self.assertIsNot(self.b.cards["gpu0"].turn, t, "the turn waits out finish_max on a dead engine")
        self.assertEqual(len(self.b.saved.get(("a", "gpu0")) or []), 1, "A's running picture wasn't saved")
        n = self.notes("a", "bumped")
        self.assertTrue(n, "A wasn't told")
        self.assertIn("it's saved", n[-1]["text"])
        self.assertNotIn("finished", n[-1]["text"])
        self.assertNotRegex(n[-1]["text"], TRAP)
        self.assertIsNotNone(self.b._ticket_of("a", "gpu0").saved_minutes)


# ============================================================================ TEST critic F1
class OwnersStop(B13):
    def test_f1_the_owners_stop_holds_the_card_until_give_back(self):
        self.set(turn_minutes=15, idle_minutes=0)
        self.join("a")
        self.start("a")
        self.join("b")
        self.b.owner_stopped(port=PORT)
        self.door_goes_down()
        c = self.b.cards["gpu0"]
        self.assertIsNotNone(c.hold, "the owner's Stop is undone a moment later")
        self.assertEqual(c.hold["kind"], "use_now")
        self.assertIsNone(c.turn)
        self.assertEqual(self.state(), "owner")
        self.assertIsNotNone(self.b._ticket_of("a", "gpu0").saved_minutes)
        code, ans = self.b.engine_start_check("a", "gpu0")   # (the guest's Suite trying to start it again)
        self.assertEqual(code, 409, ans)
        self.assertIn("sharing", ans)
        self.assertEqual(self.eff.turn_starts, [])
        self.tick(share.HOLD_NOTICE_S + 1)
        self.assertTrue(self.notes("host", "waiting_on_your_hold"), "no 'has waited 10 min' reminder")
        s, j = self.b.owner_action({"card": "gpu0", "action": "give_back"})
        self.assertEqual(s, 200, j)
        t = c.turn
        self.assertEqual((t.person, t.kind), ("a", "hand_back"))
        self.assertEqual(self.eff.turn_starts, [("gpu0", "a", t.id)])

    def test_f1_a_turn_being_offered_too(self):
        self.set(turn_minutes=15, idle_minutes=0)
        self.join("a")
        self.start("a")
        self.join("b")
        self.b.done("a", "gpu0")                              # B's turn is offered, the engine still up
        self.assertEqual(self.holder(), "b")
        self.b.owner_stopped(port=PORT)
        self.door_goes_down()
        self.assertEqual(self.state(), "owner")
        tk = self.b._ticket_of("b", "gpu0")
        self.assertEqual(tk.saved_minutes, 15, "B keeps the whole turn")
        self.assertIn("The owner stopped", self.notes("b", "bumped")[-1]["text"])


# ============================================================================ TEST critic F4
class NoticeIds(B13):
    def test_f4_notice_ids_keep_growing_across_a_restart(self):
        self.join("a")
        self.join("b")
        old = [int(n["id"].rpartition("_")[2]) for ns in self.b.notices.values() for n in ns]
        self.assertTrue(old)
        self.clock.advance(5)                                 # (the host server started again)
        b2 = self.other_board()
        b2.engine_up("gpu0", PORT, PORT + 1000)
        b2.join("c", "gpu0")
        new = [int(n["id"].rpartition("_")[2]) for n in b2.notices["c"]]
        self.assertGreater(min(new), max(old), "an open window that saw these ids would skip the new notices")


# ============================================================================ TEST critic F5
class Nobody(B13):
    def test_f5_nobody_right_now_reads_paused_and_tells_the_line(self):
        self.set(turn_minutes=15, idle_minutes=0)
        self.join("a")
        self.start("a")
        self.join("b")
        self.set(access="nobody")
        n = self.notes("b", "card_paused")
        self.assertEqual([x["text"] for x in n], ["STUDIO-PC isn't sharing its cards right now — your place in "
                                                  "line is kept."])
        self.assertEqual(self.notes("a", "card_paused"), [], "the holder's turn goes on")
        self.assertEqual(self.holder(), "a")
        self.b.done("a", "gpu0")
        self.assertIsNone(self.holder())
        self.assertEqual(self.state(), "paused", "a card nobody may use reads free")
        v = self.cardv("b")
        self.assertEqual((v["state"], v["why"]), ("paused", "STUDIO-PC isn't sharing its cards right now"))
        code, ans = self.b.engine_start_check("b", "gpu0")   # (B keeps its place: the 409 "sharing")
        self.assertEqual(code, 409, ans)
        self.assertIn("isn't sharing its cards right now", ans["error"])
        self.assertFalse(self.b._engine_open(self.b.cards["gpu0"], "b"))
        self.set(access="everyone")
        self.assertEqual([x["kind"] for x in self.notes("b", "card_resumed")], ["card_resumed"])
        self.assertEqual(self.holder(), "b")


# ============================================================================ TEST critic F6
class MissedHandBack(B13):
    def bumped_and_back(self, others=False):
        self.set(turn_minutes=15, showup_minutes=2, idle_minutes=0, missed="back_one")
        self.join("a")
        self.start("a")
        if others:
            self.join("b")
        s, j = self.b.owner_action({"card": "gpu0", "action": "use_now", "how": "now"})
        self.assertEqual(s, 200, j)
        self.assertEqual(self.b._ticket_of("a", "gpu0").saved_minutes, 15)
        self.b.owner_action({"card": "gpu0", "action": "give_back"})
        t = self.b.cards["gpu0"].turn
        self.assertEqual((t.person, t.kind), ("a", "hand_back"))

    def test_f6_missed_on_a_quiet_evening_keeps_the_minutes_and_waits_for_them(self):
        self.bumped_and_back()
        self.tick(2.1 * M)                                    # A's computer is asleep: missed
        tk = self.b._ticket_of("a", "gpu0")
        self.assertIsNotNone(tk, "removed on the first miss")
        self.assertEqual(tk.saved_minutes, 15, "the minutes owed went with the first miss")
        self.assertIsNone(self.b.cards["gpu0"].turn, "offered again at once - a second miss would remove them")
        self.tick(5 * M)
        self.assertIsNone(self.b.cards["gpu0"].turn)
        self.assertIsNotNone(self.b._ticket_of("a", "gpu0"))
        self.b.saved[("a", "gpu0")] = [{"prompt_id": "s1", "person": "a", "card": "gpu0", "body": {"prompt": {}},
                                        "source": "carry", "created": self.clock(), "attempts": 0}]
        self.assertFalse(self.b.needs_engine(PORT), "a parked place keeps ComfyUI for its saved picture")
        self.b.saved.pop(("a", "gpu0"))
        self.assertEqual(self.b.admit("a", "gpu0", "html").kind, "allow")     # A is back: their door
        t = self.b.cards["gpu0"].turn
        self.assertEqual((t.person, t.kind, t.length), ("a", "hand_back", 15 * M))
        self.assertIsNotNone(t.started)

    def test_f6_someone_joining_offers_the_kept_place_first(self):
        self.bumped_and_back()
        self.tick(2.1 * M)
        self.join("b")
        t = self.b.cards["gpu0"].turn
        self.assertEqual((t.person, t.kind), ("a", "hand_back"), "the kept place isn't offered again")
        self.tick(2.1 * M)                                    # missed a second time: out
        self.assertIsNone(self.b._ticket_of("a", "gpu0"))
        self.assertEqual(self.holder(), "b")

    def test_f6_with_others_waiting_the_minutes_stay_and_they_move_back_one(self):
        self.bumped_and_back(others=True)
        self.tick(2.1 * M)
        self.assertEqual(self.holder(), "b")
        tk = self.b._ticket_of("a", "gpu0")
        self.assertEqual(tk.saved_minutes, 15, "the minutes owed went with the first miss")
        self.assertFalse(getattr(tk, "parked", False))
        self.b.done("b", "gpu0")
        t = self.b.cards["gpu0"].turn
        self.assertEqual((t.person, t.kind, t.length), ("a", "hand_back", 15 * M))

    def test_f6_a_kept_place_comes_back_after_a_restart(self):
        self.HOME = True
        self.home = tempfile.mkdtemp(prefix="share_c13_")
        self.addCleanup(shutil.rmtree, self.home, True)
        self.b = self.other_board()
        self.b.engine_up("gpu0", PORT, PORT + 1000)
        self.bumped_and_back()
        self.tick(2.1 * M)
        self.b.persist()
        b2 = self.other_board()
        tk = b2._ticket_of("a", "gpu0")
        self.assertIsNotNone(tk)
        self.assertEqual(tk.saved_minutes, 15, "the minutes owed weren't kept")
        self.assertTrue(getattr(tk, "parked", False))


# ============================================================================ TEST critic F7
class TimedGaming(B13):
    def test_f7_a_timed_gaming_running_out_mid_game_goes_on(self):
        s, j = self.b.owner_action({"card": "gpu0", "action": "gaming", "until": "minutes", "minutes": 120})
        self.assertEqual(s, 200, j)
        self.join("a")                                        # someone waits for the card
        self.eff.game = True
        self.tick(120 * M + 1)
        c = self.b.cards["gpu0"]
        self.assertEqual(self.eff.game_calls, 1)
        self.assertIsNotNone(c.hold, "Gaming ended in the middle of the game")
        self.assertEqual(c.hold["kind"], "gaming")
        self.assertAlmostEqual(c.hold["until"], self.clock() + share.GAME_EXTEND_MINUTES * M, delta=2)
        self.assertIsNone(c.turn)
        self.assertEqual(self.eff.turn_starts, [])
        n = self.notes("host", "gaming_extended")
        self.assertEqual(len(n), 1)
        self.assertNotRegex(n[0]["text"], TRAP)
        self.tick(20 * M)
        self.assertEqual(self.eff.game_calls, 1, "the game look must be one-shot, never periodic")
        self.eff.game = False
        self.tick(10 * M + 1)
        self.assertEqual(self.eff.game_calls, 2)
        self.assertIsNone(c.hold)
        self.assertEqual(self.holder(), "a")

    def test_f7_guard_no_game_ends_on_time(self):
        """GUARD: no game up: the card goes back when the time is up."""
        self.b.owner_action({"card": "gpu0", "action": "gaming", "until": "minutes", "minutes": 30})
        self.join("a")
        self.tick(30 * M + 1)
        self.assertIsNone(self.b.cards["gpu0"].hold)
        self.assertEqual(self.holder(), "a")


# ============================================================================ TEST critic F11
class AutoFails(B13):
    def test_f11_the_lines_own_starts_failing_put_the_card_in_error_across_turns(self):
        self.set(turn_minutes=15, idle_minutes=0)
        self.join("a")
        self.start("a")
        self.join("b")
        t = self.b.cards["gpu0"].turn
        self.door_goes_down()                                 # the eGPU dropped: the line restarts it once
        self.assertEqual(len(self.eff.turn_starts), 1)
        self.b.engine_failed("a", "gpu0", "ComfyUI couldn't find the card", auto=True)
        nt = self.b.cards["gpu0"].turn                        # A's turn ended, owed; A is first again ...
        self.assertIsNot(nt, t)
        self.assertEqual((nt.person, nt.kind), ("a", "hand_back"))
        self.assertEqual(len(self.eff.turn_starts), 2)        # ... with a new start for the new turn
        self.assertNotEqual(self.state(), "error")
        self.b.engine_failed("a", "gpu0", "ComfyUI couldn't find the card", auto=True)
        self.assertEqual(self.state(), "error", "a start that can't succeed is asked again turn after turn")
        self.assertEqual(len(self.eff.turn_starts), 2)
        self.assertTrue(self.notes("host", "card_problem"))
        self.assertIsNotNone(self.b._ticket_of("a", "gpu0").saved_minutes)

    def test_f11_the_engine_coming_up_in_between_clears_the_count(self):
        """A start that worked in between: one failure later isn't "twice in a row"."""
        self.set(turn_minutes=15, idle_minutes=0)
        self.join("a")
        self.start("a")
        self.join("b")
        self.door_goes_down()
        self.b.engine_failed("a", "gpu0", "x", auto=True)    # A's turn ends, owed; a new start for A's next
        self.b.engine_up("gpu0", PORT + 9, PORT + 1000)       # ... which works
        self.door_goes_down(PORT + 9)
        self.b.engine_failed("a", "gpu0", "x", auto=True)
        self.assertNotEqual(self.state(), "error")


# ============================================================================ TEST critic F12 (kept)
class Closing(B13):
    def test_f12_guard_closing_notices_carry_closing_true(self):
        """GUARD: the clients tell a closing notice by closing: true, never by its words."""
        self.join("a")
        self.start("a")
        self.join("b")
        self.assertTrue(self.b.closing_notice())
        for p in ("a", "b"):
            n = self.notes(p, "card_paused")[-1]
            self.assertIs(n.get("closing"), True)


# ============================================================================ TEST critic F13
class LeftWhy(B13):
    HOME = True

    def test_f13_you_left_says_why_and_done_says_the_turn_is_over(self):
        self.join("a")
        self.start("a")
        self.join("b")
        self.join("c")
        self.b.leave("b", card_id="gpu0")
        s, j = self.b.admin_action({"action": "remove", "ticket": self.b._ticket_of("c", "gpu0").id})
        self.assertEqual(s, 200, j)
        self.b.done("a", "gpu0")
        self.tick(1)
        got = {p: self.cardv(p)["you_left"] for p in ("a", "b", "c", "d")}
        self.assertEqual(got, {"a": "done", "b": "leave", "c": "removed", "d": False})
        kind, msg, details = self.b.submit_begin("a", "gpu0")
        self.assertEqual(kind, "refuse")
        self.assertEqual(msg, "Your turn is over. Get back in line to run pictures.")
        self.assertNotRegex(msg + details, TRAP)
        self.assertIn("is over", self.b.admit("a", "gpu0", "html").text)
        self.assertIn("The owner took you out", self.b.admit("c", "gpu0", "html").text)
        self.b.persist()
        b2 = self.other_board()                               # (a restart keeps why)
        got2 = {p: next(c for c in b2.view(p)["cards"] if c["id"] == "gpu0")["you_left"] for p in ("a", "b", "c")}
        self.assertEqual(got2, {"a": "done", "b": "leave", "c": "removed"})


# ============================================================================ TEST critic F14
class HoldsSaved(B13):
    HOME = True

    def test_f14_gaming_and_use_now_survive_a_long_crash_in_share_json(self):
        self.b.engine_up("gpu1", PORT + 1, PORT + 1001)
        s, j = self.b.owner_action({"card": "gpu0", "action": "gaming", "until": "minutes", "minutes": 120})
        self.assertEqual(s, 200, j)
        s, j = self.b.owner_action({"card": "gpu1", "action": "use_now", "how": "now"})
        self.assertEqual(s, 200, j)
        until = self.b.cards["gpu0"].hold["until"]
        self.clock.advance(share.LINE_MAX_AGE_S + 60)        # (share_line.json is too old to be read back)
        b2 = self.other_board()
        h0, h1 = b2.cards["gpu0"].hold, b2.cards["gpu1"].hold
        self.assertIsNotNone(h0, "the Gaming hold was lost with the crash")
        self.assertEqual((h0["kind"], h0["until"]), ("gaming", until))
        self.assertEqual(h1["kind"], "use_now")
        b2.owner_action({"card": "gpu0", "action": "give_back"})
        b3 = self.other_board()
        self.assertIsNone(b3.cards["gpu0"].hold, "a hold given back came back")
        self.assertEqual(b3.cards["gpu1"].hold["kind"], "use_now")


if __name__ == "__main__":
    unittest.main(verbosity=2)
