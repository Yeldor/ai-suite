"""Phase-2 core fixes, round 14 (share.py): one test per item fixed from the round-5 reports - "TEST core" new
defects 1-6, "TEST critic" P2 A and B and P3 2, 3, 7, 8, 9 and 10, "TEST pages" 1 and 2 (the host's half) and
the client builder's note (a waiting guest's engine-start with get_ready off). The host.py halves are in
test_phase2_core14_host. Each test fails on share.py.bak14 (the copy from before these fixes); the few marked
GUARD pass on both and keep behaviour that must not change.

  D:\\ComfyUI_windows_portable\\python_embeded\\python.exe node\\tests\\test_phase2_core14_share.py [-v]

A FAKE clock and fake effects (test_phase2_core13_share's). No sockets, no processes, nothing outside a
throwaway folder."""
from __future__ import annotations

import json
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
from test_phase2_core13_share import B13  # noqa: E402
from test_phase2_share import M, PORT, item  # noqa: E402

TRAP = re.compile(r"busy|try again in a moment|\bthink|\btools?\b", re.I)
VIP_TEXT = "Right now STUDIO-PC shares its cards only with its VIPs — your place in line is kept."


class B14(B13):
    def hold(self, card="gpu0"):
        h = self.b.cards[card].hold
        return h["kind"] if h else None

    def a_holds_b_waits(self, **kw):
        self.set(**dict({"turn_minutes": 15, "idle_minutes": 0}, **kw))
        self.join("a")
        self.start("a")
        self.join("b")
        return self.b.cards["gpu0"].turn

    def with_home(self):
        self.HOME = True
        self.home = tempfile.mkdtemp(prefix="share_c14_")
        self.addCleanup(shutil.rmtree, self.home, True)
        self.b = self.other_board()
        self.b.engine_up("gpu0", PORT, PORT + 1000)


