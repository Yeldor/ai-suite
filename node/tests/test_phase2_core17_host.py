"""Phase-2 core fixes, round 17 (host.py, with share.py): the real host server in-process, the FAKE agent and the
stdlib fake ComfyUI. One test per host-side fix; each fails on the .bak17 copies:

  - TEST critic saturday S2: a guest's request at a ComfyUI that has just crashed (its door not closed yet) gets the
    JSON 503 "isn't running right now" (aihost_not_now for a picture), never the 502 "Start it again from the AI
    Suite" page
  - TEST pages, "not page defects": after a restart, a card whose line came back has its door open at once (kept for
    the line, no engine started): the waiting tabs reach /__aihost/state and read who the card is held for
  - TEST critic evening P3-3: a blip while the owner's own ComfyUI window holds that ComfyUI: the turn ends with its
    time owed and nothing adopts the broken process (the card reads "error" for him, with why); once he closes the
    window the process is stopped and the next turn gets a fresh one, his "close that window" notice withdrawn

  D:\\ComfyUI_windows_portable\\python_embeded\\python.exe node\\tests\\test_phase2_core17_host.py [-v]

Minutes are shrunk (share.MINUTE = 0.2 s). Loopback only, throwaway homes; the agent is the fake one (no real
engine, GPU or card read); nothing real is started."""
from __future__ import annotations

import os
import sys
import threading
import time
import types
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

from helpers import host, prompt, req, wait_for  # noqa: E402
from test_phase2_core11_host import WAIT  # noqa: E402
from test_phase2_core16_host import CUDA_BAD, Base as C16Base  # noqa: E402

import agent  # noqa: E402

OWNER_PID = 424242


class Base(C16Base):
    def bad(self, door):
        s, r, _, _ = req(door, "POST", "/api/prompt", token=self.A, body={"prompt": CUDA_BAD})
        self.assertEqual(s, 200, r)
        return r["prompt_id"]


# ============================================================================ critic saturday S2
class CrashedEngineAtTheDoor(Base):
    def holder_with_a_dead_engine(self):
        s, a = self.start(self.A)
        self.assertEqual(s, 200, a)
        door, port = a["proxy_port"], a["port"]
        self.ws(door, self.A)                                 # A's turn has started
        self.assertEqual(self.holder(), self.ca)
        self.fake.kill(port)                                  # ComfyUI crashed; nobody has noticed yet
        return door

    def test_s2_a_picture_gets_the_json_503(self):
        door = self.holder_with_a_dead_engine()
        s, j, raw, _ = req(door, "POST", "/api/prompt", token=self.A, body={"prompt": prompt(0.1)})
        self.assertEqual(s, 503, raw[:300])
        self.assertEqual((j["error"]["type"], j["error"]["message"]), ("aihost_not_now", host.MSG_CARD_ENGINE_DOWN))

    def test_s2_a_read_gets_the_json_503(self):
        door = self.holder_with_a_dead_engine()
        s, j, raw, _ = req(door, "GET", "/api/queue", token=self.A)
        self.assertEqual((s, j), (503, {"error": host.MSG_CARD_ENGINE_DOWN}), raw[:300])


# ============================================================================ pages: the door after a restart
class RestoredDoorOpensAtOnce(Base):
    def test_pages_a_restored_lines_door_is_open_before_any_engine(self):
        door, port, eng, p1 = self.a_holds_b_waits(0.3)       # Sara holds the card, Sam waits
        self.assertTrue(eng.wait_idle(10))
        self.app.stop("test: the AI Suite closes")
        self.assertEqual(self.fake.running("comfy"), [])
        app2 = host.HostServer(self.env.st, "127.0.0.1", 0, discovery_port=None, turns=True)
        app2._mac = False
        app2.holds.fullscreen = lambda: False
        try:
            app2.start()
            s, j, _, _ = req(door, "GET", "/__aihost/state?since=0&wait=0", token=self.B)
            self.assertEqual(s, 200, j)
            c = next(x for x in j["cards"] if x["id"] == "gpu0")
            self.assertEqual((c["state"], c["holder"]["restored"], c["holder"]["name"]), ("ready", True, "Sara"))
            self.assertEqual([(e["you"], e["position"]) for e in c["line"]], [(True, 1)])
            s, _, raw, _ = req(door, "GET", "/", token=self.B)
            self.assertEqual((s, raw), (200, WAIT))
            self.assertEqual(self.fake.running("comfy"), [], "an engine was started just to open the door")
            self.assertEqual(app2.proxies.kept_port("gpu0"), door)
        finally:
            app2.stop("test over")


