"""Phase-2 core fixes, round 16 (share.py): one test per item fixed from the round-7 reports - "TEST critic saturday"
P1-1, P2-1..P2-3, P3-1..P3-7; "TEST core" 2, 3, 5, 6 (1 and 4 are the critic's P2-2 / P3-2); "TEST critic evening"
P3-A, P3-C, P3-D, P3-E (the line's half), P3-F; "TEST pages" N6 (the line's half); the client's "problem" flag and
D-B's core way. The host.py halves (P3-E's look after the give-back, P3-F end to end, core 3 at the door, leftovers
info 3) are in test_phase2_core16_host. Each test fails on share.py.bak16 (the copy from before these fixes); the
few marked GUARD pass on both and keep behaviour that must not change.

  D:\\ComfyUI_windows_portable\\python_embeded\\python.exe node\\tests\\test_phase2_core16_share.py [-v]

A FAKE clock and fake effects (test_phase2_core13_share's). No sockets, no processes, nothing outside a
throwaway folder."""
from __future__ import annotations

import os
import re
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
NODE = os.path.dirname(HERE)
for p in (HERE, NODE):
    if p not in sys.path:
        sys.path.insert(0, p)

import share  # noqa: E402
from test_phase2_core15_share import B15, CARDS_GPU0_GONE, CARDS_OK, CUDA_FAIL  # noqa: E402
from test_phase2_share import M, PORT, item  # noqa: E402

TRAP = re.compile(r"busy|try again in a moment|\bthink|\btools?\b", re.I)
P1 = PORT + 1


class B16(B15):
    def turn(self, card="gpu0"):
        return self.b.cards[card].turn

    def drop(self):
        self.eff.cards_ = CARDS_GPU0_GONE

    def back(self):
        self.eff.cards_ = CARDS_OK

    def show(self, running, pending, port=PORT):
        """The fake ComfyUI's queue is now this, and the watcher has seen it (a status broadcast)."""
        self.eff.running, self.eff.pending = [list(x) for x in running], [list(x) for x in pending]
        self.b.queue_seen(port, running, pending)

    def restart(self):
        """The AI Suite closes (closing_notice, shutdown) and starts again on the same home: a new board, no engine
        up yet."""
        self.b.closing_notice()
        self.b.shutdown()
        self.clock.advance(5)
        self.eff.running, self.eff.pending = [], []
        self.b = self.other_board()
        return self.b


# ============================================================================ critic saturday P1-1
class IdleFromLastPicture(B16):
    def test_p1_1_a_batch_longer_than_the_idle_time_isnt_idle(self):
        self.set(turn_minutes=30, idle_minutes=3, warn_minutes=0)
        self.join("a")
        self.start("a")
        self.join("b")
        self.b.watch_state(PORT, True)
        kind, tid, _r = self.b.submit_begin("a", "gpu0")
        self.assertEqual(kind, "allow")
        self.b.submit_end("gpu0", tid, True)
        jobs = [item(f"p{i}", "a") for i in range(4)]             # 4 pictures, 2.5 minutes each
        self.show(jobs[:1], jobs[1:])
        for i in range(1, 4):
            self.tick(2.5 * M)
            self.show(jobs[i:i + 1], jobs[i + 1:])
        self.tick(2.5 * M)
        self.show([], [])                                          # the batch is over, 10 minutes after the submit
        self.tick(2)
        self.assertEqual(self.holder(), "a", "the turn was handed on 2 s after the batch ended: "
                                             + str([n["text"] for n in self.notes("a", "turn_ended")]))
        self.tick(3 * M)                                           # 3 minutes with nothing run: now it's idle
        self.assertEqual(self.holder(), "b")
        self.assertEqual(self.notes("a", "turn_ended")[-1]["why"], "idle")