# ============================================================================ TEST core 1
class StopWhileStarting(B14):
    """The owner's Stop of an engine that is still starting (it has no port on the card yet)."""

    def test_core1_stop_by_port_during_the_lines_start_holds_the_card(self):
        t = self.gaming_then_back()                           # the line's start for A is under way
        self.assertIsNone(self.b.cards["gpu0"].port)
        self.b.owner_stopped(port=PORT)                       # the admin page's Stop (--port): the card's port
        self.assertEqual(self.hold(), "use_now", "the owner's Stop of a starting engine was undone")
        self.assertIsNot(self.b.cards["gpu0"].turn, t)
        self.assertIsNotNone(self.b._ticket_of("a", "gpu0").saved_minutes, "A's minutes owed were lost")
        self.assertIn("The owner stopped", self.notes("a", "bumped")[-1]["text"])
        self.b.engine_failed("a", "gpu0", "ComfyUI stopped while it was starting.", auto=True)   # its start
        self.assertEqual(len(self.eff.turn_starts), 1, "the owner's Stop was retried as a failed start")
        self.assertEqual(self.state(), "owner")
        self.assertEqual(self.b.cards["gpu0"].auto_fails, 0, "the owner's Stop counted as the card failing")

    def test_core1_stop_by_device_during_the_holders_own_cold_start(self):
        self.set(showup_minutes=2, idle_minutes=0)
        self.b.engine_down(PORT)                              # (no line yet: no door kept)
        self.join("a")
        self.join("b")
        self.assertEqual(self.b.engine_start_check("a", "gpu0"), (None, "gpu0"))    # A's own cold start
        self.clock.advance(5)
        self.b.owner_stopped(port=PORT + 77, card_id="gpu0")  # --device gpu0 (its new port isn't known here)
        self.assertEqual(self.hold(), "use_now")
        self.assertIsNone(self.b.cards["gpu0"].turn)
        self.b.engine_failed("a", "gpu0", "ComfyUI stopped while it was starting.")      # A's start's answer
        self.assertEqual(self.state(), "owner")
        tk = self.b._ticket_of("a", "gpu0")
        self.assertEqual(tk.saved_minutes, self.b._s("turn_minutes"), "A keeps the whole turn, owed")

    def test_core1_a_line_start_failing_after_the_owners_stop_ends_the_turn_not_retried(self):
        """(engine_failed alone: the Stop set no_restart while the line's own start ran)"""
        t = self.gaming_then_back()
        self.b.cards["gpu0"].no_restart = True
        self.b.engine_failed("a", "gpu0", "ComfyUI stopped while it was starting.", auto=True)
        self.assertIsNot(self.b.cards["gpu0"].turn, t, "the turn waits on with its show-up time started over")
        self.assertEqual(self.hold(), "use_now")
        self.assertEqual(len(self.eff.turn_starts), 1)

    def test_core1_the_suites_poke_on_a_card_with_no_engine_before(self):
        self.set(idle_minutes=0)
        self.b.engine_down(PORT)
        self.b.cards["gpu0"].last_port = None                 # (this card never had an engine on this host)
        self.join("a")
        self.assertEqual(self.b.engine_start_check("a", "gpu0"), (None, "gpu0"))
        self.b.poke({"port": PORT + 3, "device": "gpu0", "change": "stopped"})   # the Suite's Stop of it
        self.assertEqual(self.hold(), "use_now", "the Suite's Stop of the starting engine changed nothing")
        self.assertIsNone(self.b.cards["gpu0"].turn)

    def test_core1_guard_a_stop_before_the_holders_own_start_isnt_his(self):
        """GUARD (TEST core 4): the owner stopped the idle engine earlier; A's own start failing later is A's
        failure (retried once), not his Stop: no hold."""
        self.set(showup_minutes=2, idle_minutes=0)
        self.b.poke({"port": PORT, "device": "gpu0", "change": "stopped"})
        self.b.engine_down(PORT)
        self.join("a")
        self.clock.advance(5)
        self.assertEqual(self.b.engine_start_check("a", "gpu0"), (None, "gpu0"))
        self.b.engine_failed("a", "gpu0", "out of memory")
        self.assertIsNone(self.hold())
        self.assertEqual(self.holder(), "a")

    def test_core1_guard_a_chat_cards_stop_by_device_alone_isnt_the_picture_engines(self):
        """GUARD: a "stopped" poke naming only a device that also runs a chat engine (Bootleg Claude's) and
        a port it never had is left alone."""
        self.b.engine_up("gpu1", PORT + 1, PORT + 1001)
        self.join("a", card="gpu1")
        self.b.engine_down(PORT + 1)
        self.b.cards["gpu1"].last_port = None
        self.b.poke({"port": PORT + 40, "device": "gpu1", "change": "stopped"})
        self.assertIsNone(self.hold("gpu1"))
        self.assertFalse(self.b.cards["gpu1"].no_restart)


# ============================================================================ TEST core 2
class LateStopPoke(B14):
    def test_core2_an_engine_coming_up_after_the_owners_stop_goes_back(self):
        t = self.a_holds_b_waits(warn_minutes=2)
        self.door_goes_down()                                 # the holder's request found it gone: a "crash"
        self.assertTrue(t.restarting)
        self.assertEqual(len(self.eff.turn_starts), 1)        # (the restart is under way - past turn_wants_engine)
        self.b.poke({"port": PORT, "device": "gpu0", "change": "stopped"})       # the Suite's Stop, late
        self.assertEqual(self.hold(), "use_now")
        self.b.engine_up("gpu0", PORT, PORT + 1000)           # ... and the restart still brings ComfyUI up
        self.assertEqual(self.eff.released, [PORT], "ComfyUI stays up for minutes against the owner's Stop")
        self.assertTrue(self.b.cards["gpu0"].no_restart, "the owner's Stop was forgotten")
        self.assertEqual(self.state(), "owner")
        ans = self.b.gaming_refusal("a", "gpu0")             # (that start's answer: the 409, as for Gaming)
        self.assertIsNotNone(ans)
        self.assertIn("sharing", ans)
        self.assertNotRegex(ans["error"], TRAP)


