"""Phase-2 core fixes, round 15 (share.py): one test per item fixed from the round-6 reports - "TEST critic" P2-1,
P2-2 and P3 1, 2, 3, 4, 6, 7 (the line's half), "TEST core" N1 (the line's half), N2-N7, "TEST pages" 1 and 6
(the line's half). The host.py halves (N1's look at the agent's port map, P3 7's door, the client's D2 - Give it
back looking at the engines first - and P2-1 end to end) are in test_phase2_core15_host. Each test fails on
share.py.bak15 (the copy from before these fixes); the few marked GUARD pass on both and keep behaviour that
must not change.

  D:\\ComfyUI_windows_portable\\python_embeded\\python.exe node\\tests\\test_phase2_core15_share.py [-v]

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
from test_phase2_core14_share import B14, VIP_TEXT  # noqa: E402
from test_phase2_share import M, PORT, item  # noqa: E402

TRAP = re.compile(r"busy|try again in a moment|\bthink|\btools?\b", re.I)
VIP_WHY = "Right now STUDIO-PC shares its cards only with its VIPs"
NOBODY_WHY = "STUDIO-PC isn't sharing its cards right now"
CARDS_OK = [{"id": "gpu0", "name": "RTX 5070 Ti", "services": ["image"]},
            {"id": "gpu1", "name": "RTX 4050", "services": ["image", "chat"]}]
CARDS_GPU0_GONE = [{"id": "gpu0", "name": "RTX 5070 Ti", "services": ["image"], "state": "missing"},
                   {"id": "gpu1", "name": "RTX 4050", "services": ["image", "chat"]}]
CUDA_FAIL = "RuntimeError: CUDA error: unspecified launch failure"


class B15(B14):
    def deferred(self):
        """From here on, the board's posted work waits in a list until run_deferred (a drain step that
        hasn't run yet, as on the real host's short-lived threads)."""
        self.later = []
        self.b.spawn = self.later.append

    def run_deferred(self):
        self.b.spawn = lambda fn: fn()
        while self.later:
            fn = self.later.pop(0)
            fn()


# ============================================================================ critic P2-1 (eGPU drop)
class DroppedCardsEngine(B15):
    def test_p2_1_after_the_drop_the_engine_goes_back_and_check_again_starts_a_fresh_one(self):
        self.a_holds_b_waits()
        self.eff.pending = [item("p1", "a"), item("p2", "a")]    # A's pictures waiting in that ComfyUI
        self.eff.cards_ = CARDS_GPU0_GONE
        self.assertTrue(self.b.engine_error(PORT, CUDA_FAIL))   # (the history look found a CUDA error)
        self.assertEqual(self.state(), "error")
        self.assertEqual(len(self.b.saved.get(("a", "gpu0"), [])), 2, "A's pictures weren't saved first")
        self.assertEqual(self.eff.released, [PORT], "the process that lost its card is kept for the next turn")
        self.assertFalse(self.b.needs_engine(PORT), "its saved pictures keep the dead process up")
        self.door_goes_down()                                    # (the release closed its door - kept for the line)
        self.eff.cards_ = CARDS_OK                               # the eGPU is back
        s, j = self.b.check_again("a", "gpu0")
        self.assertEqual(s, 200, j)
        self.assertEqual(self.holder(), "a")
        self.assertEqual(self.b.cards["gpu0"].turn.kind, "hand_back")
        self.assertEqual(self.eff.turn_starts[-1][:2], ("gpu0", "a"), "no fresh ComfyUI for A's turn")

    def test_p2_1_a_drop_with_no_turn_gives_the_engine_back_at_once_once(self):
        self.set(showup_minutes=2, idle_minutes=0)
        self.join("a")                                           # A's turn offered, not started
        self.assertEqual(self.b.cards["gpu0"].turn.started, None)
        self.eff.cards_ = CARDS_GPU0_GONE
        self.b.ensure_cards(force=True)
        self.assertEqual(self.state(), "error")
        self.assertIsNone(self.b.cards["gpu0"].turn)
        self.assertEqual(self.eff.released, [PORT], "given back never - or twice")

    def test_p2_1_guard_the_drain_still_has_the_engine(self):
        """GUARD: while the ended turn still drains (its pictures being saved), the engine is still needed."""
        self.a_holds_b_waits()
        self.deferred()
        self.eff.cards_ = CARDS_GPU0_GONE
        self.b.ensure_cards(force=True)
        self.assertTrue(self.b.cards["gpu0"].turn.drain)
        self.assertTrue(self.b.needs_engine(PORT))
        self.assertEqual(self.eff.released, [])
        self.run_deferred()

    def test_p2_1_guard_an_engine_that_couldnt_start_isnt_an_offline_card(self):
        """GUARD: a card in "error" because its engine couldn't start keeps the old rule (no give-back)."""
        self.a_holds_b_waits()
        with self.b.lock:
            self.b._card_problem(self.b.cards["gpu0"], "x", "engine", "The RTX 5070 Ti's picture engine couldn't "
                                                                      "start.", self.clock())
        self.b._flush()
        self.assertEqual(self.eff.released, [])


