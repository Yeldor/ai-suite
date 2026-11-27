"""Phase-2 core fixes, round 12 (host.py, with share.py): the real host server in-process, the FAKE agent
and the stdlib fake ComfyUI. One test per host-side fix; each fails on the .bak12 copies (tests marked
GUARD pass on both):

  - TEST core N1: the holder's own engine-start on a port of its choosing failing doesn't take the card
    down for everyone
  - TEST core N6 (host side): the owner can't PUT a block time the clock can't show
  - TEST core N7: "/API/prompt" is judged as "/prompt"
  - TEST leftovers 1 (host half): the engines answer says how many engine-starts are under way
  - TEST phase3 1: nobody's engine-start goes through to a card the owner is gaming on
  - TEST critic 1: after Gaming -> Done gaming the engine is started for the bumped guest's turn (on the
    door kept for the line); a crash mid-turn brings it back on the same door
  - TEST critic 4: stopping the server tells everyone in line, through their open long-polls
  - TEST critic 5: the owner's own stop of the engine mid-turn ends the turn with its time owed and
    nothing starts it again
  - TEST critic 10 / 11 (host side): Check again of an unknown card is 404; chat refusals carry no
    owner's words

  D:\\ComfyUI_windows_portable\\python_embeded\\python.exe node\\tests\\test_phase2_core12_host.py [-v]

Minutes are shrunk (share.MINUTE = 0.2 s). Loopback only, throwaway homes; nothing real is started."""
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

from helpers import host, prompt, req, wait_for  # noqa: E402
from test_phase2_core11_host import MARK, Base as C11Base  # noqa: E402
from test_phase2_host import FAST  # noqa: E402

TRAP = re.compile(r"busy|try again in a moment|\bthink|\btools?\b", re.I)


class Base(C11Base):
    SETTINGS = dict(FAST, turn_minutes=60, showup_minutes=10)          # (12 s, 2 s)

    def turn(self):
        return self.app.share.cards["gpu0"].turn

    def notices(self, tok, kind):
        return [n for n in self.state(tok)["notices"] if n["kind"] == kind]


# ============================================================================ TEST core N1 / N6 / N7
class Starts(Base):
    def test_n1_the_holders_own_bad_port_doesnt_put_the_card_in_error(self):
        def on_start(argv):
            if "--port" in argv:
                return {"error": f"Port {argv[argv.index('--port') + 1]} is already in use on this computer."}
            return None
        self.fake.on_start = on_start
        for _ in range(2):
            s, j = self.env.agent(self.A, "engine-start", "--device", "gpu0", "--port", "40000")
            self.assertEqual(s, 200)
            self.assertIn("error", j)
        self.assertNotEqual(self.card(self.OWN)["state"], "error", "a guest's own bad --port took the card down")
        self.assertEqual(self.holder(), self.ca, "A's turn goes on")
        s, b = self.start(self.B)
        self.assertNotIn("isn't working", str(b))

    def test_n1_guard_its_plain_start_failing_twice_still_counts(self):
        """GUARD: no --port: two failures for the holder's turn put the card in "error" (8.12)."""
        self.fake.on_start = lambda argv: {"error": "ComfyUI stopped while it was starting (test)."}
        for _ in range(2):
            self.start(self.A)
        self.assertEqual(self.card(self.OWN)["state"], "error")


class BlockTime(Base):
    def test_n6_the_owner_cant_put_a_block_time_the_clock_cant_show(self):
        s, a = self.start(self.A)
        door = a["proxy_port"]
        for raw in (b'{"blocked_until": 1e12}', b'{"blocked_until": 1e309}', b'{"blocked_until": NaN}'):
            s, j, _, _ = req(self.P, "PUT", f"/v1/share/people/{self.cb}", token=self.OWN, raw_body=raw,
                             headers={"Content-Type": "application/json"})
            self.assertEqual(s, 400, (raw, j))
        s, _, rawb, _ = req(door, "GET", "/", token=self.B)
        self.assertEqual(s, 200)
        self.assertTrue(rawb)
        s, _, rawp, _ = req(self.P, "GET", "/v1/share/people", token=self.OWN)
        self.assertNotIn(b"Infinity", rawp)


