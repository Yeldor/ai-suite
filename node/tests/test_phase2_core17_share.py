"""Phase-2 core fixes, round 17 (share.py): one test per item fixed from the round-8 reports - "TEST critic evening"
P2-1 and P3-1..P3-10 (P3-6 is informational: documented only); "TEST critic saturday" S1, S3, S4 (S2 is host.py's);
"TEST core" new defects 1-4 (3 = P3-2, 4 = P3-5); "TEST pages" new defect 1 (= P3-1) and the core half of defect 2,
and its two "not page defects" (the door after a restart - its line's half here, the door itself in
test_phase2_core17_host -, and "time is owed" only to whom it is). Each test fails on share.py.bak17 (the copy from
before these fixes); the few marked GUARD pass on both and keep behaviour that must not change.

  D:\\ComfyUI_windows_portable\\python_embeded\\python.exe node\\tests\\test_phase2_core17_share.py [-v]

A FAKE clock and fake effects (test_phase2_core16_share's). No sockets, no processes, nothing outside a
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
from test_phase2_core15_share import CUDA_FAIL  # noqa: E402
from test_phase2_core16_share import B16  # noqa: E402
from test_phase2_share import M, PORT, item  # noqa: E402

TRAP = re.compile(r"busy|try again in a moment|\bthink|\btools?\b", re.I)
GONE = "The RTX 5070 Ti went offline. Turns on it are paused; "
WORKFLOW_ERRORS = (
    "RuntimeError: Expected all tensors to be on the same device, but found at least two devices, cuda:0 and cpu!",
    "RuntimeError: Expected a 'cuda' device type for generator but found 'cpu'",
    "RuntimeError: Input type (torch.cuda.HalfTensor) and weight type (torch.FloatTensor) should be the same")


class B17(B16):
    def submit(self, person, card="gpu0"):
        kind, tid, _r = self.b.submit_begin(person, card)
        self.assertEqual(kind, "allow", (kind, tid, _r))
        self.b.submit_end(card, tid, True)
        return tid

    def closing(self, person):
        return [n["text"] for n in self.b.notices.get(person, []) if n["kind"] == "card_paused" and n.get("closing")]

    def give(self, person):
        s, j = self.b.admin_action({"action": "give_turn", "card": "gpu0", "person": person})
        self.assertEqual(s, 200, j)

    def owner(self, action, **kw):
        s, j = self.b.owner_action(dict({"card": "gpu0", "action": action}, **kw))
        self.assertEqual(s, 200, j)
        return j


# ============================================================================ critic evening P2-1
class BlipOnlyForABrokenEngine(B17):
    def test_p2_1_a_workflows_own_device_mismatch_never_counts_nor_reads_the_cards(self):
        self.a_holds_b_waits()
        for i, text in enumerate(WORKFLOW_ERRORS):
            self.assertFalse(self.b.engine_error(PORT, text, f"w{i}a"), text)
            self.clock.advance(20)
            self.assertFalse(self.b.engine_error(PORT, text, f"w{i}b"), text)
        self.assertEqual(self.eff.released, [], "a workflow bug restarted the guest's ComfyUI")
        self.assertEqual(self.b.device_looks, {}, "a workflow bug read the cards")
        self.assertFalse(self.turn().restarting)

    def test_p2_1_other_device_words_read_the_cards_but_never_count(self):
        self.a_holds_b_waits()
        text = ("RuntimeError: cuDNN error: CUDNN_STATUS_NOT_SUPPORTED. This error may appear if you passed in a "
                "non-contiguous input.")
        self.assertTrue(self.b.engine_error(PORT, text, "x1"), "a device word no longer reads the cards")
        self.clock.advance(20)
        self.b.engine_error(PORT, text, "x2")
        self.clock.advance(share.DEVICE_LOOK_S + 1)
        self.assertTrue(self.b.engine_error(PORT, text, "x3"))
        self.assertEqual(self.eff.released, [], "a picture failing for its workflow restarted ComfyUI")

    def test_p2_1_guard_an_illegal_memory_access_still_gets_a_fresh_comfyui(self):
        """GUARD: an engine that's broken (critic probe B4) still restarts."""
        self.a_holds_b_waits()
        text = "torch.AcceleratorError: CUDA error: an illegal memory access was encountered"
        self.assertTrue(self.b.engine_error(PORT, text, "y1"))
        self.clock.advance(20)
        self.b.engine_error(PORT, text, "y2")
        self.assertEqual(self.eff.released, [PORT])