# ============================================================================ critic P2-2 (a restart)
class RestoredHolderKeepsTheCard(B15):
    def restarted(self):
        self.with_home()
        self.a_holds_b_waits()
        self.b.persist()
        self.clock.advance(5)
        b2 = self.other_board()                                  # (the Suite restarted: no engine yet)
        self.b = b2
        return b2

    def test_p2_2_someone_behind_checking_in_first_doesnt_take_the_holders_card(self):
        b2 = self.restarted()
        self.assertIsNotNone(b2._ticket_of("a", "gpu0").bumped_at)     # (the marker _pick waits on)
        s, j = b2.join("b", "gpu0")                              # Nate's page checks in first
        self.assertEqual(s, 200, j)
        b2.conn("b", "gpu0", +1)
        self.assertIsNone(b2.cards["gpu0"].turn, "B got a full turn while A's restored turn waited for A")
        code, _ans = b2.engine_start_check("b", "gpu0")
        self.assertEqual(code, 409)
        self.assertIsNone(b2.cards["gpu0"].turn)
        self.clock.advance(M)
        self.assertEqual(b2.engine_start_check("a", "gpu0"), (None, "gpu0"))    # A's VB, a minute later
        t = b2.cards["gpu0"].turn
        self.assertEqual((t.person, t.kind), ("a", "hand_back"))

    def test_p2_2_if_the_holder_never_comes_back_the_next_person_gets_it_at_the_check_in_time(self):
        b2 = self.restarted()
        b2.join("b", "gpu0")
        b2.conn("b", "gpu0", +1)
        self.assertIsNone(b2.cards["gpu0"].turn)
        self.clock.advance(share.RESTORE_CHECKIN_S - 10)
        b2.tick()
        self.assertIsNone(b2.cards["gpu0"].turn)
        self.clock.advance(11)
        b2.tick()
        self.assertEqual(self.holder(), "b")
        self.assertIsNone(b2._ticket_of("a", "gpu0"))

    def checked_in_by_a_look(self, how):
        """A's hub (a long-poll, or a plain look) is A's check-in: the card that waited for A is offered to A then,
        not at someone's next request - with only hubs open, nothing else would ever pick."""
        b2 = self.restarted()
        b2.join("b", "gpu0")
        b2.conn("b", "gpu0", +1)
        self.assertIsNone(b2.cards["gpu0"].turn)
        v = b2.state("a") if how == "look" else b2.state("a", since=b2.rev - 1, wait=5)
        t = b2.cards["gpu0"].turn
        self.assertEqual((t.person, t.kind) if t else None, ("a", "hand_back"), how)
        c = next(x for x in v["cards"] if x["id"] == "gpu0")
        self.assertTrue((c["holder"] or {}).get("you"), (how, "A's own look doesn't show A's turn"))

    def test_p2_2_the_holders_look_alone_offers_the_card_at_once(self):
        self.checked_in_by_a_look("look")

    def test_p2_2_the_holders_long_poll_alone_offers_the_card_at_once(self):
        self.checked_in_by_a_look("long-poll")

    def test_p2_2_guard_the_holders_leave_gives_the_card_to_the_next(self):
        """GUARD: A's check-in is a Leave - A isn't offered the turn on the way out; B gets the card."""
        b2 = self.restarted()
        b2.join("b", "gpu0")
        b2.conn("b", "gpu0", +1)
        s, j = b2.leave("a", card_id="gpu0")
        self.assertEqual(s, 200, j)
        self.assertEqual(self.holder(), "b")
        self.assertEqual(self.notes("a", "your_turn"), [])

    def test_p2_2_guard_a_plain_waiting_place_restored_doesnt_hold_the_card(self):
        """GUARD: only a restored turn / hand-back makes the card wait - B and C restored as plain places (the
        owner held the card: no turn), C checking in first gets it."""
        self.with_home()
        self.set(turn_minutes=15, idle_minutes=0)
        self.b.owner_action({"card": "gpu0", "action": "use_now", "how": "now"})
        self.join("b")
        self.join("c")
        self.b.persist()
        self.clock.advance(5)
        self.b = self.other_board()
        self.b.owner_action({"card": "gpu0", "action": "give_back"})
        self.assertIsNone(self.holder())
        self.b.join("c", "gpu0")
        self.assertEqual(self.holder(), "c")