# ============================================================================ TEST core 3 (REGRESSION)
class OwnersOwnStartDuringGaming(B14):
    def test_core3_the_owners_own_start_during_gaming_stays_a_guests_goes(self):
        s, j = self.b.owner_action({"card": "gpu0", "action": "gaming"})
        self.assertEqual(s, 200, j)
        self.assertEqual(self.eff.released, [PORT])
        self.b.engine_down(PORT)
        self.b.engine_up("gpu0", PORT + 2, PORT + 1002, by=share.OWNER_ID)       # his key, through the host
        self.assertEqual(self.eff.released, [PORT], "the owner's own ComfyUI was taken from him while gaming")
        self.b.engine_down(PORT + 2)
        self.b.put_person("c", {"counts_as_me": True})
        self.b.engine_up("gpu0", PORT + 3, PORT + 1003, by="c")                  # a "counts as me" computer
        self.assertEqual(self.eff.released, [PORT])
        self.b.engine_down(PORT + 3)
        self.b.engine_up("gpu0", PORT + 4, PORT + 1004, by="d")                  # a guest's: still given back
        self.assertEqual(self.eff.released, [PORT, PORT + 4])

    def test_core3_the_owners_own_start_under_his_stop_hold_stays(self):
        self.a_holds_b_waits()
        self.b.owner_stopped(port=PORT)
        self.door_goes_down()
        self.assertEqual(self.hold(), "use_now")
        self.b.engine_up("gpu0", PORT, PORT + 1000, by=share.OWNER_ID)
        self.assertEqual(self.eff.released, [])
        self.assertFalse(self.b.cards["gpu0"].no_restart)


# ============================================================================ TEST core 4
class MissedWithAwayPeople(B14):
    def bumped_back_and_missed(self, b_state):
        self.set(turn_minutes=15, showup_minutes=2, idle_minutes=0, missed="back_one")
        self.join("a")
        self.start("a")
        self.join("b", present=False)
        if b_state == "blocked":
            s, j = self.b.put_person("b", {"blocked_until": "hour"})
            self.assertEqual(s, 200, j)
        s, j = self.b.owner_action({"card": "gpu0", "action": "use_now", "how": "now"})
        self.assertEqual(s, 200, j)
        if b_state == "away":
            self.tick(share.AWAY_S + 1)
            self.assertEqual(self.b._ticket_of("b", "gpu0").state, "away")
        self.b.owner_action({"card": "gpu0", "action": "give_back"})
        self.assertEqual(self.holder(), "a")
        self.tick(2.1 * M)                                    # A's computer is asleep: missed

    def test_core4_only_someone_away_waits_the_place_is_kept_not_offered_again(self):
        self.bumped_back_and_missed("away")
        self.assertIsNone(self.b.cards["gpu0"].turn, "offered again at once - a second miss removes them")
        tk = self.b._ticket_of("a", "gpu0")
        self.assertTrue(tk.parked)
        self.assertEqual(tk.saved_minutes, 15)
        self.assertEqual(self.notes("a", "missed")[-1]["text"], "You missed your turn. Your place is kept for when "
                                                                "you're back.")

    def test_core4_only_someone_blocked_waits(self):
        self.bumped_back_and_missed("blocked")
        self.assertIsNone(self.b.cards["gpu0"].turn)
        self.assertTrue(self.b._ticket_of("a", "gpu0").parked)

    def test_core4_someone_away_and_someone_waiting_the_waiting_one_goes_next(self):
        self.set(turn_minutes=15, showup_minutes=2, idle_minutes=0, missed="back_one")
        self.join("a")
        self.start("a")
        self.join("b", present=False)
        self.join("c")
        self.b.owner_action({"card": "gpu0", "action": "use_now", "how": "now"})
        self.tick(share.AWAY_S + 1)                           # B is away, C is here
        self.b.owner_action({"card": "gpu0", "action": "give_back"})
        self.assertEqual(self.holder(), "a")
        self.tick(2.1 * M)
        self.assertEqual(self.holder(), "c", "A was put behind someone away and offered the card again")
        self.assertFalse(self.b._ticket_of("a", "gpu0").parked)