# ============================================================================ critic evening P3-1 = pages 1; pages 2
class BumpedWords(B17):
    def test_p3_1_give_turn_says_whom_and_next_after_them(self):
        self.a_holds_b_waits()
        self.join("c")
        self.give("c")
        n = self.notes("a", "bumped")[-1]
        self.assertEqual(n["text"], "The owner gave the RTX 5070 Ti to Cat, so your turn is paused. You're next after "
                                    f"them, with {n['saved_minutes']} minutes still yours.")
        self.assertNotRegex(n["text"], TRAP)

    def test_p3_1_names_hidden_say_someone_else(self):
        self.a_holds_b_waits(show_names="positions")
        self.join("c")
        self.give("c")
        self.assertTrue(self.notes("a", "bumped")[-1]["text"].startswith(
            "The owner gave the RTX 5070 Ti to someone else, so your turn is paused. You're next after them, with "))

    def test_pages2_a_hand_back_behind_an_older_one_says_its_place(self):
        self.a_holds_b_waits()
        self.join("c")
        self.give("c")                                            # Ann: a hand-back, 1st
        self.start("c")
        self.owner("gaming")                                      # Cat's given turn: bumped behind Ann
        n = self.notes("c", "bumped")[-1]
        self.assertTrue(n["text"].endswith(f"You're 2nd in line when it's back, with {n['saved_minutes']} minutes "
                                           "still yours."), n["text"])

    def test_pages2_a_given_turn_behind_an_older_hand_back_says_its_place_after_them(self):
        self.a_holds_b_waits()
        self.join("c")
        self.give("c")                                            # Ann: a hand-back, 1st
        self.start("c")
        self.give("b")                                            # Cat: a hand-back behind Ann; Bob next
        n = self.notes("c", "bumped")[-1]
        self.assertIn("The owner gave the RTX 5070 Ti to Bob, so your turn is paused. You're 2nd in line after them,",
                      n["text"])

    def test_pages2_guard_a_lone_bump_is_still_first_when_its_back(self):
        """GUARD"""
        self.a_holds_b_waits()
        self.owner("use_now")
        n = self.notes("a", "bumped")[-1]
        self.assertEqual(n["text"], "The owner needed the RTX 5070 Ti, so your turn is paused. You're first when it's "
                                    f"back, with {n['saved_minutes']} minutes still yours.")


