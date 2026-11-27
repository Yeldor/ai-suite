"""Phase-2 core fixes, round 13 (host.py, with share.py): the real host server in-process, the FAKE agent and
the stdlib fake ComfyUI. One test per host-side fix; each fails on the .bak13 copies (tests marked GUARD pass
on both):

  - TEST core 1 / critic F2: an engine-start that finishes after the owner pressed Gaming gets the 409
    "sharing" answer, and ComfyUI goes again
  - TEST core 2: the line's failed start for a turn is retried once (engine_failed after the card is free)
  - TEST core 3: a start for a turn asked while another start runs on the card is done after it, not dropped
  - TEST critic F1: after the owner's own Stop, the guest's own engine-start waits (the card is his) until
    Give it back
  - TEST critic F3: Gaming stops an engine only a keep-warm still holds (never one an open window holds)
  - TEST critic F7 (host side): the line's game look is the keep-warm's full-screen question
  - TEST critic F11 (host side): the cards are read again before the line's own start
  - TEST leftovers note: POST /v1/shutdown {"if_idle": true} answers 409 {"error": "in use"} while anything
    is in use; _watch_parent skips the zombie check when agent.pid_alive has one

  D:\\ComfyUI_windows_portable\\python_embeded\\python.exe node\\tests\\test_phase2_core13_host.py [-v]

Minutes are shrunk (share.MINUTE = 0.2 s). Loopback only, throwaway homes; the agent is the fake one (no
real engine, GPU or full-screen look); nothing real is started."""
from __future__ import annotations

import os
import re
import sys
import threading
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

from helpers import req, wait_for  # noqa: E402
from test_phase2_core12_host import Base as C12Base  # noqa: E402

import agent  # noqa: E402
import share  # noqa: E402

TRAP = re.compile(r"busy|try again in a moment|\bthink|\btools?\b", re.I)


class Base(C12Base):
    def hold(self):
        h = self.app.share.cards["gpu0"].hold
        return h["kind"] if h else None

    def gaming_with_line(self):
        """A holds the card with a picture running, B waits; Gaming: the engine goes, its door is kept."""
        door, port, eng, pa = self.a_holds_b_waits(4.0)
        s, j = self.owner({"card": "gpu0", "action": "gaming"})
        self.assertEqual(s, 200, j)
        self.assertTrue(wait_for(lambda: not self.fake.running("comfy"), 10), "the engine wasn't given back")
        self.assertTrue(wait_for(lambda: self.app.proxies.kept_port("gpu0") == door, 5))
        return door, port


# ============================================================================ TEST core 1 = critic F2
class GamingDuringStart(Base):
    def test_core1_a_start_finishing_after_gaming_gets_409_and_comfyui_goes(self):
        self.fake.start_sleep = 2.0                           # (a cold ComfyUI start)
        got = {}
        th = threading.Thread(target=lambda: got.update(r=self.start(self.A)), daemon=True)
        th.start()
        self.assertTrue(wait_for(lambda: self.fake.count("engine-start") >= 1, 5))
        time.sleep(0.3)
        s, j = self.owner({"card": "gpu0", "action": "gaming"})          # pressed while it starts
        self.assertEqual(s, 200, j)
        th.join(30)
        s, a = got["r"]
        self.assertEqual(s, 409, a)
        self.assertIn("sharing", a)
        self.assertNotRegex(a["error"], TRAP)
        self.assertTrue(wait_for(lambda: not self.fake.running("comfy"), 10),
                        "ComfyUI stays up on the card the owner is gaming on")
        time.sleep(1.0)
        self.assertEqual(self.fake.running("comfy"), [])