# ============================================================================ critic P3 1 (= client D1)
class KeptWhyWhileATurnRuns(B15):
    def test_p3_1_only_my_vips_why_while_someone_elses_turn_runs(self):
        self.vip("a")
        self.a_holds_b_waits()                                   # A (a VIP) holds, B (not one) waits
        self.set(access="vip_only")
        v = self.cardv("b")
        self.assertEqual((v["state"], v["why"], v["paused"]), ("in_use", VIP_WHY, True))
        self.assertIsNone(self.cardv("a")["why"], "the VIP's own turn reads the access words")

    def test_p3_1_nobody_why_while_a_turn_runs_and_while_one_is_offered(self):
        self.a_holds_b_waits()
        self.set(access="nobody")
        v = self.cardv("b")
        self.assertEqual((v["state"], v["why"]), ("in_use", NOBODY_WHY))
        self.assertIsNone(self.cardv("a")["why"], "a turn that runs finishes normally: no access words for it")
        self.set(access="vip_only")
        self.vip("c")
        self.join("c")
        self.b.done("a", "gpu0")
        self.assertEqual(self.holder(), "c")                     # C's turn offered (ready)
        v = self.cardv("b")
        self.assertEqual((v["state"], v["why"]), ("ready", VIP_WHY))

    def test_p3_1_guard_gaming_still_says_gaming(self):
        """GUARD: the owner gaming says so to everyone."""
        self.a_holds_b_waits()
        self.set(access="vip_only", tell_gaming=True)
        self.b.owner_action({"card": "gpu0", "action": "gaming"})
        self.assertEqual(self.cardv("b")["why"], "The owner is gaming")