# ============================================================================ critic evening P3-2 = core 3
class ClosingWords(B17):
    def drain_with_a_picture(self, end, **kw):
        self.a_holds_b_waits(finish="let_finish", finish_max_minutes=5, **kw)
        self.show([item("ra", "a")], [])                          # A's picture runs
        end()
        self.assertEqual(self.turn().drain["step"], "running")
        self.assertTrue(self.b.closing_notice())

    def test_p3_2_a_leave_drain_is_promised_nothing(self):
        self.drain_with_a_picture(lambda: self.b.leave("a", card_id="gpu0"))
        self.assertEqual(self.closing("a"), [], "someone who left was told their pictures and place are kept")

    def test_p3_2_end_turn_keeps_the_pictures_but_promises_no_place(self):
        def end():
            s, j = self.b.admin_action({"action": "end_turn", "card": "gpu0"})
            self.assertEqual(s, 200, j)
        self.drain_with_a_picture(end)
        self.assertEqual(self.closing("a"), ["STUDIO-PC stopped sharing for now — your 1 saved picture is kept."])

    def test_p3_2_done_with_cancel_them_keeps_nothing(self):
        self.drain_with_a_picture(lambda: self.b.done("a", "gpu0"), leftovers="cancel")
        self.assertEqual(self.closing("a"), ["STUDIO-PC stopped sharing for now."])

    def test_p3_2_done_with_a_picture_comes_back_at_the_back_and_hears_why(self):
        self.with_home()
        self.drain_with_a_picture(lambda: self.b.done("a", "gpu0"))
        self.assertEqual(self.closing("a"), ["STUDIO-PC stopped sharing for now — your 1 saved picture is kept. If "
                                             "it's back within 5 minutes, open your app again to keep your place."])
        b2 = self.restart()
        tk = b2._ticket_of("a", "gpu0")
        self.assertTrue(tk is not None and tk.bumped_at is None, "A isn't back at the back of the line")
        n = [x for x in b2.notices.get("a", []) if x["kind"] == "turn_ended"]
        self.assertEqual(len(n), 1, "nothing tells A why they're at the back of the line")
        self.assertEqual(n[0]["text"], "You're done on the RTX 5070 Ti. You're back in line for your 1 saved picture "
                                       "— it runs first thing on your next turn.")
        self.assertEqual((n[0]["why"], n[0]["saved"], n[0].get("back")), ("done", 1, True))

    def test_p3_2_guard_a_plain_place_is_still_told_how_to_keep_it(self):
        """GUARD"""
        self.drain_with_a_picture(lambda: self.b.done("a", "gpu0"))
        self.assertEqual(self.closing("b"), ["STUDIO-PC stopped sharing for now. If it's back within 5 minutes, open "
                                             "your app again to keep your place."])


# ============================================================================ critic evening P3-3
class OwnersWindowHoldsTheBrokenComfyUI(B17):
    def test_p3_3_a_lost_engine_he_holds_reads_error_and_nothing_adopts_it(self):
        self.a_holds_b_waits()
        self.drop()
        self.b.ensure_cards(force=True)
        self.assertEqual(self.eff.released, [PORT])
        self.b.engine_kept_by_owner(PORT, "offline")             # (host.py's look before the door closes: his window)
        self.door_goes_down()                                     # (the give-back closed the door, kept for the line)
        self.back()
        s, j = self.b.check_again("b", "gpu0")
        self.assertEqual((s, j["state"]), (200, "error"))
        self.assertIsNone(self.holder(), "a turn was offered on the ComfyUI that lost its card")
        self.assertEqual(self.eff.turn_starts, [], "the line's start would adopt the process his window holds")
        own = self.cardv("host", owner=True)
        self.assertEqual((own["state"], own["problem"]), ("error", True))
        self.assertIn("close your own ComfyUI window on it so a fresh one starts", own["why"])
        g = self.cardv("b")
        self.assertEqual((g["state"], g["why"], g["problem"]), ("error", "Not working right now", True))
        self.assertIsNone(g["line"][0]["eta"])
        # his window lets go and that process goes (host.py's look): the next turn gets a fresh ComfyUI
        self.b.owner_kept_gone(PORT)
        self.assertEqual(self.notes("host", "offline_window"), [], "'close that window' stays after it closed")
        t = self.turn()
        self.assertEqual((t.person, t.kind), ("a", "hand_back"))
        self.assertEqual(self.eff.turn_starts[-1][:2], ("gpu0", "a"))

    def test_p3_3_a_blip_on_his_window_ends_the_turn_owed_and_nothing_restarts_it(self):
        t = self.a_holds_b_waits()
        self.assertTrue(self.b.engine_error(PORT, CUDA_FAIL, "p1"))
        self.clock.advance(20)
        self.b.engine_error(PORT, CUDA_FAIL, "p2")
        self.assertEqual(self.eff.released, [PORT])
        self.b.engine_kept_by_owner(PORT, "blip")                # (host.py's look before the door closes)
        self.assertIsNot(self.turn(), t, "the turn goes on on the broken ComfyUI his window holds")
        self.assertIsNotNone(self.b._ticket_of("a", "gpu0").saved_minutes, "A's time isn't owed")
        self.assertIn("picture engine stopped during your turn", self.notes("a", "bumped")[-1]["text"])
        self.door_goes_down()
        self.assertEqual(self.eff.turn_starts, [], "a restart would adopt the process his window holds")
        self.assertIsNone(self.holder())
        self.assertEqual(self.state(), "error")
        self.assertIn("keeps failing with a card error", self.cardv("host", owner=True)["why"])
        self.assertFalse(self.b.needs_engine(PORT))
        self.b.engine_kept_by_owner(PORT, "blip")                # (the look after the give-back: told once)
        self.assertEqual(len(self.notes("host", "offline_window")), 1)

    def test_p3_3_another_engine_on_the_card_clears_it(self):
        self.a_holds_b_waits()
        self.drop()
        self.b.ensure_cards(force=True)
        self.b.engine_kept_by_owner(PORT, "offline")
        self.door_goes_down()
        self.back()
        self.b.check_again("b", "gpu0")
        self.b.engine_up("gpu0", PORT + 5, PORT + 1005)           # (his own start, after he closed it)
        self.assertNotEqual(self.state(), "error")
        self.assertEqual(self.notes("host", "offline_window"), [])