# ============================================================================ critic saturday P2-1
class OnlyRealContenders(B16):
    def test_p2_1_a_blocked_waiter_doesnt_cut_the_turn(self):
        t = self.a_holds_b_waits()
        self.assertIsNotNone(t.deadline)
        s, j = self.b.put_person("b", {"blocked_until": "manual"})
        self.assertEqual(s, 200, j)
        self.assertIsNone(t.deadline, "a blocked computer still makes the turn contended")
        self.tick(16 * M)
        self.assertEqual(self.holder(), "a")
        self.assertEqual(self.notes("a", "turn_ending") + self.notes("a", "turn_ended"), [])

    def test_p2_1_a_paused_card_doesnt_cut_the_turn(self):
        self.a_holds_b_waits()
        s, j = self.b.owner_action({"card": "gpu0", "action": "pause"})
        self.assertEqual(s, 200, j)
        self.tick(16 * M)
        self.assertEqual(self.holder(), "a")

    def test_p2_1_only_my_vips_doesnt_cut_a_vip_for_someone_who_cant_have_it(self):
        self.vip("a")
        self.a_holds_b_waits()                                    # (a VIP's turn: 30 minutes)
        self.set(access="vip_only")
        self.tick(31 * M)
        self.assertEqual(self.holder(), "a")

    def test_p2_1_one_card_each_doesnt_cut_for_someone_holding_the_other_card(self):
        self.set(turn_minutes=15, idle_minutes=0)
        self.b.engine_up("gpu1", P1, P1 + 1000)
        self.join("b", "gpu1")
        self.start("b", "gpu1")                                   # B holds the 4050
        self.join("a")
        self.start("a")                                           # A holds the 5070 Ti, C waits for it
        self.join("c")
        self.join("a", "gpu1")                                    # A waits for the 4050 too: one card each
        self.assertIsNone(self.turn("gpu1").deadline)
        self.tick(16 * M)
        self.assertEqual(self.holder("gpu1"), "b", "B was cut on the 4050 for A, who held the other card")

    def test_p2_1_someone_away_doesnt_cut_the_turn_and_coming_back_does(self):
        self.set(turn_minutes=5, idle_minutes=0)
        self.join("a")
        self.start("a")
        self.join("b", present=False)
        self.tick(share.AWAY_S + 1)
        self.assertEqual(self.b._ticket_of("b", "gpu0").state, "away")
        self.assertIsNone(self.turn().deadline)
        self.tick(3 * M)                                          # past A's 5 minutes
        self.assertEqual(self.holder(), "a")
        self.b.seen("b")                                          # B's long-poll: back
        self.assertIsNotNone(self.turn().deadline, "B is back waiting, but the turn has no deadline")

    def test_p2_1_has_the_card_now_names_who_can_take_it(self):
        self.set(turn_minutes=15, idle_minutes=0, finish="stop_now")
        self.join("a")
        self.start("a")
        self.join("c")
        self.join("b")
        s, j = self.b.put_person("c", {"blocked_until": "manual"})
        self.assertEqual(s, 200, j)
        self.tick(16 * M)
        self.assertEqual(self.holder(), "b")
        self.assertIn("Bob has the card now", self.notes("a", "turn_ended")[-1]["text"])

    def test_p2_1_guard_a_real_waiter_still_cuts_it(self):
        """GUARD: someone who can take the card: the turn ends at its time."""
        self.a_holds_b_waits()
        self.tick(16 * M)
        self.assertEqual(self.holder(), "b")

    def test_p2_1_idle_isnt_handed_on_for_someone_who_cant_have_it(self):
        self.set(turn_minutes=30, idle_minutes=3, warn_minutes=0)
        self.join("a")
        self.start("a")
        self.join("b")
        s, j = self.b.put_person("b", {"blocked_until": "manual"})
        self.assertEqual(s, 200, j)
        self.tick(5 * M)                                          # A runs nothing for 5 minutes
        self.assertEqual(self.holder(), "a", "A's turn was handed on as idle for a blocked computer: "
                                             + str([n["text"] for n in self.notes("a", "turn_ended")]))
        s, j = self.b.put_person("b", {"blocked_until": None})   # B may take it again: now A's idle time counts
        self.assertEqual(s, 200, j)
        # (round 17, critic evening P3-4: from the moment B could take it - A gets the whole idle time from then)
        self.tick(1)
        self.assertEqual(self.holder(), "a")
        self.tick(3 * M)
        self.assertEqual(self.holder(), "b")


