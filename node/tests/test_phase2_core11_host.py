"""Phase-2 core fixes, round 11 (host.py, with share.py): the real host server in-process, the FAKE agent
and the stdlib fake ComfyUI. One test per host-side fix; each fails on the .bak11 copies (tests marked
GUARD pass on both):

  - TEST core D1: a guest's "//prompt" (//queue, //interrupt, //free) went past the line - refused now
  - TEST core D5: the holder's own waiting pictures count against jobs_per_person
  - TEST core note b: a door whose card the line doesn't know lets nothing through
  - TEST ui-seam 1: Leave and the owner's Remove aren't undone by the next request from the page
  - TEST ui-seam 2: Gaming keeps the card's door open for its line (waiting page, /__aihost/*), the
    door leads to the engine again when it restarts, and closes once the line is empty
  - Card.error: the holder's engine-start failing twice puts the card in "error"; Check again clears it
  - TEST leftovers D2(c): stop() leaves host.json alone when the pid on disk is another server's

  D:\\ComfyUI_windows_portable\\python_embeded\\python.exe node\\tests\\test_phase2_core11_host.py [-v]

Minutes are shrunk (share.MINUTE = 0.2 s). Loopback only, throwaway homes; nothing real is started."""
from __future__ import annotations

import json
import os
import shutil
import socket
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

from helpers import Env, WSClient, host, prompt, raw_exchange, req, wait_for  # noqa: E402
from test_phase2_host import FAST, Base as P2Base  # noqa: E402

import agent  # noqa: E402

MARK = 0.1234                      # a FakeWait length that marks a guest's test pictures
WAIT = b"<!doctype html><title>wait stub</title><meta name=\"aihost-waiting\">"


class Base(P2Base):
    SETTINGS = dict(FAST, turn_minutes=60)                     # (60 min = 12 s)

    def setUp(self):
        super().setUp()
        self.ui = tempfile.mkdtemp(prefix="aihost_c11_ui_")
        self.saved_ui = host.UI_DIR
        with open(os.path.join(self.ui, "overlay.js"), "w", encoding="utf-8") as f:
            f.write("/* overlay stub */")
        with open(os.path.join(self.ui, "waiting.html"), "wb") as f:
            f.write(WAIT)
        host.UI_DIR = self.ui

    def tearDown(self):
        host.UI_DIR = self.saved_ui
        super().tearDown()
        shutil.rmtree(self.ui, ignore_errors=True)

    def marked(self, eng):
        out = []
        for b in eng.submits():
            try:
                if b and b["prompt"]["1"]["inputs"]["seconds"] == MARK:
                    out.append(b)
            except (KeyError, TypeError):
                pass
        return out

    def in_line(self, cid):
        return self.app.share._ticket_of(cid, "gpu0") is not None

    def a_holds_b_waits(self, seconds=4.0):
        s, a = self.start(self.A)
        self.assertEqual(s, 200, a)
        door, port = a["proxy_port"], a["port"]
        eng = self.fake.server(port)
        self.ws(door, self.A)
        p1 = self.submit(door, self.A, seconds)
        self.assertTrue(eng.wait_running(p1["prompt_id"]))
        s, b = self.start(self.B)
        # (round 14: with get_ready off a waiting guest's engine-start is the 409 "sharing" - in line, no use
        # of the engine; with it on, the 200 adoption to look and save pictures)
        want = 200 if self.app.share.setting("get_ready") else 409
        self.assertEqual((s, b["sharing"]["state"]), (want, "waiting"), b)
        return door, port, eng, p1["prompt_id"]


# ============================================================================ D1
class EnginePath(unittest.TestCase):
    def test_d1_raw_path_is_judged(self):
        self.assertEqual(host._engine_path("//prompt"), "/prompt")
        self.assertEqual(host._engine_path("//api/prompt?x=1"), "/prompt")
        self.assertEqual(host._engine_path("/api/prompt#top"), "/prompt")

    def test_d1_guard_other_forms(self):
        """GUARD: forms judged right before stay right."""
        self.assertEqual(host._engine_path("http://h:1/api/prompt"), "/prompt")
        self.assertEqual(host._engine_path("/api/%2570rompt"), "/prompt")
        self.assertEqual(host._engine_path("/x/../queue/"), "/queue")