class EnginePath(unittest.TestCase):
    def test_n7_api_in_any_case_comes_off(self):
        self.assertEqual(host._engine_path("/API/prompt"), "/prompt")
        self.assertEqual(host._engine_path("/Api/Prompt?x=1"), "/prompt")
        self.assertEqual(host._classify("POST", host._engine_path("/API/PROMPT"), {}), "submit")
        self.assertEqual(host._classify("POST", host._engine_path("/API/Queue"), {}), "mutate")

    def test_n7_guard_lower_case_forms(self):
        """GUARD: the forms judged right before stay right."""
        self.assertEqual(host._engine_path("/api/prompt"), "/prompt")
        self.assertEqual(host._engine_path("/x/../api/queue/"), "/queue")


# ============================================================================ TEST leftovers 1 (host half)
class StartsUnderWay(Base):
    def test_left1_the_engines_answer_counts_starts_under_way(self):
        s, j = self.env.agent(self.OWN, "engines")
        self.assertEqual((s, j.get("starts_under_way")), (200, 0), j)
        self.fake.start_sleep = 2.0
        th = threading.Thread(target=lambda: self.env.agent(self.A, "engine-start", "--device", "gpu0"), daemon=True)
        th.start()
        self.assertTrue(wait_for(lambda: self.fake.count("engine-start") >= 1, 5))
        s, j = self.env.agent(self.OWN, "engines")
        self.assertGreaterEqual(j.get("starts_under_way") or 0, 1, "a start under way was invisible")
        th.join(20)
        s, j = self.env.agent(self.OWN, "engines")
        self.assertEqual(j.get("starts_under_way"), 0)


# ============================================================================ TEST phase3 1
class GamingStart(Base):
    def test_p3_nobody_starts_or_adopts_the_engine_the_owner_is_gaming_on(self):
        door, port, eng, pa = self.a_holds_b_waits(5.0)
        orig = self.fake._release

        def slow(opts):                                      # (giving the engine back takes a while)
            time.sleep(2.0)
            return orig(opts)
        self.fake._release = slow
        s, j = self.owner({"card": "gpu0", "action": "gaming"})
        self.assertEqual(s, 200, j)
        C = self.env.pair("Lina", "10.0.0.13")
        s, c = self.start(C)
        self.assertEqual(s, 409, c)
        self.assertIn("sharing", c)
        s, b = self.start(self.B)
        self.assertEqual(s, 409, b)
        self.assertNotRegex(b["error"], TRAP)
        self.assertTrue(wait_for(lambda: not self.fake.running("comfy"), 10), "the engine wasn't given back")
        time.sleep(1.0)
        self.assertEqual(self.fake.running("comfy"), [], "ComfyUI runs on the card the owner is gaming on")


# ============================================================================ TEST critic 1 / 5
class TurnEngine(Base):
    def test_c1_done_gaming_brings_the_engine_back_for_the_bumped_guest(self):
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
        self.assertTrue(wait_for(lambda: not self.fake.running("comfy"), 10))
        self.assertTrue(wait_for(lambda: self.app.proxies.kept_port("gpu0") == door, 5))
        starts = self.fake.count("engine-start")
        s, j = self.owner({"card": "gpu0", "action": "give_back"})
        self.assertEqual(s, 200, j)
        self.assertEqual(self.holder(), self.ca)
        # Nobody calls engine-start: the line starts the engine for A's turn, on the door A's page is on.
        self.assertTrue(wait_for(lambda: self.fake.running("comfy"), 10), "nothing started the engine for A's turn")
        self.assertEqual(self.fake.count("engine-start"), starts + 1)
        new = self.fake.running("comfy")[0]
        self.assertTrue(wait_for(lambda: self.app.proxies.port_for(new) == door, 5))
        s, _, raw, _ = req(door, "GET", "/", token=self.A)
        self.assertEqual(s, 200)
        self.assertIn(b"/__aihost/overlay.js", raw, "ComfyUI's page again")
        self.assertIsNotNone(self.turn().started)
        eng2 = self.fake.server(new)
        self.assertTrue(wait_for(lambda: len(eng2.history) >= 1, 10), "A's stopped picture ran again")

    def test_c1_a_crash_mid_turn_brings_the_engine_back_on_the_same_door(self):
        s, a = self.start(self.A)
        door, port = a["proxy_port"], a["port"]
        self.ws(door, self.A)
        s, b = self.start(self.B)
        t = self.turn()
        self.assertIsNotNone(t.started)
        self.fake.kill(port)                                  # (out of memory: nobody has noticed yet)
        req(door, "GET", "/api/queue", token=self.A)          # the holder's next request
        self.assertTrue(wait_for(lambda: self.fake.running("comfy"), 10), "the engine wasn't started again")
        new = self.fake.running("comfy")[0]
        self.assertTrue(wait_for(lambda: self.app.proxies.port_for(new) == door, 5), "not on the same door")
        self.assertIs(self.turn(), t, "the turn carries on")
        self.assertFalse(t.drain)
        s, _, _, _ = req(door, "GET", "/api/queue", token=self.A)
        self.assertEqual(s, 200)

    def test_c5_the_owners_stop_mid_turn_ends_it_with_time_owed_and_nothing_restarts(self):
        s, a = self.start(self.A)
        door, port = a["proxy_port"], a["port"]
        self.ws(door, self.A)
        s, b = self.start(self.B)
        s, r = self.env.agent(self.OWN, "engine-stop", "--port", port)
        self.assertEqual(s, 200, r)

        def owed():
            tk = self.app.share._ticket_of(self.ca, "gpu0")
            return tk is not None and tk.saved_minutes is not None
        self.assertTrue(wait_for(owed, 5), "the turn ran on with no engine")
        n = self.notices(self.A, "bumped")
        self.assertIn("The owner stopped", n[-1]["text"])
        time.sleep(1.5)
        self.assertEqual(self.fake.running("comfy"), [], "the line started the engine the owner stopped")