# ============================================================================ critic evening P3-3
class OwnersWindowOnABlip(Base):
    def test_p3_3_his_window_on_a_blipped_comfyui_holds_the_line_until_it_goes(self):
        door, port, eng, p1 = self.a_holds_b_waits(0.5)
        self.assertTrue(eng.wait_idle(10))
        time.sleep(0.5)                                       # (the watcher has seen A's first picture end)
        pid0 = self.pid_of(port)
        self.owner_window(port, OWNER_PID)
        n_reads = self.fake.count("gpus")
        self.bad(door)
        self.assertTrue(wait_for(lambda: self.fake.count("gpus") > n_reads, 8), "the cards weren't read")
        time.sleep(0.4)
        n0 = self.fake.count("engine-start")
        self.bad(door)                                        # again, the card there: a broken ComfyUI
        self.assertTrue(wait_for(lambda: self.owner_notes("offline_window"), 10))
        self.assertTrue(wait_for(lambda: self.card(self.OWN)["state"] == "error", 10),
                        "the card doesn't read 'error' while his window holds its broken ComfyUI: "
                        + str(self.card(self.OWN)["state"]))
        time.sleep(1.0)
        self.assertEqual(self.fake.count("engine-start"), n0, "the line adopted the broken ComfyUI his window holds")
        self.assertIsNotNone(self.owed(self.A), "A's time isn't owed")
        self.assertIn("close your own ComfyUI window", self.card(self.OWN)["why"])
        self.assertEqual(self.pid_of(port), pid0, "(his window keeps it: the agent didn't stop it)")
        # he closes his window: the agent's poke, the host's look - the broken process goes, A gets a fresh one
        self.fake.live.discard(OWNER_PID)
        s, j, _, _ = req(self.P, "POST", "/v1/share/poke", token=self.OWN,
                         body={"port": port, "device": "gpu0", "change": "released"})
        self.assertEqual(s, 200, j)
        self.assertTrue(wait_for(lambda: self.fake.running("comfy")
                                 and self.pid_of(self.fake.running("comfy")[0]) != pid0, 15),
                        "no fresh ComfyUI after his window closed")
        self.assertTrue(wait_for(lambda: self.owner_notes("offline_window") == [], 5),
                        "'close that window' is still shown after he closed it")
        self.assertEqual(self.holder(), self.ca)
        self.assertNotEqual(self.card(self.OWN)["state"], "error")


class OwnerKeptLook(unittest.TestCase):
    """host.py's look at the agent's engines for the broken processes the owner's windows held (_owner_kept_look), on
    stubs: no server, no agent."""

    def look(self, rows, kept=None):
        gone, calls = [], []
        me = types.SimpleNamespace(
            share=types.SimpleNamespace(owner_kept_ports=lambda: dict(kept or {9001: 111}), owner_kept_gone=gone.append),
            stop_requested=threading.Event(), _held_by_others=host.HostServer._held_by_others,
            state=types.SimpleNamespace(home=None, log=lambda s: None),
            proxies=types.SimpleNamespace(close=lambda p: None), holds=types.SimpleNamespace(forget=lambda p: None),
            _forget_chat=lambda p: None)
        fake_run = agent.run
        agent.run = lambda argv, home=None: calls.append(list(argv)) or {"ok": True, "stopped": [int(argv[-1])]}
        try:
            host.HostServer._owner_kept_look(me, rows)
        finally:
            agent.run = fake_run
        return gone, calls

    def row(self, pid, users):
        return {"port": 9001, "pid": pid, "kind": "comfy", "alive": True, "stopping": False, "users": users}

    def test_p3_3_his_window_still_on_it_keeps_it(self):
        self.assertEqual(self.look([self.row(111, [{"role": "owner", "live": True}])]), ([], []))

    def test_p3_3_only_a_keep_warm_left_it_is_stopped_and_the_card_shared_again(self):
        gone, calls = self.look([self.row(111, [{"role": "owner", "live": False}])])
        self.assertEqual((gone, calls), ([9001], [["engine-stop", "--port", "9001"]]))

    def test_p3_3_another_process_on_that_port_means_the_broken_one_went(self):
        gone, calls = self.look([self.row(222, [{"role": "owner", "live": True}])])
        self.assertEqual((gone, calls), ([9001], []))

    def test_p3_3_no_such_engine_any_more(self):
        self.assertEqual(self.look([]), ([9001], []))


if __name__ == "__main__":
    unittest.main(verbosity=2)