class DoubleSlash(Base):
    def test_d1_double_slash_targets_never_pass_the_line(self):
        door, port, eng, pa = self.a_holds_b_waits(4.0)
        pa2 = self.submit(door, self.A, 0.2)["prompt_id"]
        for tgt, body in (("//prompt", {"prompt": prompt(MARK)}), ("//api/prompt", {"prompt": prompt(MARK)}),
                          ("//queue", {"clear": True}), ("//interrupt", {}), ("//free", {"unload_models": True}),
                          ("//api/interrupt", {"prompt_id": pa})):
            data = json.dumps(body).encode()
            out = raw_exchange(door, (f"POST {tgt} HTTP/1.1\r\nHost: 127.0.0.1:{door}\r\nAuthorization: Bearer "
                                      f"{self.B}\r\nContent-Type: application/json\r\nContent-Length: {len(data)}"
                                      "\r\n\r\n").encode() + data, 10)
            self.assertTrue(out.startswith(b"HTTP/1.1 400 "), (tgt, out[:160]))
        time.sleep(0.3)
        self.assertEqual(self.marked(eng), [], "a waiting guest's picture reached the engine")
        q = eng.queue_view()
        self.assertEqual([i[1] for i in q["queue_running"]], [pa], "the holder's running picture was stopped")
        self.assertIn(pa2, [i[1] for i in q["queue_pending"]], "the holder's waiting picture was removed")
        self.assertNotIn("unload_models", eng.flags)


# ============================================================================ D5 / note b
class Limits(Base):
    def test_d5_holder_waiting_pictures_count_against_jobs_per_person(self):
        s, j, _, _ = req(self.P, "PUT", "/v1/share/settings", token=self.OWN, body={"jobs_per_person": 3})
        self.assertEqual(s, 200, j)
        s, a = self.start(self.A)
        door, port = a["proxy_port"], a["port"]
        eng = self.fake.server(port)
        self.ws(door, self.A)
        p1 = self.submit(door, self.A, 3.0)
        self.assertTrue(eng.wait_running(p1["prompt_id"]))
        answers = [req(door, "POST", "/api/prompt", token=self.A, body={"prompt": prompt(0.2)})[:2] for _ in range(5)]
        self.assertEqual([s for s, _ in answers], [200, 200, 200, 400, 400], answers)
        err = answers[3][1]["error"]
        self.assertEqual(err["type"], "aihost_too_many")
        self.assertIn("3 pictures waiting", err["message"])
        self.assertNotRegex(err["message"].lower(), r"busy|try again in a moment")

    def test_note_b_door_whose_card_is_unknown_lets_nothing_through(self):
        s, a = self.start(self.A)
        door, port = a["proxy_port"], a["port"]
        eng = self.fake.server(port)
        p = self.app.proxies.get(port)
        p.card_id = None
        self.app.share.engine_down(port)           # (the line doesn't know this engine's card)
        C = self.env.pair("Lina", "10.0.0.13")
        s, r, _, _ = req(door, "POST", "/api/prompt", token=C, body={"prompt": prompt(MARK)})
        self.assertNotEqual(s, 200, r)
        s, _, raw, _ = req(door, "GET", "/", token=C)
        self.assertEqual((s, raw), (200, WAIT))
        time.sleep(0.3)
        self.assertEqual(self.marked(eng), [])


# ============================================================================ ui-seam 1
class LeaveSticks(Base):
    def act(self, door, tok, action):
        s, j, _, _ = req(door, "POST", "/__aihost/act", token=tok, body={"action": action}, headers={"X-AIHost": "1"})
        self.assertEqual(s, 200, j)
        return j

    def test_ui1_leave_and_remove_arent_undone_by_the_page(self):
        door, port, eng, pa = self.a_holds_b_waits(3.0)
        self.assertTrue(self.in_line(self.cb))
        self.assertTrue(self.act(door, self.B, "leave")["ok"])
        s, _, _, _ = req(door, "GET", "/api/object_info", token=self.B)
        self.assertEqual(s, 200, "a look is still fine")
        self.assertFalse(self.in_line(self.cb), "fetch('/object_info') put B back in line")
        s, _, raw, _ = req(door, "GET", "/", token=self.B)
        self.assertEqual((s, raw), (200, WAIT), "the page of someone who left is the waiting page")
        w = WSClient(door, "/ws?clientId=x", self.B)
        self.assertEqual(w.status, 409)
        w.close()
        self.assertFalse(self.in_line(self.cb))
        self.assertTrue(self.act(door, self.B, "rejoin")["ok"])
        self.assertTrue(self.in_line(self.cb), "Get back in line")
        # the owner's Remove
        C = self.env.pair("Lina", "10.0.0.13")
        cc = self.env.cid(C)
        self.start(C)
        tc = self.app.share._ticket_of(cc, "gpu0").id
        s, j, _, _ = req(self.P, "POST", "/v1/share/admin", token=self.OWN, body={"action": "remove", "ticket": tc})
        self.assertEqual(s, 200, j)
        s, _, raw, _ = req(door, "GET", "/", token=C)
        self.assertEqual((s, raw), (200, WAIT))
        self.assertIsNone(self.app.share._ticket_of(cc, "gpu0"), "the waiting page put a removed person back")