# ============================================================================ critic P3 2
class OfferedTurnTakenBack(B15):
    def test_p3_2_only_my_vips_takes_a_non_vips_offered_turn_back(self):
        self.set(showup_minutes=2, idle_minutes=0)
        self.vip("c")
        self.join("a")                                           # A (not a VIP): turn offered, not started
        self.join("c")
        self.assertEqual(self.holder(), "a")
        order_a = self.b._ticket_of("a", "gpu0").order
        self.set(access="vip_only")
        self.assertEqual(self.holder(), "c", "a non-VIP still got a full turn under Only my VIPs")
        tk = self.b._ticket_of("a", "gpu0")
        self.assertEqual((tk.state, tk.order), ("waiting", order_a), "A's place wasn't kept as it was")
        self.assertEqual([n["text"] for n in self.notes("a", "card_paused")], [VIP_TEXT])
        self.assertEqual(self.notes("a", "your_turn"), [], "'Start within 2:00' stays on a turn that isn't theirs")
        self.assertIn("a", self.eff.cut_, "A's open tab keeps the engine up")
        d = self.b.admit("a", "gpu0", "html")
        self.assertEqual((d.kind, d.text), ("wait", VIP_TEXT))

    def test_p3_2_a_vip_mark_taken_away_takes_the_offered_turn_back_minutes_kept(self):
        self.set(showup_minutes=2, idle_minutes=0, turn_minutes=15)
        self.vip("a", "c")
        self.set(access="vip_only")
        self.join("a")
        self.start("a")
        self.join("c")
        self.b.owner_action({"card": "gpu0", "action": "use_now", "how": "now"})     # A bumped: 15 min owed
        self.b.owner_action({"card": "gpu0", "action": "give_back"})
        self.assertEqual((self.holder(), self.b.cards["gpu0"].turn.kind), ("a", "hand_back"))
        owed = self.b._ticket_of("a", "gpu0").saved_minutes
        self.assertTrue(owed)
        s, j = self.b.put_person("a", {"vip": False})
        self.assertEqual(s, 200, j)
        self.assertEqual(self.holder(), "c")
        self.assertEqual(self.b._ticket_of("a", "gpu0").saved_minutes, owed, "A's minutes owed were lost")
        s, j = self.b.put_person("a", {"vip": True})            # a VIP again: first when the card's free
        self.assertEqual(s, 200, j)
        self.b.start("c", card_id="gpu0")
        self.b.done("c", "gpu0")
        self.assertEqual((self.holder(), self.b.cards["gpu0"].turn.kind), ("a", "hand_back"))

    def test_p3_2_guard_a_started_turn_finishes_normally(self):
        """GUARD: a non-VIP whose turn has started keeps it."""
        self.a_holds_b_waits()
        self.set(access="vip_only")
        self.assertEqual(self.holder(), "a")
        self.assertEqual(self.b.admit("a", "gpu0", "html").kind, "allow")


# ============================================================================ critic P3 3
class UseNowUntilGivenBack(B15):
    HOME = True

    def test_p3_3_a_use_now_until_i_give_it_back_survives_a_restart_however_old(self):
        s, j = self.b.owner_action({"card": "gpu0", "action": "use_now", "how": "now"})
        self.assertEqual(s, 200, j)
        self.clock.advance(share.USE_NOW_RESTORE_MAX_S + 3600)
        b2 = self.other_board()
        self.assertEqual((b2.cards["gpu0"].hold or {}).get("kind"), "use_now",
                         "the owner's own Use it now (until I give it back) was dropped the next day")

    def test_p3_3_guard_his_stops_hold_still_goes_the_next_day(self):
        """GUARD: the hold his own Stop took ("stopped") still isn't brought back after 6 h."""
        self.a_holds_b_waits()
        self.b.owner_stopped(port=PORT)
        self.door_goes_down()
        self.clock.advance(share.USE_NOW_RESTORE_MAX_S + 60)
        b2 = self.other_board()
        self.assertIsNone(b2.cards["gpu0"].hold)


# ============================================================================ critic P3 4
class OwnerToldOfHisStopHold(B15):
    TEXT = ("Stopping the RTX 5070 Ti's picture engine ended Ann's turn, so the card is yours until you press "
            "Give it back.")

    def test_p3_4_his_stop_of_a_running_turns_engine(self):
        self.a_holds_b_waits()
        self.b.owner_stopped(port=PORT)
        self.door_goes_down()
        ns = self.notes("host", "stop_hold")
        self.assertEqual([n["text"] for n in ns], [self.TEXT])
        self.assertEqual((ns[0]["card"], ns[0]["who"]), ("gpu0", "a"))
        self.assertNotRegex(self.TEXT, TRAP)

    def test_p3_4_his_stop_during_a_drain_and_once_only(self):
        self.a_holds_b_waits(finish="let_finish", finish_max_minutes=5)
        self.eff.running = [item("ra", "a")]
        self.b.done("a", "gpu0")
        self.b.owner_stopped(port=PORT)
        self.door_goes_down()
        self.assertEqual(len(self.notes("host", "stop_hold")), 1)
        self.b.poke({"port": PORT, "device": "gpu0", "change": "stopped"})       # (the Suite's own poke too)
        self.assertEqual(len(self.notes("host", "stop_hold")), 1, "told twice")

    def test_p3_4_guard_a_stop_with_no_turn_tells_nothing(self):
        """GUARD: no turn ended: nothing to tell (and no hold)."""
        self.b.owner_stopped(port=PORT)
        self.b.engine_down(PORT)
        self.assertEqual(self.notes("host", "stop_hold"), [])
        self.assertIsNone(self.hold())


