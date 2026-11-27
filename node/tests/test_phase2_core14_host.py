"""Phase-2 core fixes, round 14 (host.py, with share.py): the real host server in-process, the FAKE agent and
the stdlib fake ComfyUI. One test per host-side fix; each fails on the .bak14 copies:

  - TEST core 1: the owner's Stop (admin page: engine-stop --device / --port) of an engine still starting for
    someone's turn (the line's start after Done gaming) holds the card for him - never retried
  - TEST core 3 (REGRESSION): the owner's own engine-start during Gaming - his key, a "counts as me"
    computer - stays up
  - TEST critic P3 7: the owner's engine-sweep through the host isn't his Stop (a turn's engine it ended is
    started again, as after a crash)
  - TEST critic P3 8: a picture failing with a CUDA error on a card that dropped (ComfyUI still up) puts the
    card in "error" with the turn's time owed - read from the picture's history (ComfyUI sends its
    execution_error to the queuing window only)
  - the client builder's note: a waiting guest's engine-start with get_ready off gets the 409 "sharing", and
    no use of the engine

  D:\\ComfyUI_windows_portable\\python_embeded\\python.exe node\\tests\\test_phase2_core14_host.py [-v]

Minutes are shrunk (share.MINUTE = 0.2 s). Loopback only, throwaway homes; the agent is the fake one (no real
engine, GPU or card read); nothing real is started."""
from __future__ import annotations

import os
import sys
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

from helpers import req, wait_for  # noqa: E402
from test_phase2_core13_host import Base as C13Base  # noqa: E402

import agent  # noqa: E402


class Base(C13Base):
    def stop_kills_the_start(self):
        """Like the real agent: an engine-start whose engine was stopped while it started answers an error."""
        orig = self.fake._start

        def _start(argv, opts):
            r = orig(argv, opts)
            with self.fake.lock:
                gone = bool(r.get("ok")) and r.get("port") not in self.fake.engines
            return {"error": "ComfyUI stopped while it was starting (test)."} if gone else r
        self.fake._start = _start

    def owed(self, tok):
        tk = self.app.share._ticket_of(self.env.cid(tok), "gpu0")
        return tk.saved_minutes if tk is not None else None


# ============================================================================ TEST core 1
class StopWhileStarting(Base):
    def stop_during_the_lines_start(self, *how):
        door, port = self.gaming_with_line()                  # A held the card (B waits); Gaming
        self.stop_kills_the_start()
        self.fake.start_sleep = 2.0
        n0 = self.fake.count("engine-start")
        s, j = self.owner({"card": "gpu0", "action": "give_back"})      # Done gaming: the line starts it for A
        self.assertEqual(s, 200, j)
        self.assertTrue(wait_for(lambda: self.fake.count("engine-start") > n0, 5))
        time.sleep(0.4)                                       # (its engine is there, its start not answered yet)
        args = [a.replace("PORT", str(port)) for a in how]
        s, r = self.env.agent(self.OWN, "engine-stop", *args)            # the admin page's Engines-tab Stop
        self.assertEqual(s, 200, r)
        self.assertTrue(wait_for(lambda: self.hold() == "use_now", 5), "the owner's Stop of a starting engine "
                                                                        "doesn't hold the card for him")
        time.sleep(3.0)                                       # (the start's own answer, and anything after it)
        self.assertEqual(self.fake.count("engine-start"), n0 + 1, "his Stop was retried as a failed start")
        self.assertEqual(self.fake.running("comfy"), [], "ComfyUI is back up against the owner's Stop")
        self.assertEqual(self.card(self.OWN)["state"], "owner")
        self.assertIsNotNone(self.owed(self.A), "A's minutes owed were lost")

    def test_core1_stop_by_device(self):
        self.stop_during_the_lines_start("--device", "gpu0")

    def test_core1_stop_by_port(self):
        self.stop_during_the_lines_start("--port", "PORT")


# ============================================================================ TEST core 3 (REGRESSION)
class OwnersStartDuringGaming(Base):
    def test_core3_the_owners_own_start_during_gaming_stays_up(self):
        s, j = self.owner({"card": "gpu0", "action": "gaming"})
        self.assertEqual(s, 200, j)
        s, r = self.env.agent(self.OWN, "engine-start", "--device", "gpu0")
        self.assertEqual(s, 200, r)
        self.assertTrue(r.get("ok"), r)
        time.sleep(1.5)
        self.assertIn(r["port"], self.fake.running("comfy"), "the owner's own ComfyUI was stopped under him")

    def test_core3_a_counts_as_me_computer_too(self):
        s, j, _, _ = req(self.P, "PUT", f"/v1/share/people/{self.cb}", token=self.OWN, body={"counts_as_me": True})
        self.assertEqual(s, 200, j)
        s, j = self.owner({"card": "gpu0", "action": "gaming"})
        self.assertEqual(s, 200, j)
        s, r = self.start(self.B)
        self.assertEqual(s, 200, r)
        self.assertTrue(r.get("ok"), r)
        time.sleep(1.5)
        self.assertIn(r["port"], self.fake.running("comfy"))