# ============================================================================ TEST core 5
class HoldsAfterACrash(B14):
    HOME = True

    def test_core5_done_gaming_then_a_crash_within_2_s_doesnt_bring_gaming_back(self):
        self.a_holds_b_waits()
        s, j = self.b.owner_action({"card": "gpu0", "action": "gaming"})
        self.assertEqual(s, 200, j)
        self.b.persist()                                      # (the line file, with the Gaming hold)
        self.clock.advance(1)
        s, j = self.b.owner_action({"card": "gpu0", "action": "give_back"})      # Done gaming ...
        self.assertEqual(s, 200, j)
        self.clock.advance(1)                                 # ... and a crash before the line file is written
        b2 = self.other_board()
        self.assertIsNone(b2.cards["gpu0"].hold, "Gaming came back after Done gaming")

    def test_core5_guard_an_older_share_json_without_holds_still_reads_the_line_files(self):
        """GUARD: share.json from before holds were saved in it: the line file's hold is still read back."""
        s, j = self.b.owner_action({"card": "gpu0", "action": "gaming"})
        self.assertEqual(s, 200, j)
        self.b.persist()
        path = os.path.join(self.home, share.SETTINGS_FILE)
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        data.pop("holds", None)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f)
        self.clock.advance(1)
        b2 = self.other_board()
        self.assertEqual(b2.cards["gpu0"].hold["kind"], "gaming")


# ============================================================================ TEST core 6 = critic P2 B
class OnlyMyVips(B14):
    def test_p2b_only_my_vips_keeps_non_vips_waiting_and_tells_them(self):
        self.vip("c")
        self.a_holds_b_waits()                                # A holds (no VIP), B waits (no VIP)
        self.join("c")                                        # C waits (VIP)
        self.set(access="vip_only")
        self.assertEqual([n["text"] for n in self.notes("b", "card_paused")], [VIP_TEXT])
        self.assertEqual(self.notes("c", "card_paused"), [])
        self.assertEqual(self.notes("a", "card_paused"), [], "the holder's turn goes on")
        self.assertNotRegex(VIP_TEXT, TRAP)
        mine = next(e for e in self.cardv("b")["line"] if e["you"])
        self.assertIsNone(mine["eta"], "a place that won't be offered the card has an estimate")
        self.b.done("a", "gpu0")
        self.assertEqual(self.holder(), "c")
        self.b.done("c", "gpu0")
        self.assertIsNone(self.holder())
        v = self.cardv("b")
        self.assertEqual((v["state"], v["why"], v["paused"]),
                         ("paused", "Right now STUDIO-PC shares its cards only with its VIPs", True),
                         "the card reads free to someone it isn't shared with")
        self.assertEqual(self.cardv("host", owner=True)["state"], "free")
        code, ans = self.b.engine_start_check("b", "gpu0")
        self.assertEqual(code, 409, ans)
        self.assertEqual(ans["error"], VIP_TEXT)
        self.assertIn("sharing", ans)
        self.b.engine_up("gpu0", PORT, PORT + 1000)
        self.assertFalse(self.b._engine_open(self.b.cards["gpu0"], "b"))
        d = self.b.admit("b", "gpu0", "html")
        self.assertEqual((d.kind, d.status, d.text), ("wait", 409, VIP_TEXT))
        kind, msg, _details = self.b.submit_begin("b", "gpu0")
        self.assertEqual((kind, msg), ("refuse", VIP_TEXT), "a non-VIP's picture is saved and never runs")
        self.set(access="everyone")
        self.assertEqual([n["text"] for n in self.notes("b", "card_resumed")], ["The RTX 5070 Ti is shared again."])
        self.assertEqual(self.holder(), "b")

    def test_p2b_a_vip_mark_taken_away_while_waiting(self):
        self.set(access="vip_only")
        self.vip("a", "b")
        self.a_holds_b_waits()
        s, j = self.b.put_person("b", {"vip": False})
        self.assertEqual(s, 200, j)
        self.assertEqual([n["text"] for n in self.notes("b", "card_paused")], [VIP_TEXT])
        s, j = self.b.put_person("b", {"vip": True})
        self.assertEqual(s, 200, j)
        self.assertEqual(len(self.notes("b", "card_resumed")), 1)

    def test_p2b_nobody_then_only_my_vips_isnt_shared_again_for_a_non_vip(self):
        self.a_holds_b_waits()
        self.set(access="nobody")
        self.set(access="vip_only")
        self.assertEqual(self.notes("b", "card_resumed"), [], "told it's shared again - it isn't, for them")
        self.assertEqual(self.notes("b", "card_paused")[-1]["text"], VIP_TEXT)


