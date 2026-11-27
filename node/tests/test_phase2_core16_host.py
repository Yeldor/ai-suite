"""Phase-2 core fixes, round 16 (host.py, with share.py): the real host server in-process, the FAKE agent and the
stdlib fake ComfyUI. One test per host-side fix; each fails on the .bak16 copies:

  - TEST critic evening P3-E: a card gone offline while the owner's own ComfyUI window holds its engine - the agent
    keeps that process after the line gives it back -: the owner is told to close the window
  - TEST critic evening P3-F: pictures failing with a CUDA error twice while the card reads present (an eGPU blip
    that was back before the read): the turn gets a fresh ComfyUI, the same turn going on
  - TEST core 3: under Gaming, with the owner's own ComfyUI up, a waiting guest's request is refused at the door
    (409) and doesn't renew their hold on his engine
  - TEST leftovers info 3: _image_port_devices leaves out a port that isn't a number

  D:\\ComfyUI_windows_portable\\python_embeded\\python.exe node\\tests\\test_phase2_core16_host.py [-v]

Minutes are shrunk (share.MINUTE = 0.2 s). Loopback only, throwaway homes; the agent is the fake one (no real
engine, GPU or card read); nothing real is started."""
from __future__ import annotations

import os
import shutil
import sys
import tempfile
import time
import types
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

from helpers import req, wait_for  # noqa: E402
from test_phase2_core15_host import Base as C15Base  # noqa: E402

import agent  # noqa: E402
import host  # noqa: E402

CUDA_BAD = {"1": {"class_type": "FakeError", "inputs": {"message": "CUDA error: unspecified launch failure"}}}


class Base(C15Base):
    def owner_window(self, port, pid=424242):
        """The owner's own ComfyUI window (a Suite lease of a live program) on that engine."""
        self.fake.live.add(pid)
        with self.fake.lock:
            self.fake.engines[port]["leases"]["L-owner"] = {"holder": "proc", "pid": pid, "role": "owner",
                                                            "by": "suite", "label": "ComfyUI", "since": time.time()}

    def owner_notes(self, kind):
        return [n for n in self.state(self.OWN)["notices"] if n["kind"] == kind]

    def turn(self):
        return self.app.share.cards["gpu0"].turn


# ============================================================================ critic evening P3-E
class OwnersWindowOnTheLostEngine(Base):
    TEXT = ("The RTX 5070 Ti went offline while your own ComfyUI window had it open. Close that window so the next "
            "turn starts a fresh ComfyUI.")

    def test_p3_e_the_owner_is_told_to_close_his_window(self):
        door, port, eng, p1 = self.a_holds_b_waits(0.5)
        self.assertTrue(eng.wait_idle(10))
        time.sleep(0.5)
        self.owner_window(port)
        drop = self.dropped_agent()
        drop.append(1)
        s, r, _, _ = req(door, "POST", "/api/prompt", token=self.A, body={"prompt": CUDA_BAD})
        self.assertEqual(s, 200, r)
        self.assertTrue(wait_for(lambda: self.card(self.OWN)["state"] == "error", 8))
        self.assertTrue(wait_for(lambda: self.owner_notes("offline_window"), 10),
                        "the owner wasn't told his window keeps the ComfyUI that lost its card")
        n = self.owner_notes("offline_window")
        self.assertEqual(n[0]["text"].replace("RTX 5070 Ti", self.card(self.OWN)["name"]),
                         self.TEXT.replace("RTX 5070 Ti", self.card(self.OWN)["name"]))
        self.assertIn(port, self.fake.running("comfy"), "(his window keeps it: the agent didn't stop it)")
        self.assertIn("its card went offline", self.env.log())

    def test_p3_e_guard_no_window_no_notice(self):
        """GUARD: nothing of his holds it: the agent stops it, nobody is told anything more."""
        door, port, eng, p1 = self.a_holds_b_waits(0.5)
        self.assertTrue(eng.wait_idle(10))
        time.sleep(0.5)
        drop = self.dropped_agent()
        drop.append(1)
        req(door, "POST", "/api/prompt", token=self.A, body={"prompt": CUDA_BAD})
        self.assertTrue(wait_for(lambda: not self.fake.running("comfy"), 10))
        time.sleep(0.5)
        self.assertEqual(self.owner_notes("offline_window"), [])