# ============================================================================ critic P3 6, TEST core N7
class ErrorWords(B15):
    def test_p3_6_out_of_memory_is_never_a_card_read(self):
        self.a_holds_b_waits()
        reads = []
        self.eff.cards = lambda: reads.append(1) or self.eff.cards_
        for text in ("torch.OutOfMemoryError: CUDA out of memory. Tried to allocate 2.00 GiB",
                     "torch.OutOfMemoryError: Allocation on device",
                     "RuntimeError: CUDA error: out of memory"):
            self.assertFalse(self.b.engine_error(PORT, text), text)
        self.assertEqual(reads, [])

    def test_n7_an_nvml_assert_reads_the_cards(self):
        self.a_holds_b_waits()
        self.assertTrue(self.b.engine_error(PORT, "RuntimeError: NVML_SUCCESS == r INTERNAL ASSERT FAILED"))

    def test_p3_6_guard_a_cuda_failure_still_reads_them(self):
        """GUARD"""
        self.a_holds_b_waits()
        self.assertTrue(self.b.engine_error(PORT, CUDA_FAIL))


# ============================================================================ critic P3 7 (the line's half)
class KeptRequests(B15):
    def test_p3_7_every_request_of_someone_kept_out_is_marked_kept(self):
        self.vip("a")
        self.a_holds_b_waits()
        self.set(access="vip_only")
        for cls in ("read", "mutate", "ws", "html", "submit", "userdata"):
            d = self.b.admit("b", "gpu0", cls)
            self.assertEqual((d.kind, getattr(d, "kept", None)), ("wait", True), cls)
        self.assertTrue(self.b.admit("a", "gpu0", "read").kind == "allow")
        self.assertFalse(getattr(self.b.admit("a", "gpu0", "read"), "kept", False))

    def test_p3_7_switching_access_cuts_their_engine_connections(self):
        self.a_holds_b_waits()
        self.join("c")
        self.vip("c")
        self.set(access="vip_only")
        self.assertEqual(self.eff.cut_, ["b"], "B's open tab keeps the engine up under Only my VIPs")
        self.set(access="nobody")
        self.assertEqual(sorted(set(self.eff.cut_)), ["b", "c"])
        self.assertNotIn("a", self.eff.cut_, "the holder's running turn was cut")

    def test_p3_7_guard_a_waiting_persons_look_isnt_kept(self):
        """GUARD: with nothing keeping them out, a waiting person's look is "view" (get ready), not kept."""
        self.a_holds_b_waits()
        d = self.b.admit("b", "gpu0", "read")
        self.assertEqual((d.kind, getattr(d, "kept", False)), ("view", False))


# ============================================================================ TEST core N1 (the line's half)
class StopByMappedPort(B15):
    def test_n1_a_mapped_port_stops_a_card_whose_first_engine_is_starting(self):
        """GUARD (the fix is host.py's look at the agent's port map - test_phase2_core15_host
        StopTheSessionsFirstEngine): with the card named, the session's first engine starting is held."""
        self.set(showup_minutes=2, idle_minutes=0)
        self.b.engine_down(PORT)
        self.b.cards["gpu0"].last_port = None                    # (the session's first engine on gpu0)
        self.join("a")
        self.assertEqual(self.b.engine_start_check("a", "gpu0"), (None, "gpu0"))
        self.b.owner_stopped(port=PORT + 5, card_id="gpu0")      # (host: the agent's port map named gpu0)
        self.assertEqual(self.hold(), "use_now")
        self.assertIsNone(self.b.cards["gpu0"].turn)

    def test_n1_a_mapped_port_never_stops_another_engine_that_runs(self):
        """The card runs its engine on PORT; a stop of another port that the agent's map gave gpu0 (an older
        record) isn't the running engine's: no_restart stays off."""
        self.a_holds_b_waits()
        self.b.owner_stopped(port=PORT + 50, card_id="gpu0")
        self.assertFalse(self.b.cards["gpu0"].no_restart, "the running engine's crash restart was turned off")
        self.assertIsNone(self.hold())