# ============================================================================ critic P2 A
class RestoredPlace(B14):
    def restarted(self):
        self.with_home()
        self.a_holds_b_waits()
        self.b.persist()
        self.clock.advance(5)
        b2 = self.other_board()                               # (the Suite restarted: no engine, no kept door)
        self.assertIsNone(b2.cards["gpu0"].port)
        self.assertEqual(b2._ticket_of("a", "gpu0").state, "away")
        return b2

    def test_p2a_the_holders_engine_start_after_a_restart_gets_the_card(self):
        b2 = self.restarted()
        self.assertEqual(b2.engine_start_check("a", "gpu0"), (None, "gpu0"), "a restored place never gets a turn")
        t = b2.cards["gpu0"].turn
        self.assertEqual((t.person, t.kind), ("a", "hand_back"))

    def test_p2a_a_join_and_a_start_too(self):
        b2 = self.restarted()
        s, j = b2.join("a", "gpu0")
        self.assertEqual((s, j["state"]), (200, "ready"), j)
        b3 = self.other_board()
        s, j = b3.start("a", card_id="gpu0")
        self.assertEqual(s, 200, j)


# ============================================================================ critic P3 2
class StopDuringADrain(B14):
    def test_p3_2_the_owners_stop_while_a_turn_lets_its_picture_finish_holds_the_card(self):
        self.a_holds_b_waits(finish="let_finish", finish_max_minutes=5)
        self.eff.running = [item("ra", "a")]
        self.b.done("a", "gpu0")                              # A is done; its picture is let finish
        self.assertTrue(self.b.cards["gpu0"].turn.drain)
        self.b.owner_stopped(port=PORT)                       # ... and the owner stops the engine
        self.door_goes_down()
        self.assertEqual(self.state(), "owner", "the next turn would start the engine the owner stopped")
        self.assertIsNone(self.holder())
        self.assertEqual(self.eff.turn_starts, [])


# ============================================================================ critic P3 3
class OldStopHold(B14):
    HOME = True

    def test_p3_3_the_owners_stop_hold_isnt_brought_back_the_next_day(self):
        self.a_holds_b_waits()
        self.b.owner_stopped(port=PORT)
        self.door_goes_down()
        self.assertEqual(self.hold(), "use_now")
        self.clock.advance(share.USE_NOW_RESTORE_MAX_S + 60 if hasattr(share, "USE_NOW_RESTORE_MAX_S")
                           else 6 * 3600 + 60)
        b2 = self.other_board()
        self.assertIsNone(b2.cards["gpu0"].hold, "the card still reads 'owner' the next day")

    def test_p3_3_guard_a_restart_soon_after_keeps_it(self):
        """GUARD: within the hour, the hold comes back."""
        self.a_holds_b_waits()
        self.b.owner_stopped(port=PORT)
        self.door_goes_down()
        self.clock.advance(3600)
        b2 = self.other_board()
        self.assertEqual(b2.cards["gpu0"].hold["kind"], "use_now")


# ============================================================================ critic P3 7 (core half)
class SweptPoke(B14):
    def test_p3_7_guard_a_swept_poke_isnt_the_owners_stop(self):
        """GUARD (the host's sweep through /v1/agent is test_phase2_core14_host's): a "swept" poke for the
        engine a turn is restarting leaves the restart alone."""
        t = self.a_holds_b_waits()
        self.door_goes_down()
        self.b.poke({"port": PORT, "device": "gpu0", "change": "swept"})
        self.assertIs(self.b.cards["gpu0"].turn, t)
        self.assertTrue(t.restarting)
        self.assertFalse(self.b.cards["gpu0"].no_restart)
        self.assertIsNone(self.hold())


