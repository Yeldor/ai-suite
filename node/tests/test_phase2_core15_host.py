"""Phase-2 core fixes, round 15 (host.py, with share.py): the real host server in-process, the FAKE agent and
the stdlib fake ComfyUI. One test per host-side fix; each fails on the .bak15 copies:

  - TEST critic P2-1: after an eGPU drop the ComfyUI that lost its card is given back (its pictures saved
    first), and after Check again the turn gets a fresh one
  - TEST core N1 (= critic P3 8's engine-stop --all): the admin page's Stop (--port, --all) of a card's first
    engine this session, still starting for someone's turn, holds the card for the owner - its card found in
    the agent's port map
  - TEST critic P3 7: someone "Who can use my cards" keeps out gets every request refused at the door without
    renewing their hold on the engine, and the switch cuts their open sockets to it
  - TEST client D2 (the core's way): Give it back looks at the agent's engines first, so an engine that went
    away under the hold isn't offered as running

  D:\\ComfyUI_windows_portable\\python_embeded\\python.exe node\\tests\\test_phase2_core15_host.py [-v]

Minutes are shrunk (share.MINUTE = 0.2 s). Loopback only, throwaway homes; the agent is the fake one (no real
engine, GPU or card read); nothing real is started."""
from __future__ import annotations

import os
import sys
import threading
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

from helpers import req, wait_for  # noqa: E402
from test_phase2_core14_host import Base as C14Base  # noqa: E402

import agent  # noqa: E402


class Base(C14Base):
    def pid_of(self, port):
        with self.fake.lock:
            rec = self.fake.engines.get(port)
            return rec["pid"] if rec else None

    def dropped_agent(self):
        """agent.run with a switch: while `drop` holds 1, the cards read says gpu0 went missing (the eGPU
        dropped; ComfyUI is still up). (helpers.Env puts the real fake back.)"""
        fake_run, drop = agent.run, []

        def run(argv, home=None):
            if drop and argv and argv[0] == "gpus":
                return {"gpus": [{"id": "gpu0", "state": "missing"}],
                        "assign": {"image": ["gpu0", "gpu1"], "llm": ["gpu1"]}}
            return fake_run(argv, home=home)
        agent.run = run
        return drop


# ============================================================================ critic P2-1
class DroppedCardFreshEngine(Base):
    def test_p2_1_the_old_comfyui_never_gets_the_next_turn(self):
        door, port, eng, p1 = self.a_holds_b_waits(0.5)
        self.assertTrue(eng.wait_idle(10))
        time.sleep(0.5)                                       # (the watcher has seen A's first picture end)
        pid0 = self.pid_of(port)
        drop = self.dropped_agent()
        drop.append(1)
        bad = {"1": {"class_type": "FakeError", "inputs": {"message": "CUDA error: unspecified launch failure"}}}
        s, r, _, _ = req(door, "POST", "/api/prompt", token=self.A, body={"prompt": bad})
        self.assertEqual(s, 200, r)
        self.assertTrue(wait_for(lambda: self.card(self.OWN)["state"] == "error", 8))
        self.assertIsNotNone(self.owed(self.A), "A's time isn't owed")
        self.assertTrue(wait_for(lambda: not self.fake.running("comfy"), 8),
                        "the ComfyUI that lost its card is kept (for the next turn, or a keep-warm)")
        self.assertTrue(wait_for(lambda: self.app.proxies.kept_port("gpu0") == door, 5),
                        "the door wasn't kept for the line")
        self.assertIsNone(self.app.share.cards["gpu0"].port)
        drop.clear()                                          # the eGPU is back
        n0 = self.fake.count("engine-start")
        s, j, _, _ = req(self.P, "POST", "/v1/share/check-again", token=self.A, body={"card": "gpu0"})
        self.assertEqual(s, 200, j)
        self.assertTrue(wait_for(lambda: self.fake.count("engine-start") > n0 and self.fake.running("comfy"), 10),
                        "Check again didn't start a fresh ComfyUI for A's turn")
        new = self.fake.running("comfy")[0]
        self.assertNotEqual(self.pid_of(new), pid0)
        self.assertEqual(self.holder(), self.ca)