# ============================================================================ critic evening P3-4
class IdleGraceFromTheJoin(B17):
    def test_p3_4_a_holder_quiet_while_nobody_waited_gets_the_idle_time_from_the_join(self):
        self.set(turn_minutes=60, idle_minutes=3, warn_minutes=0)
        self.join("a")
        self.start("a")
        self.tick(10 * M)                                         # nobody waits: idle doesn't matter
        self.join("b")
        self.tick(1)
        self.assertEqual(self.holder(), "a", "cut as idle the moment Bob joined")
        self.tick(3 * M)
        self.assertEqual(self.holder(), "b")
        self.assertIn("someone was waiting", self.notes("a", "turn_ended")[-1]["text"])


# ============================================================================ critic evening P3-5 = core 4
class GiveSurvivesARestart(B17):
    def test_p3_5_a_restart_during_a_give_turn_drain_keeps_the_give(self):
        self.with_home()
        self.a_holds_b_waits(finish="let_finish", finish_max_minutes=5)
        self.join("c")
        self.show([item("ra", "a")], [])                          # Ann's last picture is let finish ...
        self.give("c")                                            # ... as the owner gives the turn to Cat
        self.assertEqual(self.turn().drain["reason"], "given")
        b2 = self.restart()
        b2.engine_up("gpu0", PORT, PORT + 1000)
        b2.seen("a")                                              # Ann checks in first
        self.assertIsNone(self.holder(), "the restart gave the card back to Ann, undoing the owner's give")
        v = self.cardv("b")
        self.assertEqual((v["state"], v["holder"]["kind"], v["holder"]["name"]), ("ready", "given", "Cat"))
        b2.seen("c")
        t = self.turn()
        self.assertEqual((t.person, t.kind), ("c", "given"))
        tka = b2._ticket_of("a", "gpu0")
        self.assertTrue(tka.bumped_at is not None and tka.saved_minutes, "Ann isn't the hand-back behind Cat")
        self.assertEqual([x.person for x in b2.line_order("gpu0")][:1], ["a"])


# ============================================================================ critic evening P3-7
class ProblemForEveryone(B17):
    def test_p3_7_a_guests_view_says_problem_while_the_card_problem_drain_runs(self):
        self.a_holds_b_waits()
        self.assertIs(self.cardv("a")["problem"], False)
        self.deferred()
        self.drop()
        self.b.ensure_cards(force=True)
        v = self.cardv("a")
        self.assertEqual((v["state"], v["problem"]), ("draining", True))
        self.assertIs(self.cardv("b")["problem"], True)
        self.run_deferred()