# ============================================================================ TEST core 2 / 3
class LineStarts(Base):
    def test_core2_the_lines_failed_start_is_retried_once(self):
        self.gaming_with_line()
        tries = []

        def on_start(argv):
            tries.append(argv)
            return {"error": "ComfyUI stopped while it was starting (test)."} if len(tries) == 1 else None
        self.fake.on_start = on_start
        s, j = self.owner({"card": "gpu0", "action": "give_back"})      # Done gaming
        self.assertEqual(s, 200, j)
        self.assertTrue(wait_for(lambda: self.fake.running("comfy"), 10), "the failed start wasn't tried again")
        self.assertEqual(len(tries), 2)
        self.assertEqual(self.holder(), self.ca)
        self.assertNotEqual(self.card(self.OWN)["state"], "error")

    def test_core3_a_start_asked_while_another_runs_isnt_dropped(self):
        self.gaming_with_line()
        gate, tries = threading.Event(), []

        def on_start(argv):
            tries.append(argv)
            if len(tries) == 1:                               # A's start is slow ... and then fails
                gate.wait(15)
                return {"error": "ComfyUI stopped while it was starting (test)."}
            return None
        self.fake.on_start = on_start
        self.owner({"card": "gpu0", "action": "give_back"})
        self.assertTrue(wait_for(lambda: len(tries) == 1, 5))
        # Meanwhile A leaves: B's turn comes up and asks for its own start while A's still runs.
        s, j, _, _ = req(self.P, "POST", "/v1/share/leave", token=self.A, body={"card": "gpu0"})
        self.assertEqual(s, 200, j)
        self.assertTrue(wait_for(lambda: self.holder() == self.cb, 5))
        time.sleep(0.3)
        gate.set()
        self.assertTrue(wait_for(lambda: self.fake.running("comfy"), 10), "B's start was dropped")
        self.assertEqual(self.holder(), self.cb)
        self.assertEqual(len(tries), 2)


# ============================================================================ TEST critic F1
class OwnersStop(Base):
    def test_f1_the_guests_own_start_after_the_owners_stop_waits_until_give_back(self):
        s, a = self.start(self.A)
        door, port = a["proxy_port"], a["port"]
        self.ws(door, self.A)
        s, b = self.start(self.B)
        self.assertIsNotNone(self.turn().started)
        s, r = self.env.agent(self.OWN, "engine-stop", "--port", port)   # the owner's Stop
        self.assertEqual(s, 200, r)
        self.assertTrue(wait_for(lambda: self.hold() == "use_now", 5), "the card isn't held for the owner")
        s, j = self.start(self.A)                             # the guest's Suite starting it again for its turn
        self.assertEqual(s, 409, j)
        self.assertIn("sharing", j)
        time.sleep(0.5)
        self.assertEqual(self.fake.running("comfy"), [], "the owner's Stop was undone")
        self.assertEqual(self.card(self.OWN)["state"], "owner")
        s, j = self.owner({"card": "gpu0", "action": "give_back"})
        self.assertEqual(s, 200, j)
        self.assertTrue(wait_for(lambda: self.fake.running("comfy"), 10), "Give it back didn't start it for A")
        self.assertEqual(self.holder(), self.ca)


# ============================================================================ TEST critic F3
class GamingWarm(Base):
    def add_lease(self, port, lease):
        with self.fake.lock:
            self.fake.engines[port]["leases"]["L-test"] = dict(lease, since=time.time())

    def test_f3_gaming_stops_an_engine_only_a_keep_warm_holds(self):
        door, port, eng, pa = self.a_holds_b_waits(4.0)
        # (the owner's own ComfyUI window on this engine closed a minute ago: its keep-warm lease)
        self.add_lease(port, {"holder": "warm", "expires": time.time() + 180, "role": "owner", "by": "suite",
                              "label": "ComfyUI"})
        s, j = self.owner({"card": "gpu0", "action": "gaming"})
        self.assertEqual(s, 200, j)
        self.assertTrue(wait_for(lambda: port not in self.fake.running("comfy"), 10),
                        "a keep-warm kept ComfyUI in the card's memory into the game")
        self.assertIn(["engine-stop", "--port", str(port)], self.fake.calls)

    def test_f3_guard_an_open_owner_window_keeps_it(self):
        """GUARD: the owner's window still open on it: it keeps running (the board asks him instead)."""
        door, port, eng, pa = self.a_holds_b_waits(4.0)
        self.fake.live.add(424242)
        self.add_lease(port, {"holder": "proc", "pid": 424242, "role": "owner", "by": "suite", "label": "ComfyUI"})
        s, j = self.owner({"card": "gpu0", "action": "gaming"})
        self.assertEqual(s, 200, j)
        self.assertTrue(wait_for(lambda: self.fake.count("engine-release") >= 1, 10))
        time.sleep(1.0)
        self.assertIn(port, self.fake.running("comfy"))
        self.assertNotIn(["engine-stop", "--port", str(port)], self.fake.calls)


# ============================================================================ TEST critic F7 (host side)
class GameLook(Base):
    def test_f7_a_timed_gaming_asks_the_full_screen_question_once(self):
        looks = []
        self.app.holds.fullscreen = lambda: looks.append(1) or True     # (no real look at this computer)
        s, j = self.owner({"card": "gpu0", "action": "gaming", "until": "minutes", "minutes": 1})   # (0.2 s)
        self.assertEqual(s, 200, j)
        self.assertTrue(wait_for(lambda: looks, 5), "nobody looked for a game")
        time.sleep(1.0)
        self.assertEqual(self.hold(), "gaming", "Gaming ended in the middle of the game")
        self.assertEqual(len(looks), 1)
        n = [x for x in self.state(self.OWN)["notices"] if x["kind"] == "gaming_extended"]
        self.assertEqual(len(n), 1)