# ============================================================================ critic saturday P2-2 = core 1
class RestartWhileEnding(B16):
    def ending_then_restart(self, end):
        self.with_home()
        self.a_holds_b_waits(finish="let_finish", finish_max_minutes=5)
        self.eff.running = [item("ra", "a")]
        end()
        t = self.turn()
        self.assertTrue(t is not None and t.drain and t.drain["step"] == "running", "no drain under way")
        b2 = self.restart()
        b2.engine_up("gpu0", PORT, PORT + 1000)
        tk = b2._ticket_of("a", "gpu0")
        self.assertTrue(tk is None or (tk.bumped_at is None and tk.saved_minutes is None),
                        "a turn ending for its person's own reason came back as a hand-back")
        s, j = b2.join("b", "gpu0")                               # B checks in first
        self.assertEqual(s, 200, j)
        self.assertEqual(self.holder(), "b", "the card waited for the person whose turn was ending")
        return b2, tk

    def test_p2_2_done(self):
        _b2, tk = self.ending_then_restart(lambda: self.b.done("a", "gpu0"))
        # (its running picture was saved on the way out: A is back in line - at the back - for it)
        self.assertIsNotNone(tk)

    def test_p2_2_leave_and_its_picture_isnt_saved_on_the_way_out(self):
        b2, tk = self.ending_then_restart(lambda: self.b.leave("a", card_id="gpu0"))
        self.assertIsNone(tk)
        self.assertEqual(b2.saved.get(("a", "gpu0")) or [], [], "a Leave's picture was saved on the way out")

    def test_p2_2_time_up(self):
        def time_up():
            self.tick(16 * M)
        self.ending_then_restart(time_up)

    def test_p2_2_the_owners_end_turn_stays_ended(self):
        b2, tk = self.ending_then_restart(lambda: self.b.admin_action({"action": "end_turn", "card": "gpu0"}))
        self.assertIsNone(tk)
        self.assertEqual(self.cardv("a")["you_left"], "ended")

    def test_p2_2_guard_a_bump_still_comes_back_first(self):
        """GUARD: a turn draining toward the owner's use (Use it now after the picture) is a hand-back."""
        self.with_home()
        self.a_holds_b_waits(finish="let_finish", finish_max_minutes=5)
        self.eff.running = [item("ra", "a")]
        self.b.owner_action({"card": "gpu0", "action": "use_now", "how": "after_job"})
        b2 = self.restart()
        tk = b2._ticket_of("a", "gpu0")
        self.assertIsNotNone(tk.bumped_at)
        self.assertEqual(b2.line_order("gpu0")[0].person, "a")


# ============================================================================ critic saturday P2-3
class BackFromAway(B16):
    def test_p2_3_back_through_a_long_poll_on_a_free_card_is_offered_it(self):
        self.set(turn_minutes=15, idle_minutes=0)
        self.join("a")
        self.start("a")
        self.join("b", present=False)
        self.tick(share.AWAY_S + 1)                               # B's laptop sleeps: away
        self.b.done("a", "gpu0")                                  # B is skipped once: the card is free
        self.assertIsNone(self.holder())
        self.b.state("b", since=self.b.rev, wait=0.05)            # B's hub polls again
        self.assertEqual(self.holder(), "b")


# ============================================================================ critic saturday P3-1
class LongHandBack(B16):
    def test_p3_1_a_vip_hand_back_owed_355_minutes_survives_a_restart(self):
        self.with_home()
        self.set(turn_minutes=120, idle_minutes=0, vip_turn_x=3)
        self.vip("a")
        self.join("a")
        self.start("a")
        self.join("b")
        self.tick(5 * M)
        s, j = self.b.owner_action({"card": "gpu0", "action": "use_now", "how": "now"})
        self.assertEqual(s, 200, j)
        self.assertEqual(self.b._ticket_of("a", "gpu0").saved_minutes, 355)
        self.b.persist()
        self.clock.advance(5)
        b2 = self.other_board()
        tk = b2._ticket_of("a", "gpu0")
        self.assertEqual((tk.saved_minutes, tk.bumped_at is not None), (355, True))
        self.assertEqual(b2.line_order("gpu0")[0].person, "a")


# ============================================================================ critic saturday P3-2 = core 4
class NextUp(B16):
    def test_p3_2_youre_next_only_to_someone_who_can_be_offered_the_card(self):
        self.set(turn_minutes=15, idle_minutes=0)
        self.vip("a")
        self.join("c")
        self.start("c")
        self.join("b")
        self.join("a")
        self.set(access="vip_only")                               # B isn't a VIP: kept out, place kept
        self.b.done("c", "gpu0")
        self.assertEqual(self.holder(), "a")
        self.assertEqual(self.notes("b", "next_up"), [], "a kept-out guest was told \"You're next\"")

    def test_p3_2_youre_next_is_taken_back_when_they_are_kept_out_or_blocked(self):
        for change in ({"access": "vip_only"}, {"blocked_until": "manual"}):
            self.setUp()
            self.set(turn_minutes=15, idle_minutes=0)
            self.join("c")
            self.start("c")
            self.join("a")
            self.join("b")
            self.b.done("c", "gpu0")                              # A's turn offered: B is told "You're next"
            self.assertEqual(len(self.notes("b", "next_up")), 1)
            if "access" in change:
                self.set(**change)
            else:
                self.b.put_person("b", change)
            self.assertEqual(self.notes("b", "next_up"), [], change)

    def test_p3_2_guard_someone_who_can_still_hears_it(self):
        """GUARD"""
        self.set(turn_minutes=15, idle_minutes=0)
        self.join("c")
        self.start("c")
        self.join("a")
        self.join("b")
        self.b.done("c", "gpu0")
        self.assertEqual(len(self.notes("b", "next_up")), 1)