# ============================================================================ critic evening P3-8
class RestartWords(B17):
    TEXT = "The RTX 5070 Ti's picture engine is starting fresh; your turn's clock is paused meanwhile."

    def test_p3_8_a_crash_restart_tells_the_holder_and_every_view_says_clock_paused(self):
        self.a_holds_b_waits()
        self.door_goes_down()                                     # a crash mid-turn: started again for it
        self.assertTrue(self.turn().restarting)
        self.assertEqual([n["text"] for n in self.notes("a", "engine_restarting")], [self.TEXT])
        self.assertNotRegex(self.TEXT, TRAP)
        self.assertIs(self.cardv("b")["holder"]["clock_paused"], True)
        self.assertIs(self.cardv("a")["holder"]["clock_paused"], True)
        self.b.engine_up("gpu0", PORT, PORT + 1000)
        self.assertEqual(self.notes("a", "engine_restarting"), [], "'starting fresh' stays once it's back")
        self.assertIs(self.cardv("b")["holder"]["clock_paused"], False)


# ============================================================================ critic evening P3-9
class HeldPlaceIsntInTheLine(B17):
    def test_p3_9_whoever_is_behind_the_held_place_reads_1st(self):
        self.with_home()
        self.a_holds_b_waits()
        b2 = self.restart()
        b2.engine_up("gpu0", PORT, PORT + 1000)
        b2.seen("b")                                              # Bob checks in; Ann hasn't yet
        v = self.cardv("b")
        self.assertEqual((v["state"], v["holder"]["restored"], v["holder"]["name"]), ("ready", True, "Ann"))
        self.assertEqual([(e["name"], e["position"]) for e in v["line"]], [("Bob", 1)])
        self.assertEqual(b2._position(b2._ticket_of("b", "gpu0"), self.clock()), 1)
        s, j = b2.join("b", "gpu0")
        self.assertEqual((s, j["position"]), (200, 1))
        b2.seen("a")                                              # Ann is back: her turn
        self.assertEqual(self.holder(), "a")
        self.assertEqual([(e["name"], e["position"]) for e in self.cardv("b")["line"]], [("Bob", 1)])


# ============================================================================ critic evening P3-10
class NoEstimateWhy(B17):
    def test_p3_10_each_place_without_an_estimate_says_why(self):
        self.set(turn_minutes=15, idle_minutes=0)
        self.join("a")
        self.start("a")
        self.join("b")
        self.join("c", present=False)
        self.join("d")
        s, j = self.b.put_person("b", {"blocked_until": "manual"})
        self.assertEqual(s, 200, j)
        self.tick(share.AWAY_S + 1)                               # Cat goes away
        why = {e["id"]: (e["eta"] is None, e["no_eta"]) for e in self.cardv("host", owner=True)["line"]}
        self.assertEqual(why, {"b": (True, "blocked"), "c": (True, "away"), "d": (False, None)})
        self.owner("gaming")
        why = {e["id"]: e["no_eta"] for e in self.cardv("host", owner=True)["line"]}
        self.assertEqual(set(why.values()), {"gaming"})


# ============================================================================ critic saturday S1
class QuietLineSurvivesACrash(B17):
    def test_s1_a_crash_after_a_quiet_stretch_keeps_the_line(self):
        self.with_home()
        self.a_holds_b_waits()
        self.owner("gaming")                                      # Ann bumped (minutes owed); Bob waits
        self.door_goes_down()
        owed = self.b._ticket_of("a", "gpu0").saved_minutes
        self.assertIsNotNone(owed)
        for _ in range(11):
            self.tick(M)                                          # 11 quiet minutes
        self.clock.advance(60)                                    # a crash: no closing, no shutdown
        b2 = self.other_board()
        tka, tkb = b2._ticket_of("a", "gpu0"), b2._ticket_of("b", "gpu0")
        self.assertTrue(tka is not None and tkb is not None, "the line was lost in the crash")
        self.assertEqual(tka.saved_minutes, owed)

    def test_s1_guard_nothing_is_written_while_nobody_is_in_a_line(self):
        """GUARD: no periodic write with an empty line."""
        self.with_home()
        self.tick(share.PERSIST_DEBOUNCE_S + 1)                   # (the engine coming up is written down once)
        path = os.path.join(self.home, share.LINE_FILE)
        before = os.path.getmtime(path) if os.path.exists(path) else None
        self.assertIsNone(self.b.next_due())
        self.tick(30 * M)
        self.assertEqual(os.path.getmtime(path) if os.path.exists(path) else None, before)