# ============================================================================ critic P3 8
class DeviceError(B14):
    def test_p3_8_a_cuda_error_reads_the_cards_and_a_dropped_card_goes_to_error(self):
        self.a_holds_b_waits()
        self.eff.cards_ = [{"id": "gpu0", "name": "RTX 5070 Ti", "services": ["image"], "state": "missing"},
                           {"id": "gpu1", "name": "RTX 4050", "services": ["image", "chat"]}]
        self.assertFalse(self.b.engine_error(PORT, "ValueError: a workflow input is wrong"))
        self.assertEqual(self.state(), "in_use", "a workflow's own error read the cards")
        self.assertTrue(self.b.engine_error(PORT, "RuntimeError: CUDA error: unspecified launch failure"))
        self.assertEqual(self.state(), "error", "every picture fails for the rest of the turn")
        self.assertIsNotNone(self.b._ticket_of("a", "gpu0").saved_minutes, "A's time isn't owed")
        self.assertTrue(self.notes("host", "card_problem"))

    def test_p3_8_at_most_one_read_a_minute(self):
        self.a_holds_b_waits()
        reads = []
        self.eff.cards = lambda: reads.append(1) or self.eff.cards_
        # (round 15: an out-of-memory error is never a card read - test_phase2_core15_share OutOfMemory)
        self.assertTrue(self.b.engine_error(PORT, "RuntimeError: CUDA error: an illegal instruction was encountered"))
        self.assertFalse(self.b.engine_error(PORT, "RuntimeError: CUDA error: an illegal instruction was encountered"))
        self.assertEqual(len(reads), 1)
        self.clock.advance(share.DEVICE_LOOK_S + 1)
        self.assertTrue(self.b.engine_error(PORT, "RuntimeError: CUDA error: device-side assert triggered"))
        self.assertEqual(len(reads), 2)

    def test_p3_8_a_failed_pictures_history_text(self):
        entry = {"status": {"status_str": "error", "messages": [
            ["execution_start", {"prompt_id": "x"}],
            ["execution_error", {"exception_type": "RuntimeError", "exception_message": "CUDA error: unknown"}]]}}
        self.assertEqual(share.history_error(entry), "RuntimeError: CUDA error: unknown")
        self.assertEqual(share.history_error({"status": {"status_str": "success", "messages": []}}), "")
        self.assertEqual(share.history_error(None), "")

    def test_p3_8_queue_seen_names_pictures_that_left_while_a_line_is_there(self):
        self.a_holds_b_waits()
        self.b.queue_seen(PORT, [item("p1", "a")], [item("p2", "a")])
        self.assertEqual(self.b.queue_seen(PORT, [], [item("p2", "a")]), ["p1"])


# ============================================================================ critic P3 9
class ClosingWords(B14):
    def test_p3_9_the_closing_notice_says_how_to_keep_the_place(self):
        self.a_holds_b_waits()
        self.assertTrue(self.b.closing_notice())
        self.assertEqual(self.notes("b", "card_paused")[-1]["text"],
                         "STUDIO-PC stopped sharing for now. If it's back within 5 minutes, open your app again to "
                         "keep your place.")
        self.assertIs(self.notes("b", "card_paused")[-1]["closing"], True)


# ============================================================================ critic P3 10
class CheckAgainCount(B14):
    def test_p3_10_check_again_starts_the_lines_failure_count_over(self):
        t = self.a_holds_b_waits()
        self.door_goes_down()
        self.b.engine_failed("a", "gpu0", "x", auto=True)    # the restart fails (A's turn ends, owed) ...
        self.b.engine_failed("a", "gpu0", "x", auto=True)    # ... and the start for A's next turn: error
        self.assertEqual(self.state(), "error")
        s, j = self.b.check_again("a", "gpu0")
        self.assertEqual(s, 200, j)
        self.assertNotEqual(self.state(), "error")
        self.assertEqual(self.b.cards["gpu0"].auto_fails, 0)
        nt = self.b.cards["gpu0"].turn
        self.assertIsNot(nt, t)
        self.b.engine_failed("a", "gpu0", "x", auto=True)    # one failure after Check again isn't two in a row
        self.assertNotEqual(self.state(), "error", "after Check again one more failure put it back in error")