# ============================================================================ TEST core N2
class StopPokeAfterTheFailure(B15):
    def started_then_failed(self):
        self.set(showup_minutes=2, idle_minutes=0, turn_minutes=15)
        self.b.engine_down(PORT)
        self.b.cards["gpu0"].last_port = None                    # (the session's first engine on gpu0)
        self.join("a")
        self.assertEqual(self.b.engine_start_check("a", "gpu0"), (None, "gpu0"))    # A's cold start ...
        self.clock.advance(20)
        self.b.engine_failed("a", "gpu0", "ComfyUI stopped while it was starting.")  # ... answers a failure first

    def test_n2_the_suites_poke_just_after_the_starts_failure_answer_is_his_stop(self):
        self.started_then_failed()
        self.assertEqual(self.holder(), "a")                     # (retried once: waiting on)
        self.clock.advance(2)
        self.b.poke({"port": PORT + 3, "device": "gpu0", "change": "stopped"})
        self.assertEqual(self.hold(), "use_now", "the owner's Stop lost the race with the start's own answer")
        self.assertIsNone(self.b.cards["gpu0"].turn)
        self.assertEqual(self.b._ticket_of("a", "gpu0").saved_minutes, 15)

    def test_n2_guard_a_poke_long_after_isnt_that_start(self):
        """GUARD: a poke well after the failure isn't taken for that start."""
        self.started_then_failed()
        self.clock.advance(share.STOP_POKE_LATE_S + 5 if hasattr(share, "STOP_POKE_LATE_S") else 15)
        self.b.poke({"port": PORT + 3, "device": "gpu0", "change": "stopped"})
        self.assertIsNone(self.hold())
        self.assertEqual(self.holder(), "a")