# ============================================================================ critic saturday S3
class GiveToSomeoneOwed(B17):
    def test_s3_give_turn_to_someone_owed_more_than_a_turn_keeps_their_minutes(self):
        self.a_holds_b_waits(turn_minutes=20)
        s, j = self.b.admin_action({"action": "add_time", "card": "gpu0", "minutes": 10})
        self.assertEqual(s, 200, j)
        self.tick(2 * M)
        self.owner("use_now", how="now")
        tk = self.b._ticket_of("a", "gpu0")
        self.assertEqual(tk.saved_minutes, 28)
        self.give("a")
        self.owner("give_back")
        t = self.turn()
        self.assertEqual((t.person, t.kind), ("a", "given"))
        self.assertEqual(t.length, 28 * M, "the owner's Give turn took minutes Ann was owed")


# ============================================================================ critic saturday S4
class RemoveDuringABump(B17):
    def test_s4_remove_during_a_use_it_now_drain_ends_it_as_the_owners(self):
        self.a_holds_b_waits(finish="let_finish", finish_max_minutes=5)
        self.show([item("ra", "a")], [])
        self.owner("use_now")
        self.assertEqual(self.cardv("a")["holder"]["bumping"], "bumped")
        s, j = self.b.admin_action({"action": "remove", "ticket": self.b._ticket_of("a", "gpu0").id})
        self.assertEqual(s, 200, j)
        self.assertIs(self.cardv("a")["holder"]["bumping"], False, "'first when it's back' after being taken out")
        self.show([], [])                                         # the picture ends: the drain does too
        self.assertIsNone(self.turn())
        n = self.notes("a", "turn_ended")[-1]
        self.assertEqual(n["why"], "owner")
        self.assertTrue(n["text"].startswith("The owner ended your turn on the RTX 5070 Ti."), n["text"])
        self.assertEqual(self.notes("a", "bumped"), [])


# ============================================================================ TEST core 1 / 2
class BlipKeepsTheRunningPicture(B17):
    def test_core1_the_running_picture_is_saved_and_stopped_too(self):
        self.a_holds_b_waits()
        self.eff.running, self.eff.pending = [item("r1", "a")], [item("p2", "a")]
        self.assertTrue(self.b.engine_error(PORT, CUDA_FAIL, "f1"))
        self.clock.advance(20)
        self.b.engine_error(PORT, CUDA_FAIL, "f2")
        self.assertEqual(self.eff.released, [PORT])
        self.assertEqual(self.eff.interrupted, ["r1"], "the running picture died with the engine")
        ids = [s["prompt_id"] for s in self.b.saved[("a", "gpu0")]]
        self.assertEqual(len(ids), 2, "the running picture wasn't saved for the fresh ComfyUI")
        self.assertEqual(ids[1], "p2")                            # (the running one first, as a fresh picture)