# ============================================================================ ui-seam 2
class KeptDoor(Base):
    def test_ui2_gaming_keeps_the_door_open_for_the_line(self):
        s, a = self.start(self.A)
        door, port = a["proxy_port"], a["port"]
        eng = self.fake.server(port)
        self.ws(door, self.A)
        p1 = self.submit(door, self.A, 5.0)
        self.assertTrue(eng.wait_running(p1["prompt_id"]))
        s, b = self.start(self.B)
        self.assertEqual(b["sharing"]["state"], "waiting")
        s, j = self.owner({"card": "gpu0", "action": "gaming"})
        self.assertEqual(s, 200, j)
        self.assertTrue(wait_for(lambda: port not in self.fake.running("comfy"), 10), "the engine was given back")
        self.assertTrue(wait_for(lambda: self.app.proxies.port_for(port) is None, 5))
        self.assertEqual(self.app.proxies.kept_port("gpu0"), door, "the door stays while people are in its line")
        s, _, raw, _ = req(door, "GET", "/", token=self.B)
        self.assertEqual((s, raw), (200, WAIT))
        s, st, _, _ = req(door, "GET", "/__aihost/state?since=0&wait=0", token=self.B)
        self.assertEqual((s, st["this_card"]), (200, "gpu0"))
        self.assertEqual(next(c for c in st["cards"] if c["id"] == "gpu0")["state"], "gaming")
        s, r, _, _ = req(door, "POST", "/api/prompt", token=self.B, body={"prompt": prompt(MARK)})
        # (round 16, TEST core 3: under Gaming a waiting guest is kept out at the door - a picture gets the 400
        # "not now" with the owner's words, was the 503 "engine isn't running")
        self.assertEqual((s, r["error"]["type"]), (400, "aihost_not_now"), r)
        self.assertIn("The owner is using the", r["error"]["message"])
        self.assertNotRegex(r["error"]["message"].lower(), r"busy|try again in a moment")
        s, j, _, _ = req(door, "GET", "/", token=self.A)
        self.assertEqual(s, 200)
        # Done gaming: A first again; its engine-start leads the same door to the new engine
        self.owner({"card": "gpu0", "action": "give_back"})
        self.assertEqual(self.holder(), self.ca)
        s, a2 = self.start(self.A)
        self.assertEqual(s, 200, a2)
        self.assertEqual(a2["proxy_port"], door, "the door the waiting pages are on leads to the engine again")
        self.assertIsNone(self.app.proxies.kept_port("gpu0"))
        s, _, raw, _ = req(door, "GET", "/", token=self.A)
        self.assertEqual(s, 200)
        self.assertIn(b"/__aihost/overlay.js", raw, "ComfyUI's page again, not the waiting page")
        eng2 = self.fake.server(a2["port"])
        self.assertTrue(wait_for(lambda: len(eng2.history) >= 1, 10), "its saved picture ran on the new engine")

    def test_ui2_kept_door_closes_once_the_line_is_empty(self):
        s, a = self.start(self.A)
        door, port = a["proxy_port"], a["port"]
        self.start(self.B)
        self.owner({"card": "gpu0", "action": "gaming"})
        self.assertTrue(wait_for(lambda: port not in self.fake.running("comfy"), 10))
        self.assertTrue(wait_for(lambda: self.app.proxies.kept_port("gpu0") == door, 5))
        req(self.P, "POST", "/v1/share/leave", token=self.B, body={"card": "gpu0"})
        self.assertEqual(self.app.proxies.kept_port("gpu0"), door, "A (bumped) is still in line")
        req(self.P, "POST", "/v1/share/leave", token=self.A, body={"card": "gpu0"})

        def refused():
            try:
                socket.create_connection(("127.0.0.1", door), 1).close()
                return False
            except OSError:
                return True
        self.assertTrue(wait_for(lambda: self.app.proxies.kept_port("gpu0") is None and refused(), 5),
                        "the door stayed open with nobody in its line")

    def test_ui2_guard_engine_stop_with_nobody_in_line_closes_the_door(self):
        """GUARD: a door with no line closes with its engine, as before."""
        s, a = self.start(self.A)
        door, port = a["proxy_port"], a["port"]
        self.env.agent(self.A, "engine-stop", "--port", port)
        req(self.P, "POST", "/v1/share/leave", token=self.A, body={"card": "gpu0"})
        s, r = self.env.agent(self.OWN, "engine-stop", "--port", port)
        self.assertTrue(wait_for(lambda: self.app.proxies.port_for(port) is None, 5))
        self.assertIsNone(self.app.proxies.kept_port("gpu0") if hasattr(self.app.proxies, "kept_port") else None)