# ============================================================================ TEST critic 4
class Closing(Base):
    def test_c4_stopping_tells_everyone_in_line_through_their_long_polls(self):
        s, a = self.start(self.A)
        door = a["proxy_port"]
        s, b = self.start(self.B)
        self.assertEqual(b["sharing"]["state"], "waiting")
        got = {}

        def poll(name, port, path):
            rev = self.state(self.B)["rev"]
            for _ in range(20):
                try:
                    s, j, _, _ = req(port, "GET", f"{path}?since={rev}&wait=25", token=self.B, timeout=40)
                except OSError as e:
                    got[name] = f"cut: {e}"
                    return
                if s != 200:
                    got[name] = f"status {s}"
                    return
                rev = j["rev"]
                hit = [n for n in j["notices"] if n["kind"] == "card_paused" and "stopped sharing" in n["text"]]
                if hit:
                    got[name] = hit[-1]["text"]
                    return
        ths = [threading.Thread(target=poll, args=("api", self.P, "/v1/share/state"), daemon=True),
               threading.Thread(target=poll, args=("door", door, "/__aihost/state"), daemon=True)]
        for th in ths:
            th.start()
        time.sleep(0.8)
        t0 = time.monotonic()
        self.app.stop("test: closing")
        took = time.monotonic() - t0
        for th in ths:
            th.join(10)
        name = self.app.share.eff.host_name()
        keep = " If it's back within 5 minutes, open your app again to keep your place."     # (round 14, P3 9)
        self.assertEqual(got.get("api"), f"{name} stopped sharing for now.{keep}", got)
        self.assertEqual(got.get("door"), f"{name} stopped sharing for now.{keep}", got)
        self.assertLess(took, 10)


# ============================================================================ TEST critic 10 / 11 (host side)
class Small(Base):
    def test_c10_check_again_of_an_unknown_card_is_404(self):
        s, j, _, _ = req(self.P, "POST", "/v1/share/check-again", token=self.A, body={"card": "nope"})
        self.assertEqual(s, 404, j)

    def test_c11_a_paused_hosts_chat_refusal_has_no_owner_words(self):
        s, j, _, _ = req(self.P, "PUT", "/v1/share/settings", token=self.OWN,
                         body={"message": "Back soon - think twice about tools"})
        self.assertEqual(s, 200, j)
        s, j = self.owner({"card": "all", "action": "pause"})
        self.assertEqual(s, 200, j)
        s, j, _, _ = req(self.P, "POST", "/ollama/api/chat", token=self.A,
                         body={"model": "m", "messages": [{"role": "user", "content": "hi"}]})
        self.assertEqual(s, 403, j)
        self.assertIn("paused by the owner", j["error"])
        self.assertNotRegex(j["error"], TRAP)


if __name__ == "__main__":
    unittest.main(verbosity=2)