# ============================================================================ critic saturday P3-3
class StaleYourTurn(B16):
    def test_p3_3_an_offered_turn_ended_by_gaming_takes_its_start_within_notice_back(self):
        self.set(showup_minutes=2, idle_minutes=0)
        self.join("a")                                            # offered, not started
        self.assertTrue(self.notes("a", "your_turn"))
        s, j = self.b.owner_action({"card": "gpu0", "action": "gaming"})
        self.assertEqual(s, 200, j)
        self.assertEqual(self.notes("a", "your_turn"), [])

    def test_p3_3_an_offered_turn_ended_by_a_block_takes_its_notice_back(self):
        self.set(showup_minutes=2, idle_minutes=0)
        self.join("a")                                            # offered, not started
        self.assertTrue(self.notes("a", "your_turn"))
        s, j = self.b.put_person("a", {"blocked_until": "manual"})
        self.assertEqual(s, 200, j)
        self.assertIsNone(self.holder())
        self.assertEqual(self.notes("a", "your_turn"), [], "\"Start within 2:00\" stays after the turn went")


# ============================================================================ critic saturday P3-4
class RatesAfterAClockStep(B16):
    def test_p3_4_check_again_after_the_clock_stepped_back_an_hour(self):
        s, j = self.b.check_again("a", "gpu0")
        self.assertEqual(s, 200, j)
        self.clock.advance(-3600)
        s, j = self.b.check_again("a", "gpu0")
        self.assertEqual(s, 200, j)


# ============================================================================ critic saturday P3-5
class LateUnblock(B16):
    def test_p3_5_a_block_that_ended_while_the_clock_ran_late_is_cleared(self):
        self.join("b")
        self.start("b")
        self.join("a")
        s, j = self.b.put_person("a", {"blocked_until": "hour"})
        self.assertEqual(s, 200, j)
        self.b.done("b", "gpu0")
        self.assertIsNone(self.holder())                          # (A is blocked)
        self.tick(3600 + 5)                                       # the clock wakes 5 s late
        self.assertIsNone(self.b.people["a"]["blocked_until"])
        self.assertEqual(self.holder(), "a", "A waits first in line on a free card")


# ============================================================================ critic saturday P3-6
class StartedAt(B16):
    def test_p3_6_job_start_times_go_with_the_engine(self):
        self.b.queue_seen(PORT, [item("x1", "a")], [])
        self.assertEqual(len(self.b.cards["gpu0"].started_at), 1)
        self.b.engine_down(PORT)
        self.assertEqual(self.b.cards["gpu0"].started_at, {})


# ============================================================================ critic saturday P3-7
class Estimates(B16):
    def etas(self, card="gpu0"):
        e = self.b.etas(self.b.cards[card])
        return {t.person: e.get(t.id) for t in self.b.line_order(card)}

    def test_p3_7_someone_blocked_ahead_adds_no_wait(self):
        self.set(turn_minutes=15, idle_minutes=0, finish="stop_now")
        self.join("a")
        self.start("a")
        self.join("b")
        self.join("c")
        first = self.etas()["b"]
        s, j = self.b.put_person("b", {"blocked_until": "manual"})
        self.assertEqual(s, 200, j)
        e = self.etas()
        self.assertIsNone(e["b"])
        self.assertEqual(e["c"], first, "a blocked person ahead still adds a whole turn")

    def test_p3_7_someone_away_ahead_adds_no_wait(self):
        self.set(turn_minutes=15, idle_minutes=0, finish="stop_now")
        self.join("a")
        self.start("a")
        self.join("b", present=False)
        self.join("c")
        first = self.etas()["b"]
        self.tick(share.AWAY_S + 1)
        e = self.etas()
        self.assertEqual(self.b._ticket_of("b", "gpu0").state, "away")
        self.assertIsNone(e["b"])
        self.assertEqual(e["c"][1], first[1])

    def test_p3_7_one_card_each_has_no_estimate(self):
        self.set(turn_minutes=15, idle_minutes=0)
        self.b.engine_up("gpu1", P1, P1 + 1000)
        self.join("b", "gpu1")
        self.start("b", "gpu1")
        self.join("a")
        self.start("a")
        self.join("c")
        self.join("a", "gpu1")
        self.assertIsNone(self.etas("gpu1")["a"], "A holds the other card: told 0-5 minutes")

    def test_p3_7_let_it_finish_adds_to_the_upper_bound(self):
        self.set(turn_minutes=15, idle_minutes=0, finish="let_finish", finish_max_minutes=10)
        self.join("a")
        self.start("a")
        self.join("b")
        self.assertEqual(self.etas()["b"][1], 25)
        self.set(finish="stop_now")
        self.assertEqual(self.etas()["b"][1], 15)