# ============================================================================ TEST core N3
class OwnersEngineKept(B15):
    def test_n3a_a_guests_start_answering_after_his_adoption_doesnt_take_his_engine(self):
        self.b.engine_down(PORT)
        s, j = self.b.owner_action({"card": "gpu0", "action": "gaming"})
        self.assertEqual(s, 200, j)
        self.b.engine_up("gpu0", PORT + 2, PORT + 1002, by=share.OWNER_ID)       # his key adopts the engine ...
        self.b.engine_up("gpu0", PORT + 2, PORT + 1002, by="b")                  # ... a guest's start answers
        self.assertEqual(self.eff.released, [], "the owner's own ComfyUI was given back under him")
        self.b.engine_down(PORT + 2)                              # GUARD: once his is gone, a guest's goes back
        self.b.engine_up("gpu0", PORT + 3, PORT + 1003, by="b")
        self.assertEqual(self.eff.released, [PORT + 3])

    def test_n3b_his_engine_during_a_let_finish_gaming_drain_stays_at_its_end(self):
        self.a_holds_b_waits(game_action="let_finish", finish_max_minutes=5)
        self.eff.running = [item("ra", "a")]
        s, j = self.b.owner_action({"card": "gpu0", "action": "gaming"})
        self.assertEqual(s, 200, j)
        self.assertTrue(self.b.cards["gpu0"].turn.drain)
        self.b.engine_up("gpu0", PORT, PORT + 1000, by=share.OWNER_ID)           # he opens his ComfyUI on it
        self.eff.running = []                                     # A's picture ends
        self.b.queue_seen(PORT, [], [])
        self.assertIsNone(self.b.cards["gpu0"].turn)
        self.assertEqual(self.eff.released, [], "the owner's ComfyUI was given back as A's picture ended")

    def test_n3_guard_a_drain_without_him_still_gives_it_back(self):
        """GUARD"""
        self.a_holds_b_waits(game_action="let_finish", finish_max_minutes=5)
        self.eff.running = [item("ra", "a")]
        self.b.owner_action({"card": "gpu0", "action": "gaming"})
        self.eff.running = []
        self.b.queue_seen(PORT, [], [])
        self.assertEqual(self.eff.released, [PORT])

    def test_n3_guard_his_adoption_before_he_took_the_card_isnt_kept_through_gaming(self):
        """GUARD (passes on .bak15 too): his key adopted the engine earlier in the evening, before Gaming - the
        Gaming drain's end still gives it back, so the card's memory is free for the game (as Gaming with no
        turn on the card does at once)."""
        self.a_holds_b_waits(game_action="let_finish", finish_max_minutes=5)
        self.b.engine_up("gpu0", PORT, PORT + 1000, by=share.OWNER_ID)           # (no hold: the line's card)
        self.eff.running = [item("ra", "a")]
        s, j = self.b.owner_action({"card": "gpu0", "action": "gaming"})
        self.assertEqual(s, 200, j)
        self.eff.running = []                                     # A's picture ends
        self.b.queue_seen(PORT, [], [])
        self.assertIsNone(self.b.cards["gpu0"].turn)
        self.assertEqual(self.eff.released, [PORT], "Gaming kept an engine up on the card the owner games on")

    def test_n3_guard_done_gaming_ends_his_mark(self):
        """GUARD (passes on .bak15 too): his engine adopted during one Gaming is the line's again after Done
        gaming - the next Gaming's drain gives it back at its end."""
        self.set(turn_minutes=15, idle_minutes=0, game_action="let_finish", finish_max_minutes=5)
        self.b.owner_action({"card": "gpu0", "action": "gaming"})
        self.b.engine_up("gpu0", PORT, PORT + 1000, by=share.OWNER_ID)           # his, during Gaming
        self.assertEqual(self.eff.released, [PORT])               # (Gaming with no turn: given back at its press)
        self.b.owner_action({"card": "gpu0", "action": "give_back"})              # Done gaming
        self.join("a")
        self.start("a")
        self.eff.running = [item("ra", "a")]
        self.b.owner_action({"card": "gpu0", "action": "gaming"})                 # Gaming again, A's picture runs
        self.eff.running = []
        self.b.queue_seen(PORT, [], [])
        self.assertIsNone(self.b.cards["gpu0"].turn)
        self.assertEqual(self.eff.released, [PORT, PORT], "the earlier Gaming's mark kept the engine this time")


# ============================================================================ TEST core N4
class LatePokeDuringADrain(B15):
    def test_n4_a_late_stop_poke_after_the_drains_door_closed_holds_the_card(self):
        self.a_holds_b_waits(finish="let_finish", finish_max_minutes=5)
        self.eff.running = [item("ra", "a")]
        self.b.done("a", "gpu0")                                  # A's last picture is let finish ...
        self.deferred()
        self.door_goes_down()                                     # ... its door closes (taken for a crash) ...
        self.b.poke({"port": PORT, "device": "gpu0", "change": "stopped"})       # ... then the Suite's Stop poke
        self.run_deferred()                                       # (the drain's step runs now)
        self.assertEqual(self.state(), "owner", "B's turn will start the engine the owner stopped")
        self.assertIsNone(self.holder())
        self.assertEqual(self.eff.turn_starts, [])


# ============================================================================ TEST core N5
class AutoFailsAfterHisStop(B15):
    def test_n5_his_late_poke_after_the_lines_start_failed_isnt_a_failure_of_the_card(self):
        self.gaming_then_back()                                   # the line's start for A is under way
        self.b.engine_failed("a", "gpu0", "ComfyUI stopped while it was starting.", auto=True)   # counted ...
        self.b.poke({"port": PORT, "device": "gpu0", "change": "stopped"})       # ... then his Stop's poke
        self.assertEqual(self.hold(), "use_now")
        self.assertEqual(self.b.cards["gpu0"].auto_fails, 0, "his Stop counted as the card failing")
        self.b.owner_action({"card": "gpu0", "action": "give_back"})
        self.b.engine_failed("a", "gpu0", "out of memory", auto=True)            # one real failure later
        self.assertNotEqual(self.state(), "error", "one real failure put the card in error")