# ============================================================================ TEST critic P3 7
class SweepIsntHisStop(Base):
    def test_p3_7_the_owners_sweep_ending_a_turns_engine_is_restarted_like_a_crash(self):
        s, a = self.start(self.A)
        door, port = a["proxy_port"], a["port"]
        self.ws(door, self.A)
        s, b = self.start(self.B)
        self.assertIsNotNone(self.turn().started)
        with self.fake.lock:
            self.fake.engines[port]["leases"].clear()         # (nothing holds it any more: the sweep's to end)
        n0 = self.fake.count("engine-start")
        s, r = self.env.agent(self.OWN, "engine-sweep")
        self.assertEqual(s, 200, r)
        self.assertIn(port, r.get("stopped") or [])
        self.assertTrue(wait_for(lambda: self.fake.count("engine-start") > n0, 5),
                        "a sweep was taken for the owner's Stop: A's turn ended and the card is held")
        self.assertIsNone(self.hold())
        self.assertTrue(wait_for(lambda: self.fake.running("comfy"), 10))


# ============================================================================ TEST critic P3 8
class DroppedCard(Base):
    def test_p3_8_a_cuda_error_on_a_card_that_dropped_puts_it_in_error(self):
        door, port, eng, p1 = self.a_holds_b_waits(0.5)
        self.assertTrue(eng.wait_idle(10))
        time.sleep(0.5)                                       # (the watcher has seen A's first picture end)
        fake_run, dropped = agent.run, []

        def run(argv, home=None):
            if dropped and argv and argv[0] == "gpus":        # the eGPU dropped; ComfyUI is still up
                return {"gpus": [{"id": "gpu0", "state": "missing"}],
                        "assign": {"image": ["gpu0", "gpu1"], "llm": ["gpu1"]}}
            return fake_run(argv, home=home)
        agent.run = run                                       # (helpers.Env puts the real one back)
        dropped.append(1)
        bad = {"1": {"class_type": "FakeError", "inputs": {"message": "CUDA error: unspecified launch failure"}}}
        s, r, _, _ = req(door, "POST", "/api/prompt", token=self.A, body={"prompt": bad})
        self.assertEqual(s, 200, r)
        self.assertTrue(wait_for(lambda: r["prompt_id"] in eng.history, 10))
        self.assertTrue(wait_for(lambda: self.card(self.OWN)["state"] == "error", 8),
                        "every picture fails for the rest of the turn: " + str(self.card(self.OWN)["state"]))
        self.assertIsNotNone(self.owed(self.A), "A's time isn't owed")

    def test_p3_8_guard_a_workflows_own_error_reads_nothing(self):
        """GUARD: a picture failing for its own reasons doesn't read the cards."""
        door, port, eng, p1 = self.a_holds_b_waits(0.3)
        self.assertTrue(eng.wait_idle(10))
        gpus = self.fake.count("gpus")
        bad = {"1": {"class_type": "FakeError", "inputs": {"message": "Value not in list: ckpt_name"}}}
        s, r, _, _ = req(door, "POST", "/api/prompt", token=self.A, body={"prompt": bad})
        self.assertEqual(s, 200, r)
        self.assertTrue(wait_for(lambda: r["prompt_id"] in eng.history, 10))
        time.sleep(1.0)
        self.assertEqual(self.fake.count("gpus"), gpus)
        self.assertNotEqual(self.card(self.OWN)["state"], "error")


# ============================================================================ the client builder's note
class GetReadyOff(Base):
    def test_client_a_waiting_guests_start_with_get_ready_off_gets_409_and_no_ref(self):
        s, j, _, _ = req(self.P, "PUT", "/v1/share/settings", token=self.OWN, body={"get_ready": False})
        self.assertEqual(s, 200, j)
        s, a = self.start(self.A)
        self.assertEqual(s, 200, a)
        s, b = self.start(self.B)
        self.assertEqual(s, 409, b)
        self.assertEqual(b["sharing"]["state"], "waiting")
        self.assertNotIn(self.cb, self.app.holds.users(a["port"]), "a ref that lingers REF_TTL")


if __name__ == "__main__":
    unittest.main(verbosity=2)