# ============================================================================ TEST core 2 (P2-1 not fully fixed)
class LostEngine(B16):
    def test_core2_check_again_before_the_drain_ends_doesnt_give_the_next_turn_that_comfyui(self):
        self.a_holds_b_waits(finish="let_finish", finish_max_minutes=5)
        self.eff.running = [item("ra", "a")]
        self.b.done("a", "gpu0")                                  # A's last picture is let finish
        self.assertEqual(self.turn().drain["step"], "running")
        self.drop()
        self.b.ensure_cards(force=True)                           # (a hung CUDA call: the card read finds it gone)
        self.assertIsNotNone(self.b.cards["gpu0"].error)
        self.back()                                               # the eGPU is back ...
        s, j = self.b.check_again("b", "gpu0")                    # ... and Check again comes before the drain ends
        self.assertEqual(s, 200, j)
        self.eff.running = []
        self.tick(share.DRAIN_RECHECK_S + 1)                      # A's picture is over: the drain ends
        self.assertIsNone(self.turn())
        self.assertEqual(self.eff.released, [PORT], "the ComfyUI that lost its card wasn't given back")
        self.assertIsNone(self.holder(), "B's turn was offered on the ComfyUI that lost its card")
        self.assertFalse(self.b.needs_engine(PORT))
        self.door_goes_down()                                     # (the release closed its door, kept for B)
        self.assertEqual(self.holder(), "b")
        self.assertEqual(self.eff.turn_starts[-1][:2], ("gpu0", "b"), "no fresh ComfyUI for B's turn")

    def test_core2_check_again_before_the_errors_own_drain_step(self):
        self.a_holds_b_waits()
        self.deferred()
        self.drop()
        self.b.ensure_cards(force=True)                           # A's turn ends "error"; its drain hasn't run
        self.back()
        s, j = self.b.check_again("b", "gpu0")
        self.assertEqual(s, 200, j)
        self.run_deferred()
        self.assertEqual(self.eff.released, [PORT])
        self.assertIsNone(self.holder())
        self.door_goes_down()
        t = self.turn()
        self.assertEqual((t.person, t.kind), ("a", "hand_back"))

    def test_core2_guard_the_engine_isnt_given_back_twice(self):
        """GUARD: a drop with no turn gives the engine back once; Check again before its door closed doesn't again."""
        self.drop()
        self.b.ensure_cards(force=True)
        self.back()
        self.b.check_again("a", "gpu0")
        self.assertEqual(self.eff.released, [PORT])


# ============================================================================ TEST core 3
class HoldKeepsWaitingGuestsOut(B16):
    def test_core3_under_gaming_with_his_engine_up_a_waiting_guests_look_is_kept(self):
        self.a_holds_b_waits()
        s, j = self.b.owner_action({"card": "gpu0", "action": "gaming"})
        self.assertEqual(s, 200, j)
        self.door_goes_down()
        self.b.engine_up("gpu0", PORT, PORT + 1000, by=share.OWNER_ID)    # his own ComfyUI during Gaming
        for cls in ("read", "ws", "html", "userdata"):
            d = self.b.admit("b", "gpu0", cls)
            self.assertEqual((d.kind, d.kept, d.status), ("wait", True, 409), (cls, d))
            self.assertNotRegex(d.text, TRAP)
        d = self.b.admit("e", "gpu0", "read")                     # (someone with no place in line looks)
        self.assertEqual((d.kind, d.kept), ("wait", True))

    def test_core3_under_his_stop_hold_too(self):
        self.a_holds_b_waits()
        self.b.owner_stopped(port=PORT)
        self.door_goes_down()
        self.assertEqual(self.hold(), "use_now")
        self.b.engine_up("gpu0", PORT, PORT + 1000, by=share.OWNER_ID)    # he starts it again himself
        d = self.b.admit("b", "gpu0", "read")
        self.assertEqual((d.kind, d.kept), ("wait", True))

    def test_core3_guard_use_it_now_still_lets_them_get_ready(self):
        """GUARD: a plain Use it now (his pictures go first): waiting guests may still look and get ready."""
        self.a_holds_b_waits()
        self.b.owner_action({"card": "gpu0", "action": "use_now", "how": "now"})
        self.assertEqual(self.b.admit("b", "gpu0", "read").kind, "view")