# ============================================================================ TEST core N6
class NoAdoptingUnderHisStop(B15):
    def test_n6_after_his_stop_a_waiting_guest_doesnt_adopt_his_engine(self):
        self.a_holds_b_waits()
        self.b.owner_stopped(port=PORT)
        self.door_goes_down()
        self.b.engine_up("gpu0", PORT, PORT + 1000, by=share.OWNER_ID)           # his own ComfyUI on it
        code, ans = self.b.engine_start_check("b", "gpu0")
        self.assertEqual(code, 409, "a waiting guest was let through to adopt the owner's engine")
        self.assertIn("sharing", ans)
        self.assertFalse(self.b._engine_open(self.b.cards["gpu0"], "b"))


# ============================================================================ TEST pages 1 (the line's half)
class OwnerEndedTheTurn(B15):
    def test_pages1_the_owners_end_turn_is_said_on_a_fresh_page(self):
        self.a_holds_b_waits()
        s, j = self.b.admin_action({"card": "gpu0", "action": "end_turn"})
        self.assertEqual(s, 200, j)
        self.assertIsNone(self.b._ticket_of("a", "gpu0"))
        self.assertEqual(self.cardv("a")["you_left"], "ended")
        d = self.b.admit("a", "gpu0", "html")
        self.assertEqual((d.kind, d.text), ("wait", "The owner ended your turn on the RTX 5070 Ti. Get back in line "
                                                    "any time."))
        kind, msg, _ = self.b.submit_begin("a", "gpu0")
        self.assertEqual((kind, msg), ("refuse", "The owner ended your turn on the RTX 5070 Ti."))
        s, j = self.b.join("a", "gpu0")                           # their own join brings them back
        self.assertEqual(s, 200, j)
        self.assertIs(self.cardv("a")["you_left"], False)

    def test_pages1_a_turn_that_hadnt_started_too_and_it_survives_a_restart(self):
        self.with_home()
        self.set(showup_minutes=2, idle_minutes=0)
        self.join("a")
        self.b.admin_action({"card": "gpu0", "action": "end_turn"})
        self.assertEqual(self.cardv("a")["you_left"], "ended")
        self.b.persist()
        self.clock.advance(5)
        self.b = self.other_board()
        self.assertEqual(self.cardv("a")["you_left"], "ended")

    def test_pages1_guard_remove_still_says_removed(self):
        """GUARD: the owner's Remove of the holder is "removed", not "ended"."""
        t = self.a_holds_b_waits()
        s, j = self.b.admin_action({"card": "gpu0", "action": "remove", "ticket": t.ticket})
        self.assertEqual(s, 200, j)
        self.assertEqual(self.cardv("a")["you_left"], "removed")


# ============================================================================ TEST pages 6 (the line's half)
class Bumping(B15):
    def test_pages6_a_turn_letting_its_picture_finish_for_the_owner_says_bumping(self):
        for action in ({"action": "use_now", "how": "after_job"}, {"action": "gaming"}):
            self.setUp()
            self.a_holds_b_waits(game_action="let_finish", finish_max_minutes=5)
            self.eff.running = [item("ra", "a")]
            s, j = self.b.owner_action(dict(action, card="gpu0"))
            self.assertEqual(s, 200, j)
            v = self.cardv("a")
            self.assertEqual(v["state"], "draining")
            # (round 16, TEST pages N6: the reason itself - truthy, as before)
            self.assertEqual(v["holder"]["bumping"], "gaming" if action["action"] == "gaming" else "bumped", action)

    def test_pages6_guard_their_own_done_isnt_bumping(self):
        """GUARD"""
        self.a_holds_b_waits(finish="let_finish", finish_max_minutes=5)
        self.eff.running = [item("ra", "a")]
        self.b.done("a", "gpu0")
        self.assertFalse(self.cardv("a")["holder"].get("bumping"))


if __name__ == "__main__":
    unittest.main()