# ============================================================================ TEST critic F11 (host side)
class TurnStartReadsCards(Base):
    def test_f11_a_dropped_card_reads_disconnected_before_the_line_starts_it(self):
        self.gaming_with_line()
        share.CARDS_TTL = 3600                                # (only a forced read reads the cards again)
        self.app.share.ensure_cards(force=True)
        fake_run, dropped = agent.run, []

        def run(argv, home=None):
            if dropped and argv and argv[0] == "gpus":        # the eGPU dropped during the game
                return {"gpus": [{"id": "gpu0", "state": "missing"}],
                        "assign": {"image": ["gpu0", "gpu1"], "llm": ["gpu1"]}}
            return fake_run(argv, home=home)
        agent.run = run                                       # (helpers.Env puts the real one back)
        dropped.append(1)
        starts = self.fake.count("engine-start")
        s, j = self.owner({"card": "gpu0", "action": "give_back"})
        self.assertEqual(s, 200, j)
        self.assertTrue(wait_for(lambda: self.card(self.OWN)["state"] == "error", 5), self.card(self.OWN))
        time.sleep(0.5)
        self.assertEqual(self.fake.count("engine-start"), starts, "an engine-start on a card that dropped")


# ============================================================================ TEST leftovers note
class ShutdownIfIdle(Base):
    def shutdown(self, body):
        s, j, _, _ = req(self.P, "POST", "/v1/shutdown", token=self.OWN, body=body)
        return s, j

    def test_left_if_idle_refuses_while_someone_is_in_line_then_stops(self):
        s, a = self.start(self.A)
        self.assertEqual(self.shutdown({"if_idle": True}), (409, {"error": "in use"}))
        self.assertFalse(self.app.stop_requested.is_set())
        s, r = self.env.agent(self.A, "engine-stop", "--port", a["port"])     # A is done with it
        self.assertEqual(s, 200, r)
        self.assertTrue(wait_for(lambda: self.app.in_use() is None, 5), self.app.in_use())
        self.assertEqual(self.shutdown({"if_idle": True}), (200, {"ok": True}))
        self.assertTrue(self.app.stop_requested.is_set())

    def test_left_if_idle_refuses_while_a_start_is_under_way(self):
        self.fake.start_sleep = 2.0
        th = threading.Thread(target=lambda: self.env.agent(self.OWN, "engine-start", "--device", "gpu1"),
                              daemon=True)
        th.start()
        self.assertTrue(wait_for(lambda: self.fake.count("engine-start") >= 1, 5))
        self.assertEqual(self.shutdown({"if_idle": True}), (409, {"error": "in use"}))
        th.join(20)
        self.assertFalse(self.app.stop_requested.is_set())

    def test_left_guard_a_plain_shutdown_still_stops(self):
        """GUARD: without if_idle (and with no body at all) it stops, in use or not."""
        self.start(self.A)
        s, j, _, _ = req(self.P, "POST", "/v1/shutdown", token=self.OWN)
        self.assertEqual((s, j), (200, {"ok": True}))
        # (round 14: the plain shutdown answers first and is marked a moment after, on the handler's thread -
        # failed 1 of 5 when looked at at once)
        self.assertTrue(wait_for(lambda: self.app.stop_requested.is_set(), 5))


class ParentWatch(Base):
    def watch(self, pid_alive):
        saved = agent.pid_alive
        agent.pid_alive = pid_alive
        try:
            self.app.parent_pid = 424242
            self.app._watch_parent()                          # (returns at once: the parent is gone)
        finally:
            agent.pid_alive = saved

    def test_left_watch_parent_skips_the_zombie_check(self):
        calls = []

        def pid_alive(pid, zombie_check=True):
            calls.append((pid, zombie_check))
            return False
        self.watch(pid_alive)
        self.assertEqual(calls, [(424242, False)], "the Mac would run ps every 2 s")
        self.assertTrue(self.app.stop_requested.is_set())

    def test_left_guard_an_agent_without_the_parameter(self):
        """GUARD: an agent.py from before the zombie check is called the old way."""
        calls = []

        def pid_alive(pid):
            calls.append(pid)
            return False
        self.watch(pid_alive)
        self.assertEqual(calls, [424242])


if __name__ == "__main__":
    unittest.main(verbosity=2)