# ============================================================================ TEST core 5
class TwoRestarts(B16):
    def test_core5a_an_earlier_restarts_marker_doesnt_beat_this_restarts_holder(self):
        self.with_home()
        self.a_holds_b_waits()
        self.b.persist()
        self.clock.advance(5)
        b = self.b = self.other_board()                           # restart 1: A's turn restored, A not back
        self.assertIsNotNone(b._ticket_of("a", "gpu0").bumped_at)
        s, j = b.put_person("a", {"blocked_until": "manual"})     # A blocked meanwhile: B gets the card
        self.assertEqual(s, 200, j)
        b.engine_up("gpu0", PORT, PORT + 1000)
        self.join("b")
        self.assertEqual(self.holder(), "b")
        self.start("b")
        self.clock.advance(M)
        b.persist()
        self.clock.advance(5)
        b = self.b = self.other_board()                           # restart 2: B held the card
        b.engine_up("gpu0", PORT, PORT + 1000)
        s, j = b.put_person("a", {"blocked_until": None})
        self.assertEqual(s, 200, j)
        s, j = b.join("a", "gpu0")                                # A checks in first
        self.assertEqual(s, 200, j)
        self.assertIsNone(self.holder(), "A's marker from restart 1 took the card B held at restart 2")
        b.join("b", "gpu0")
        self.assertEqual(self.holder(), "b")

    def test_core5b_dones_409_still_offers_a_restored_place_its_card(self):
        self.with_home()
        self.a_holds_b_waits()
        self.b.persist()
        self.clock.advance(5)
        b = self.b = self.other_board()
        b.engine_up("gpu0", PORT, PORT + 1000)
        s, j = b.done("a", "gpu0")                                # A's old page's Done: no turn here
        self.assertEqual(s, 409, j)
        self.assertEqual(self.holder(), "a", "A checked in, but the card waits for the next request")

    def test_core5b_let_next_gos_answer_still_offers_a_restored_place_its_card(self):
        self.with_home()
        self.set(turn_minutes=15, idle_minutes=0)
        self.join("a")
        self.start("a")                                           # A alone holds the card
        self.b.persist()
        self.clock.advance(5)
        b = self.b = self.other_board()
        b.engine_up("gpu0", PORT, PORT + 1000)
        s, j = b.let_next_go("a", card_id="gpu0")                 # A's old page: "let the next person go first"
        self.assertEqual(s, 409, j)                               # ("Nobody is behind you in line.")
        self.assertEqual(self.holder(), "a", "A checked in, but the card waits for the next request")


# ============================================================================ TEST core 6 = critic evening P3-B
class KeptSavedPictures(B16):
    def test_core6_a_kept_persons_saved_pictures_dont_keep_comfyui(self):
        self.join("b")
        self.start("b")
        self.join("a")
        s, _ans = self.b.save_picture("a", "gpu0", {"prompt": {"1": {"class_type": "X"}}})
        self.assertEqual(s, 200)
        self.eff.changed.clear()
        self.set(access="nobody")
        self.assertIn(PORT, self.eff.changed, "the host's hold on the engine wasn't asked to look again")
        self.b.done("b", "gpu0")
        self.assertIsNone(self.holder())
        self.assertFalse(self.b.needs_engine(PORT), "A's saved pictures keep ComfyUI up under Nobody right now")

    def test_core6_guard_with_everyone_they_still_do(self):
        """GUARD"""
        self.join("b")
        self.start("b")
        self.join("a")
        self.b.save_picture("a", "gpu0", {"prompt": {"1": {"class_type": "X"}}})
        self.b.owner_action({"card": "gpu0", "action": "pause"})
        self.b.done("b", "gpu0")
        self.assertTrue(self.b.needs_engine(PORT))


# ============================================================================ critic evening P3-A
class EndTurnEndsIt(B16):
    TEXT = ("The owner ended your turn on the RTX 5070 Ti. Your 2 saved pictures are kept for your next turn — get "
            "back in line any time.")

    def test_p3_a_end_turn_with_saved_pictures_ends_the_turn(self):
        self.a_holds_b_waits(finish="stop_now")
        self.eff.pending = [item("p1", "a"), item("p2", "a")]
        s, j = self.b.admin_action({"action": "end_turn", "card": "gpu0"})
        self.assertEqual(s, 200, j)
        self.assertIsNone(self.b._ticket_of("a", "gpu0"), "End turn put them back in line")
        self.assertEqual(self.holder(), "b")
        self.assertEqual(self.notes("a", "turn_ended")[-1]["text"], self.TEXT)
        self.assertEqual(self.cardv("a")["you_left"], "ended")
        self.assertEqual(len(self.b.saved[("a", "gpu0")]), 2)

    def test_p3_a_nobody_waiting_doesnt_give_it_straight_back(self):
        self.set(turn_minutes=15, idle_minutes=0, finish="stop_now")
        self.join("a")
        self.start("a")
        self.eff.pending = [item("p1", "a")]
        self.b.admin_action({"action": "end_turn", "card": "gpu0"})
        self.assertIsNone(self.holder())
        self.assertIn("Your 1 saved picture is kept for your next turn", self.notes("a", "turn_ended")[-1]["text"])
        s, j = self.b.join("a", "gpu0")                           # Get back in line: their picture runs then
        self.assertEqual(s, 200, j)
        self.assertEqual(self.holder(), "a")