# ============================================================================ Card.error through the host
class CardError(Base):
    def test_holders_engine_failing_twice_puts_the_card_in_error(self):
        self.fake.on_start = lambda argv: {"error": "ComfyUI stopped while it was starting (test)."}
        for _ in range(2):
            s, a = self.start(self.A)
            self.assertEqual(s, 200)
            self.assertIn("error", a)
        own = self.card(self.OWN)
        self.assertEqual(own["state"], "error")
        self.assertIn("couldn't start", own["why"])
        mine = self.state(self.A)
        self.assertEqual(next(c for c in mine["cards"] if c["id"] == "gpu0")["why"], "Not working right now")
        self.assertEqual(mine["notices"][-1]["kind"], "card_problem")
        self.assertNotRegex(mine["notices"][-1]["text"].lower(), r"busy|try again in a moment")
        s, b = self.start(self.B)
        self.assertEqual(s, 409, "nobody new starts on a card that isn't working")
        self.assertIn("isn't working right now", b["error"])
        self.fake.on_start = None
        s, j, _, _ = req(self.P, "POST", "/v1/share/check-again", token=self.A, body={"card": "gpu0"})
        self.assertEqual(s, 200, j)
        self.assertEqual(self.holder(), self.ca, "back first with its time")
        s, a = self.start(self.A)
        self.assertEqual(s, 200, a)
        self.assertTrue(a.get("ok"), a)

    def test_cards_carry_the_device_state(self):
        real = agent.run

        def run(argv, home=None):
            if argv and argv[0] == "gpus":
                return {"gpus": [{"id": "gpu0", "name": "RTX 5070 Ti", "state": "missing"},
                                 {"id": "gpu1", "name": "RTX 4050", "state": "ok"}],
                        "assign": {"image": ["gpu0", "gpu1", "gpu2"], "llm": []}}
            return real(argv, home=home)
        agent.run = run
        try:
            rows = self.app.share.eff.cards()
        finally:
            agent.run = real
        self.assertEqual({r["id"]: r["state"] for r in rows}, {"gpu0": "missing", "gpu1": "ok", "gpu2": None})


# ============================================================================ TEST leftovers D2(c)
class HostJson(unittest.TestCase):
    def test_d2c_stop_leaves_a_newer_servers_record(self):
        env = Env(turns=True)
        try:
            other = os.getpid() + 1000001
            disk = agent._load(env.st.host_path, {})
            self.assertEqual(disk.get("pid"), os.getpid())
            disk["pid"] = other                      # (a new server, started as this one hands back)
            agent._save(env.st.host_path, disk)
            env.app.stop("test")
            after = agent._load(env.st.host_path, {})
            self.assertEqual(after.get("pid"), other, "the stopping server cleared the new server's pid")
            self.assertNotIn("stopped", after)
        finally:
            env.close()

    def test_d2c_guard_its_own_record_is_cleared(self):
        """GUARD: with its own pid on disk, stop() still writes pid null + stopped."""
        env = Env(turns=True)
        try:
            env.app.stop("test")
            after = agent._load(env.st.host_path, {})
            self.assertIsNone(after.get("pid"))
            self.assertIn("stopped", after)
        finally:
            env.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