# ============================================================================ critic evening P3-F
class BlipFreshEngine(Base):
    def test_p3_f_two_card_errors_with_the_card_there_give_the_turn_a_fresh_comfyui(self):
        door, port, eng, p1 = self.a_holds_b_waits(0.5)
        self.assertTrue(eng.wait_idle(10))
        time.sleep(0.5)                                       # (the watcher has seen A's first picture end)
        pid0 = self.pid_of(port)
        t = self.turn()
        started = t.started
        n_reads = self.fake.count("gpus")
        s, r, _, _ = req(door, "POST", "/api/prompt", token=self.A, body={"prompt": CUDA_BAD})
        self.assertEqual(s, 200, r)
        self.assertTrue(wait_for(lambda: self.fake.count("gpus") > n_reads, 8), "the cards weren't read")
        time.sleep(0.5)
        self.assertEqual(self.pid_of(port), pid0, "one failure, the card there: nothing given back yet")
        n0 = self.fake.count("engine-start")
        s, r, _, _ = req(door, "POST", "/api/prompt", token=self.A, body={"prompt": CUDA_BAD})
        self.assertEqual(s, 200, r)
        self.assertTrue(wait_for(lambda: self.fake.count("engine-start") > n0 and self.fake.running("comfy")
                                 and self.pid_of(self.fake.running("comfy")[0]) != pid0, 15),
                        "the turn kept the ComfyUI whose pictures all fail")
        self.assertTrue(wait_for(lambda: self.turn() is t and not t.restarting, 10))
        self.assertEqual((self.holder(), t.started), (self.ca, started), "not the same turn going on")
        self.assertIsNone(self.app.share.cards["gpu0"].error)
        self.assertIn("kept failing with a card error", self.env.log())


# ============================================================================ TEST core 3
class KeptUnderGaming(Base):
    def test_core3_a_waiting_guests_look_at_his_own_comfyui_is_refused_and_holds_nothing(self):
        door, port, eng, p1 = self.a_holds_b_waits(0.3)      # (B, waiting, adopted the engine to get ready)
        self.assertTrue(eng.wait_idle(10))
        s, j = self.owner({"card": "gpu0", "action": "gaming"})
        self.assertEqual(s, 200, j)
        self.assertTrue(wait_for(lambda: not self.fake.running("comfy"), 10))
        s, r = self.env.agent(self.OWN, "engine-start", "--device", "gpu0")      # his own ComfyUI, while gaming
        self.assertEqual(s, 200, r)
        self.assertTrue(r.get("ok"), r)
        port2 = r["port"]
        self.assertTrue(wait_for(lambda: self.app.share.cards["gpu0"].port == port2, 5))
        door2 = self.app.share.cards["gpu0"].proxy_port or door
        for method, path in (("GET", "/api/queue"), ("GET", "/api/object_info")):
            s, j, _, _ = req(door2, method, path, token=self.B)
            self.assertEqual(s, 409, (path, s, j))
        refs = (self.app.holds.get(port2) or {}).get("refs", {})
        self.assertNotIn(self.cb, refs, "a waiting guest's look holds the owner's own ComfyUI")
        time.sleep(1.0)
        self.assertIn(port2, self.fake.running("comfy"))


# ============================================================================ TEST leftovers info 3
class PortMap(unittest.TestCase):
    def test_info3_a_port_that_isnt_a_number_is_left_out(self):
        home = tempfile.mkdtemp(prefix="aihost_c16_")
        self.addCleanup(shutil.rmtree, home, True)
        fake_run = agent.run
        agent.run = lambda argv, home=None: {"engines": [], "ports": {"comfy|gpu0": "x", "comfy|gpu1": 9002,
                                                                      "comfy|gpu2": None, "ollama|gpu1": 11434}}
        try:
            me = types.SimpleNamespace(state=types.SimpleNamespace(home=home, log=lambda s: None))
            self.assertEqual(host.HostServer._image_port_devices(me), {9002: "gpu1"})
        finally:
            agent.run = fake_run


if __name__ == "__main__":
    unittest.main(verbosity=2)