# ============================================================================ critic evening P3-C
class RestoredHolderReadsReady(B16):
    def test_p3_c_the_card_waiting_for_its_restored_holder_reads_ready(self):
        self.with_home()
        self.a_holds_b_waits()
        self.b.persist()
        self.clock.advance(5)
        b = self.b = self.other_board()                           # (no engine up yet after the restart)
        s, j = b.join("b", "gpu0")                                # B checks in; the card waits for A
        self.assertEqual(s, 200, j)
        drop_at = b._ticket_of("a", "gpu0").drop_at
        v = self.cardv("b")
        self.assertEqual(v["state"], "ready")
        h = v["holder"]
        self.assertEqual((h["name"], h["kind"], h["you"], h["ready_by"], h["started"], h.get("restored")),
                         ("Ann", "hand_back", False, round(drop_at, 1), None, True))
        o = self.cardv("host", owner=True)
        self.assertEqual((o["state"], o["holder"]["id"]), ("ready", "a"))
        code, ans = b.engine_start_check("b", "gpu0")
        self.assertEqual(code, 409)
        self.assertTrue(ans["error"].startswith("It isn't your turn on the RTX 5070 Ti yet."), ans)

    def test_p3_c_guard_after_drop_at_it_is_bs(self):
        """GUARD: A never comes back: at drop_at B gets the card."""
        self.with_home()
        self.a_holds_b_waits()
        self.b.persist()
        self.clock.advance(5)
        b = self.b = self.other_board()
        b.engine_up("gpu0", PORT, PORT + 1000)
        self.join("b")
        self.tick(share.RESTORE_CHECKIN_S + 1)
        self.assertEqual(self.holder(), "b")


# ============================================================================ critic evening P3-D
class PauseDuringATurn(B16):
    def test_p3_d_a_pause_doesnt_tell_the_person_whose_turn_runs(self):
        self.a_holds_b_waits()
        s, j = self.b.owner_action({"card": "gpu0", "action": "pause"})
        self.assertEqual(s, 200, j)
        self.assertEqual(self.notes("a", "card_paused"), [])
        self.assertEqual(len(self.notes("b", "card_paused")), 1)

    def test_p3_d_nor_the_person_whose_turn_is_offered(self):
        self.set(showup_minutes=2, idle_minutes=0)
        self.join("a")                                            # offered
        self.join("b")
        self.b.owner_action({"card": "all", "action": "pause"})
        self.assertEqual(self.notes("a", "card_paused"), [])
        self.assertEqual(len(self.notes("b", "card_paused")), 1)


# ============================================================================ critic evening P3-E (the line's half)
class OwnersWindowOnALostEngine(B16):
    TEXT = ("The RTX 5070 Ti went offline while your own ComfyUI window had it open. Close that window so the next "
            "turn starts a fresh ComfyUI.")

    def test_p3_e_the_owner_is_told_to_close_his_window(self):
        self.a_holds_b_waits()
        self.drop()
        self.b.ensure_cards(force=True)
        self.assertEqual(self.eff.released, [PORT])
        self.assertEqual(self.b.release_reason(PORT), "offline")
        self.b.engine_kept_by_owner(PORT, "offline")             # (host.py: his window still holds it)
        n = self.notes("host", "offline_window")
        self.assertEqual([x["text"] for x in n], [self.TEXT])
        self.assertNotRegex(n[0]["text"], TRAP)


