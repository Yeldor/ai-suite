"""Phase-2 core fixes, round 18 (host.py, with share.py): the real host server in-process, the FAKE agent and the
stdlib fake ComfyUI. Each test fails on the .bak18 copies:

  - TEST critic evening P3-8: a broken ComfyUI the owner's own window holds (the card "error", nothing adopts it)
    survives a restart of the host server: it is read back with the line, the host looks at the agent's engines once
    as it starts, and the card stays "error" while his window still holds that process - or is shared again at once
    when the process went while the host was down
  - critic saturday W1 / TEST core D1, end to end: a custom node with no kernel for the card ("no kernel image is
    available") failing twice never gives the guest's ComfyUI back

  D:\\ComfyUI_windows_portable\\python_embeded\\python.exe node\\tests\\test_phase2_core18_host.py [-v]

Minutes are shrunk (share.MINUTE = 0.2 s). Loopback only, throwaway homes; the agent is the fake one (no real
engine, GPU or card read); nothing real is started."""
from __future__ import annotations

import os
import sys
import time
import types
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

from helpers import host, req, wait_for  # noqa: E402
from test_phase2_core17_host import Base as C17Base  # noqa: E402

OWNER_PID = 434343
NO_KERNEL = {"1": {"class_type": "FakeError", "inputs": {
    "message": "CUDA error: no kernel image is available for execution on the device"}}}
LOOKED = "a broken ComfyUI the owner's window held came back with the line"


class Base(C17Base):
    def kept_by_his_window(self):
        """A's turn on the card, B waits; the owner's own ComfyUI window holds that ComfyUI; a blip (two card errors,
        the card there): the line gives it back, his window keeps it - the card reads "error"."""
        door, port, eng, p1 = self.a_holds_b_waits(0.5)
        self.assertTrue(eng.wait_idle(10))
        time.sleep(0.5)                                       # (the watcher has seen A's first picture end)
        pid0 = self.pid_of(port)
        self.owner_window(port, OWNER_PID)
        n_reads = self.fake.count("gpus")
        self.bad(door)
        self.assertTrue(wait_for(lambda: self.fake.count("gpus") > n_reads, 8), "the cards weren't read")
        time.sleep(0.4)
        self.bad(door)
        self.assertTrue(wait_for(lambda: self.card(self.OWN)["state"] == "error", 10))
        self.assertEqual(self.app.share.owner_kept_ports(), {port: pid0})
        return port, pid0

    def restarted(self):
        self.app.stop("test: the AI Suite closes")
        app2 = host.HostServer(self.env.st, "127.0.0.1", 0, discovery_port=None, turns=True)
        app2._mac = False
        app2.holds.fullscreen = lambda: False
        self.addCleanup(app2.stop, "test over")
        app2.start()
        return app2

    def own_card(self, app):
        return next(c for c in app.share.view("host", owner=True)["cards"] if c["id"] == "gpu0")


# ============================================================================ critic evening P3-8
class OwnerKeptAcrossARestart(Base):
    def test_p3_8_his_window_still_holds_it_after_the_restart(self):
        port, pid0 = self.kept_by_his_window()
        app2 = self.restarted()
        self.assertTrue(wait_for(lambda: LOOKED in self.env.log(), 5), "no look at the engines as it started")
        time.sleep(1.0)                                       # (the look has run: his window still holds it)
        n0 = self.fake.count("engine-start")
        self.assertEqual(app2.share.owner_kept_ports(), {port: pid0}, "the restart forgot his window's broken ComfyUI")
        c = self.own_card(app2)
        self.assertEqual(c["state"], "error")
        self.assertIn("close your own ComfyUI window", c["why"])
        app2.share.seen(self.ca)                              # (A's app checks in again)
        time.sleep(0.6)
        self.assertEqual(self.fake.count("engine-start"), n0, "a restored turn adopted the broken ComfyUI")
        self.assertEqual(self.pid_of(port), pid0)
        # he closes his window: the poke, the host's look - the process goes, the card is shared again
        self.fake.live.discard(OWNER_PID)
        app2.poked({})
        self.assertTrue(wait_for(lambda: app2.share.owner_kept_ports() == {}, 10))
        self.assertNotEqual(self.own_card(app2)["state"], "error")

    def test_p3_8_gone_while_the_host_was_down_the_card_is_shared_at_once(self):
        port, pid0 = self.kept_by_his_window()
        self.app.stop("test: the AI Suite closes")
        self.fake.live.discard(OWNER_PID)
        self.fake.kill(port)                                  # (he closed his window meanwhile: the process ended)
        app2 = host.HostServer(self.env.st, "127.0.0.1", 0, discovery_port=None, turns=True)
        app2._mac = False
        app2.holds.fullscreen = lambda: False
        self.addCleanup(app2.stop, "test over")
        app2.start()
        self.assertTrue(wait_for(lambda: LOOKED in self.env.log(), 5), "no look at the engines as it started")
        self.assertTrue(wait_for(lambda: app2.share.owner_kept_ports() == {}, 10), "no look cleared it")
        self.assertNotEqual(self.own_card(app2)["state"], "error")


class OwnerKeptAtStart(unittest.TestCase):
    """host.py's one look as it starts (_owner_kept_at_start), on stubs: no server, no agent."""

    def at_start(self, kept):
        pokes, logs = [], []
        me = types.SimpleNamespace(share=types.SimpleNamespace(owner_kept_ports=lambda: dict(kept)),
                                   poked=pokes.append, state=types.SimpleNamespace(log=logs.append))
        host.HostServer._owner_kept_at_start(me)
        return pokes, logs

    def test_p3_8_one_look_when_one_came_back(self):
        pokes, logs = self.at_start({9001: 111})
        self.assertEqual(pokes, [{}])
        self.assertTrue(any(LOOKED in x for x in logs))

    def test_p3_8_none_no_look(self):
        self.assertEqual(self.at_start({}), ([], []))


# ============================================================================ critic saturday W1 / TEST core D1
class NoKernelImage(Base):
    def test_w1_a_custom_node_with_no_kernel_for_the_card_keeps_the_guests_comfyui(self):
        door, port, eng, p1 = self.a_holds_b_waits(0.5)
        self.assertTrue(eng.wait_idle(10))
        time.sleep(0.5)
        pid0 = self.pid_of(port)
        t = self.app.share.cards["gpu0"].turn
        n_reads = self.fake.count("gpus")
        s, r, _, _ = req(door, "POST", "/api/prompt", token=self.A, body={"prompt": NO_KERNEL})
        self.assertEqual(s, 200, r)
        self.assertTrue(wait_for(lambda: self.fake.count("gpus") > n_reads, 8), "the cards weren't read")
        time.sleep(0.4)
        s, r, _, _ = req(door, "POST", "/api/prompt", token=self.A, body={"prompt": NO_KERNEL})
        self.assertEqual(s, 200, r)
        time.sleep(2.0)                                       # (a give-back would have come by now)
        self.assertEqual(self.pid_of(port), pid0, "a node's own CUDA error restarted the guest's ComfyUI")
        self.assertIn(port, self.fake.running("comfy"))
        self.assertIs(self.app.share.cards["gpu0"].turn, t)
        self.assertFalse(t.restarting)
        self.assertNotIn("kept failing with a card error", self.env.log())


if __name__ == "__main__":
    unittest.main(verbosity=2)