class NoWatcherIdle(B17):
    def test_core2_no_watcher_a_batch_ending_just_before_a_look_isnt_idle(self):
        self.set(turn_minutes=30, idle_minutes=3, warn_minutes=0)
        self.join("a")
        self.start("a")
        self.join("b")
        self.submit("a")
        self.eff.running = [item("p0", "a")]
        self.eff.pending = [item(f"p{i}", "a") for i in range(1, 4)]
        t = self.turn()
        self.tick(t.idle_next - self.clock())                     # look 1: busy
        self.assertEqual(self.holder(), "a")
        self.tick(t.idle_next - self.clock() - 5)                 # the batch ends 5 s before look 2
        self.eff.running, self.eff.pending = [], []
        self.tick(5)
        self.assertEqual(self.holder(), "a", "cut as idle 5 s after the batch ended (no watcher): "
                         + str([n["text"] for n in self.notes("a", "turn_ended")]))
        self.tick(3 * M)                                          # 3 minutes from that look with nothing run
        self.assertEqual(self.holder(), "b")


# ============================================================================ found by the critic's Saturday walk
class WalkFindings(B17):
    def test_walk_the_owners_move_on_a_card_waiting_for_a_restored_place_offers_it_now(self):
        # (round 18 - TEST core D2 / critic evening P3-1: Move's "to" counts the line as shown, without the held place,
        # and the card still waits for that place; Give turn now is the way past it. Was: Move put Bob first and he
        # got the card at once.)
        self.with_home()
        self.a_holds_b_waits()
        b2 = self.restart()
        b2.engine_up("gpu0", PORT, PORT + 1000)
        b2.seen("b")                                              # Bob checks in; the card waits for Ann
        self.assertIsNone(self.holder())
        s, j = b2.admin_action({"action": "move", "ticket": b2._ticket_of("b", "gpu0").id, "to": 1})
        self.assertEqual(s, 200, j)
        self.assertIsNone(self.holder(), "Bob is 1st as shown, but the card waits for Ann's check-in")
        s, j = b2.admin_action({"action": "give_turn", "card": "gpu0", "person": "b"})
        self.assertEqual(s, 200, j)
        self.assertEqual(self.holder(), "b", "the owner's Give turn now goes past the held place")

    def test_walk_leaving_an_offered_turn_takes_its_start_within_notice_back(self):
        self.set(turn_minutes=15, idle_minutes=0)
        self.join("a")                                            # offered: "It's your turn ... Start within"
        self.assertEqual(len(self.notes("a", "your_turn")), 1)
        self.b.leave("a", card_id="gpu0")
        self.assertEqual(self.notes("a", "your_turn"), [])

    def test_walk_done_on_an_offered_turn_takes_its_start_within_notice_back(self):
        self.set(turn_minutes=15, idle_minutes=0)
        self.join("a")
        self.b.done("a", "gpu0")
        self.assertEqual(self.notes("a", "your_turn"), [])
        self.assertEqual(len(self.notes("a", "turn_ended")), 1)


# ============================================================================ TEST pages: not page defects
class TimeOwedWords(B17):
    def test_pages_time_is_owed_only_to_whom_it_is(self):
        self.a_holds_b_waits()
        self.drop()
        self.b.ensure_cards(force=True)
        self.assertEqual([n["text"] for n in self.notes("a", "card_problem")], [GONE + "time is owed."])
        self.assertEqual([n["text"] for n in self.notes("b", "card_problem")], [GONE + "your place in line is kept."])
        self.assertEqual([n["text"] for n in self.notes("host", "card_problem")], [GONE + "time is owed."])


class RestoredDoors(B17):
    def test_pages_the_door_of_a_restored_line_is_listed_to_open_at_once(self):
        self.with_home()
        self.a_holds_b_waits()
        b2 = self.restart()                                       # (no engine here yet)
        self.assertEqual(b2.restored_doors(), [("gpu0", PORT, PORT + 1000)])
        self.assertTrue(b2.keep_door("gpu0"))
        self.assertEqual(b2.restored_doors(), [("gpu0", PORT, PORT + 1000)])
        b2.engine_up("gpu0", PORT, PORT + 1000)
        self.assertEqual(b2.restored_doors(), [], "a card whose engine is up has its door")

    def test_pages_no_line_no_door(self):
        self.with_home()
        self.join("a")
        self.start("a")
        self.b.done("a", "gpu0")
        self.assertEqual(self.restart().restored_doors(), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