# ============================================================================ TEST pages 1 (the host's half)
class NeverDrainingUnstarted(B14):
    def test_pages1_gaming_on_a_turn_that_never_started_is_never_draining(self):
        t = self.gaming_then_back()                           # A's turn, its engine starting
        deferred = []
        self.b.spawn = deferred.append                        # (work after the lock waits: a real thread's gap)
        s, j = self.b.owner_action({"card": "gpu0", "action": "gaming"})
        self.assertEqual(s, 200, j)
        self.assertEqual(j["state"], "gaming", "the answer says the turn is draining")
        self.assertEqual(self.state(), "gaming")
        self.assertIsNot(self.b.cards["gpu0"].turn, t)
        self.assertNotIn("draining", [c["state"] for c in self.b.view("a")["cards"]])
        self.assertEqual(self.b._ticket_of("a", "gpu0").saved_minutes, 15)
        self.b.spawn = lambda fn: fn()
        for fn in deferred:
            fn()
        self.assertEqual(self.state(), "gaming")

    def test_pages1_a_card_problem_on_a_starting_turn_is_error_at_once(self):
        self.gaming_then_back()
        self.b.spawn = lambda fn: None                        # (nothing after the lock runs at all)
        self.b.engine_failed("a", "gpu0", "x", auto=True)
        self.b.engine_failed("a", "gpu0", "x", auto=True)
        self.assertEqual(self.state(), "error")

    def test_pages1_guard_a_started_turn_still_drains(self):
        """GUARD: a turn that has started drains (its pictures are taken out and saved first)."""
        self.a_holds_b_waits()
        deferred = []
        self.b.spawn = deferred.append
        self.b.owner_action({"card": "gpu0", "action": "gaming"})
        self.assertEqual(self.state(), "draining")


# ============================================================================ TEST pages 2 (the host's half)
class MissedHandBackView(B14):
    def test_pages2_a_place_that_missed_its_hand_back_isnt_first_when_its_back(self):
        self.set(turn_minutes=15, showup_minutes=2, idle_minutes=0, missed="back_one")
        self.join("a")
        self.start("a")
        self.join("b")
        self.b.owner_action({"card": "gpu0", "action": "use_now", "how": "now"})
        self.b.owner_action({"card": "gpu0", "action": "give_back"})
        self.tick(2.1 * M)                                    # A missed the hand-back: B has the card
        self.assertEqual(self.holder(), "b")
        mine = next(e for e in self.cardv("a")["line"] if e["you"])
        self.assertEqual((mine["hand_back"], mine.get("missed"), mine["saved_minutes"]), (False, True, 15),
                         "the pages say 'you're first when it's back'")
        own = next(e for e in self.cardv("host", owner=True)["line"] if e["id"] == "a")
        self.assertIs(own["missed"], True)

    def test_pages2_guard_a_bumped_place_is_still_a_hand_back(self):
        """GUARD: bumped by the owner (and not missed): first when it's back."""
        self.set(turn_minutes=15, idle_minutes=0)
        self.join("a")
        self.start("a")
        self.join("b")
        self.b.owner_action({"card": "gpu0", "action": "use_now", "how": "now"})
        mine = next(e for e in self.cardv("a")["line"] if e["you"])
        self.assertIs(mine["hand_back"], True)


# ============================================================================ the client builder's note
class GetReadyOff(B14):
    def test_client_a_waiting_guests_start_with_get_ready_off_waits_in_line(self):
        self.a_holds_b_waits(get_ready=False)
        code, ans = self.b.engine_start_check("b", "gpu0")
        self.assertEqual(code, 409, "a waiting computer gets a use of the engine it can do nothing with")
        self.assertEqual(ans["sharing"]["state"], "waiting")
        self.assertEqual(ans["sharing"]["position"], 1)
        self.assertNotRegex(ans["error"], TRAP)

    def test_client_guard_with_get_ready_on_it_may_look(self):
        """GUARD: get ready on: a waiting computer may adopt the running engine (to look and save pictures)."""
        self.a_holds_b_waits(get_ready=True)
        self.assertEqual(self.b.engine_start_check("b", "gpu0"), (None, "gpu0"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