# ============================================================================ critic evening P3-F
class EngineBlip(B16):
    def test_p3_f_a_second_card_error_with_the_card_there_starts_a_fresh_comfyui_for_the_turn(self):
        t = self.a_holds_b_waits()
        self.eff.pending = [item("p2", "a")]
        self.assertTrue(self.b.engine_error(PORT, CUDA_FAIL))     # read: the card is there (the blip was over)
        self.assertIsNone(self.b.cards["gpu0"].error)
        self.assertEqual(self.eff.released, [])
        self.clock.advance(20)
        self.b.engine_error(PORT, CUDA_FAIL)                      # every picture still fails
        self.assertEqual(self.eff.released, [PORT], "the broken ComfyUI keeps the turn")
        self.assertEqual(self.b.release_reason(PORT), "blip")
        self.assertEqual([s["prompt_id"] for s in self.b.saved[("a", "gpu0")]], ["p2"], "A's waiting picture lost")
        self.door_goes_down()                                     # (the release closed its door, kept for A's turn)
        self.assertIs(self.turn(), t)
        self.assertTrue(t.restarting)
        self.assertIsNotNone(t.pause_since, "the turn's clock runs while its fresh ComfyUI starts")
        self.assertEqual(self.eff.turn_starts[-1], ("gpu0", "a", t.id))
        self.b.engine_up("gpu0", PORT, PORT + 1000)               # the fresh one
        self.assertFalse(t.restarting)
        self.assertEqual(self.eff.subs[-1]["prompt_id"], "p2", "A's saved picture didn't run on the fresh one")

    def test_p3_f_the_same_failure_heard_twice_counts_once(self):
        """(the watcher's socket and the history look may both hear one picture's failure: by its prompt id)"""
        self.a_holds_b_waits()
        self.assertTrue(self.b.engine_error(PORT, CUDA_FAIL, "p1"))
        self.b.engine_error(PORT, CUDA_FAIL, "p1")
        self.assertEqual(self.eff.released, [])
        self.b.engine_error(PORT, CUDA_FAIL, "p2")
        self.assertEqual(self.eff.released, [PORT])

    def test_p3_f_guard_the_owners_own_pictures_or_no_turn_give_nothing_back(self):
        """GUARD"""
        self.assertTrue(self.b.engine_error(PORT, CUDA_FAIL))
        self.clock.advance(20)
        self.b.engine_error(PORT, CUDA_FAIL)
        self.assertEqual(self.eff.released, [])

    def test_p3_f_guard_out_of_memory_never_counts(self):
        """GUARD"""
        self.a_holds_b_waits()
        self.assertFalse(self.b.engine_error(PORT, "torch.OutOfMemoryError: CUDA out of memory."))
        self.b.engine_error(PORT, "torch.OutOfMemoryError: CUDA out of memory.")
        self.assertEqual(self.eff.released, [])


# ============================================================================ TEST pages N6 (the line's half)
class BumpingReason(B16):
    def test_n6_give_turn_says_given(self):
        self.a_holds_b_waits(finish="let_finish", finish_max_minutes=5)
        self.join("c")
        self.eff.running = [item("ra", "a")]
        s, j = self.b.admin_action({"action": "give_turn", "card": "gpu0", "person": "c"})
        self.assertEqual(s, 200, j)
        self.assertEqual(self.cardv("a")["holder"]["bumping"], "given")

    def test_n6_guard_their_own_done_is_false(self):
        """GUARD"""
        self.a_holds_b_waits(finish="let_finish", finish_max_minutes=5)
        self.eff.running = [item("ra", "a")]
        self.b.done("a", "gpu0")
        self.assertIs(self.cardv("a")["holder"]["bumping"], False)


# ============================================================================ client: the "problem" flag
class ProblemFlag(B16):
    def test_client_the_owners_view_says_problem_while_the_card_problem_drain_runs(self):
        self.a_holds_b_waits()
        self.assertIs(self.cardv("host", owner=True)["problem"], False)
        self.deferred()
        self.drop()
        self.b.ensure_cards(force=True)
        v = self.cardv("host", owner=True)
        self.assertEqual((v["state"], v["problem"]), ("draining", True))
        self.run_deferred()
        self.assertIs(self.cardv("host", owner=True)["problem"], True)


# ============================================================================ client D-B (the core's way)
class HoldNoticesGoWithTheHold(B16):
    def test_db_give_back_takes_back_the_stop_hold_notice(self):
        self.a_holds_b_waits()
        self.b.owner_stopped(port=PORT)
        self.door_goes_down()
        self.assertEqual(len(self.notes("host", "stop_hold")), 1)
        s, j = self.b.owner_action({"card": "gpu0", "action": "give_back"})
        self.assertEqual(s, 200, j)
        self.assertEqual(self.notes("host", "stop_hold"), [])
        self.b.owner_action({"card": "gpu0", "action": "use_now", "how": "now"})
        self.assertEqual(self.notes("host", "stop_hold"), [], "the old Stop's notice is back with the new hold")

    def test_db_waiting_on_your_hold_goes_when_a_timed_hold_ends(self):
        self.join("b")
        s, j = self.b.owner_action({"card": "gpu0", "action": "use_now", "how": "now", "until": "minutes",
                                    "minutes": 20})
        self.assertEqual(s, 200, j)
        self.tick(share.HOLD_NOTICE_S + 1)
        self.assertEqual(len(self.notes("host", "waiting_on_your_hold")), 1)
        self.tick(20 * M)
        self.assertIsNone(self.hold())
        self.assertEqual(self.notes("host", "waiting_on_your_hold"), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