# ============================================================================ TEST core N1 / critic P3 8
class StopTheSessionsFirstEngine(Base):
    def stop_while_the_first_start_runs(self, *how):
        self.stop_kills_the_start()
        self.fake.start_sleep = 2.0                           # (a cold ComfyUI start: the session's first on gpu0)
        c = self.app.share.cards.get("gpu0")
        self.assertTrue(c is None or (c.port is None and c.last_port is None))
        got = {}
        th = threading.Thread(target=lambda: got.update(r=self.start(self.A)), daemon=True)
        th.start()
        self.assertTrue(wait_for(lambda: self.fake.ports.get("comfy|gpu0"), 5))
        time.sleep(0.3)
        port = self.fake.ports["comfy|gpu0"]
        args = [a.replace("PORT", str(port)) for a in how]
        s, r = self.env.agent(self.OWN, "engine-stop", *args)            # the admin page's Engines-tab Stop
        self.assertEqual(s, 200, r)
        self.assertIn(port, r.get("stopped") or [])
        self.assertTrue(wait_for(lambda: self.hold() == "use_now", 5),
                        "the owner's Stop of the card's first engine isn't his: A's turn goes on")
        th.join(20)
        time.sleep(1.0)
        self.assertEqual(self.fake.running("comfy"), [], "ComfyUI is back against the owner's Stop")
        self.assertEqual(self.card(self.OWN)["state"], "owner")
        self.assertIsNotNone(self.owed(self.A), "A's turn wasn't owed")

    def test_n1_stop_by_port(self):
        self.stop_while_the_first_start_runs("--port", "PORT")

    def test_p3_8_stop_all(self):
        self.stop_while_the_first_start_runs("--all")

    def test_p3_8_the_suites_stop_poke_on_the_chat_card(self):
        """The RTX 4050 also runs chat, so the line can't tell a Stop poke naming only its device from Bootleg
        Claude's chat engine: the poke's own look at the agent's port map can ("comfy|gpu1")."""
        self.stop_kills_the_start()
        self.fake.start_sleep = 2.0
        got = {}
        th = threading.Thread(target=lambda: got.update(r=self.start(self.A, "gpu1")), daemon=True)
        th.start()
        self.assertTrue(wait_for(lambda: self.fake.ports.get("comfy|gpu1"), 5))
        time.sleep(0.3)
        port = self.fake.ports["comfy|gpu1"]
        self.assertEqual(self.fake(["engine-stop", "--port", str(port)])["stopped"], [port])   # the Suite's Stop
        s, j, _, _ = req(self.P, "POST", "/v1/share/poke", token=self.OWN,
                         body={"port": port, "device": "gpu1", "change": "stopped"})          # ... and its poke
        self.assertEqual(s, 200, j)
        hold = lambda: (self.app.share.cards["gpu1"].hold or {}).get("kind")             # noqa: E731
        self.assertTrue(wait_for(lambda: hold() == "use_now", 5), "the Suite's Stop on the 4050 was undone")
        th.join(20)
        time.sleep(1.0)
        self.assertEqual(self.fake.running("comfy"), [])
        self.assertIsNone(self.app.share.cards["gpu1"].turn)


# ============================================================================ critic P3 7
class KeptOutAtTheDoor(Base):
    def kept_b(self):
        door, port, eng, p1 = self.a_holds_b_waits(0.3)      # B waits, with get_ready its start adopted the engine
        self.assertTrue(eng.wait_idle(10))
        return door, port

    def test_p3_7_a_kept_persons_look_is_refused_and_doesnt_hold_the_engine(self):
        door, port = self.kept_b()
        s, j, _, _ = req(self.P, "PUT", "/v1/share/settings", token=self.OWN, body={"access": "vip_only"})
        self.assertEqual(s, 200, j)
        time.sleep(0.3)
        before = (self.app.holds.get(port) or {}).get("refs", {}).get(self.cb)
        time.sleep(0.1)
        for method, path in (("GET", "/api/queue"), ("GET", "/api/object_info"), ("POST", "/api/interrupt")):
            s, j, _, _ = req(door, method, path, token=self.B, body={} if method == "POST" else None)
            self.assertEqual(s, 409, (path, s, j))
            self.assertIn("only with its VIPs", str(j))
        after = (self.app.holds.get(port) or {}).get("refs", {}).get(self.cb)
        self.assertEqual(after, before, "a kept person's requests keep renewing their hold on the engine")
        s, j, _, _ = req(door, "GET", "/api/queue", token=self.A)                 # GUARD: the holder's still go
        self.assertEqual(s, 200, j)

    def test_p3_7_the_switch_cuts_their_open_socket(self):
        door, port = self.kept_b()
        self.ws(door, self.B, cid="wb")
        self.assertTrue(wait_for(lambda: (self.app.holds.get(port) or {}).get("conns", {}).get(self.cb), 5))
        s, j, _, _ = req(self.P, "PUT", "/v1/share/settings", token=self.OWN, body={"access": "nobody"})
        self.assertEqual(s, 200, j)
        self.assertTrue(wait_for(lambda: not (self.app.holds.get(port) or {}).get("conns", {}).get(self.cb), 5),
                        "the kept person's open socket keeps the engine up")
        self.assertTrue((self.app.holds.get(port) or {}).get("conns", {}).get(self.ca),
                        "the holder's own socket was cut")


# ============================================================================ client D2 (the core's way)
class GiveBackLooksFirst(Base):
    def test_d2_an_engine_gone_under_the_hold_isnt_offered_as_running(self):
        door, port, eng, p1 = self.a_holds_b_waits(0.3)
        self.assertTrue(eng.wait_idle(10))
        s, j = self.owner({"card": "gpu0", "action": "use_now", "how": "now"})     # (keeps its engine up ...)
        self.assertEqual(s, 200, j)
        self.assertTrue(wait_for(lambda: self.holder() is None, 5))
        self.fake.kill(port)                                  # ... which then goes away unseen
        time.sleep(0.5)
        self.assertEqual(self.app.share.cards["gpu0"].port, port)   # (the line still takes it to be up)
        self.fake.start_sleep = 3.0
        s, j = self.owner({"card": "gpu0", "action": "give_back"})
        self.assertEqual(s, 200, j)
        c = self.card(self.A)
        self.assertEqual((c["holder"] or {}).get("you"), True)
        self.assertFalse(c["engine"]["running"], "the first ready view says running for an engine that's gone")
        self.assertTrue(c["holder"]["starting"], "the turn's engine isn't being started")
        self.assertTrue(wait_for(lambda: self.fake.running("comfy"), 10))

    def test_d2_guard_no_look_when_no_held_card_has_an_engine(self):
        """GUARD: Give it back on a card the owner holds with no engine: no extra look at the engines."""
        s, j = self.owner({"card": "gpu1", "action": "use_now", "how": "now"})
        self.assertEqual(s, 200, j)
        n0 = self.fake.count("engines")
        s, j = self.owner({"card": "gpu1", "action": "give_back"})
        self.assertEqual(s, 200, j)
        self.assertEqual(self.fake.count("engines"), n0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
