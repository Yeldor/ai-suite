"""Phase-2 end-to-end tests: the real host.py (in-process, its engine proxy and HTTP API) with share.py's
line and turns, the FAKE agent and the stdlib fake ComfyUI (docs/gpu-sharing.md 9, phase 2):

  - guest A holds the card, B joins and waits; A's turn ends -> B is admitted; A's queued pictures are
    saved and sent again (same prompt ids, A's own socket) on A's next turn
  - the owner's Use it now bumps A with the minutes owed; Give it back -> A first
  - Gaming ends the turn (picture stopped and saved), gives the engine back, and nothing starts
    (engine-start 409 with "sharing"); Pause lets the turn finish, then nobody new starts
  - the overlay injected into ComfyUI's page, /__aihost/overlay.js, /__aihost/state (long-poll),
    /__aihost/act, the waiting page; the settings / people / owner / admin endpoints

  D:\\ComfyUI_windows_portable\\python_embeded\\python.exe node\\tests\\test_phase2_host.py [-v]

Minutes are shrunk (share.MINUTE = 0.2 s). Loopback only, throwaway homes; nothing real is started."""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

from helpers import Env, WSClient, host, prompt, req, req_tls, wait_for  # noqa: E402

import share  # noqa: E402

TUN = {"MINUTE": 0.2, "SAVED_WS_WAIT_S": 0.5, "HOLDER_ABSENT_S": 60, "AWAY_S": 120, "CARDS_TTL": 0}
FAST = {"turn_minutes": 5, "warn_minutes": 0, "finish": "let_finish", "finish_max_minutes": 30, "idle_minutes": 0,
        "showup_minutes": 10}


class Base(unittest.TestCase):
    SETTINGS = FAST

    def setUp(self):
        self.env = Env(turns=True, share_tun=TUN, KEEP_WARM_S=30)
        self.app, self.fake, self.P, self.OWN = self.env.app, self.env.fake, self.env.port, self.env.own
        self.A = self.env.pair("Sara", "10.0.0.11")
        self.B = self.env.pair("Sam", "10.0.0.12")
        self.ca, self.cb = self.env.cid(self.A), self.env.cid(self.B)
        if self.SETTINGS:
            s, j, _, _ = req(self.P, "PUT", "/v1/share/settings", token=self.OWN, body=self.SETTINGS)
            self.assertEqual(s, 200, j)
        self.socks = []

    def tearDown(self):
        for w in self.socks:
            w.close()
        self.env.close()

    # helpers
    def start(self, tok, device="gpu0"):
        s, j = self.env.agent(tok, "engine-start", "--device", device)
        return s, j

    def ws(self, door, tok, cid="w1"):
        w = WSClient(door, f"/ws?clientId={cid}", tok)
        self.assertEqual(w.status, 101)
        sid = w.recv(5)["data"]["sid"]
        self.socks.append(w)
        return w, sid

    def submit(self, door, tok, seconds):
        s, r, _, _ = req(door, "POST", "/api/prompt", token=tok, body={"prompt": prompt(seconds)})
        self.assertEqual(s, 200, r)
        return r

    def state(self, tok, **q):
        qs = "&".join(f"{k}={v}" for k, v in q.items())
        s, j, _, _ = req(self.P, "GET", "/v1/share/state" + (f"?{qs}" if qs else ""), token=tok, timeout=40)
        self.assertEqual(s, 200, j)
        return j

    def card(self, tok, cid="gpu0"):
        return next(c for c in self.state(tok)["cards"] if c["id"] == cid)

    def holder(self):
        t = self.app.share.cards["gpu0"].turn
        return t.person if t else None

    def owner(self, body):
        s, j, _, _ = req(self.P, "POST", "/v1/share/owner", token=self.OWN, body=body)
        return s, j


# ============================================================================ turns end to end
class Turns(Base):
    def test_hold_wait_hand_on_saved_pictures_come_back(self):
        s, a = self.start(self.A)
        self.assertEqual(s, 200, a)
        self.assertTrue(a.get("ok"), a)
        self.assertEqual(a["sharing"]["state"], "ready")
        door, port = a["proxy_port"], a["port"]
        eng = self.fake.server(port)
        wa, sid = self.ws(door, self.A)                         # A's window: the turn starts
        self.assertEqual(self.holder(), self.ca)
        p1 = self.submit(door, self.A, 3.0)
        p2 = self.submit(door, self.A, 0.2)
        p3 = self.submit(door, self.A, 0.2)
        self.assertTrue(eng.wait_running(p1["prompt_id"]))
        # B starts the engine too: it is running, so B gets in line (and may look)
        s, b = self.start(self.B)
        self.assertEqual(s, 200, b)
        self.assertEqual((b["sharing"]["state"], b["sharing"]["position"]), ("waiting", 1))
        q1 = req(door, "POST", "/api/prompt", token=self.B, body={"prompt": prompt(0.1)})[1]
        self.assertEqual(q1["number"], -1, "B's picture is saved, not run")
        self.assertTrue(q1["aihost"]["saved"])
        self.assertNotIn(q1["prompt_id"], [x.get("prompt_id") for x in eng.submits()])
        # A's turn (5 min = 1 s) ends: its two waiting pictures are taken out and saved; the running one finishes
        self.assertTrue(wait_for(lambda: self.holder() == self.cb, 10), self.app.share.view("host", True))
        self.assertEqual(eng.history[p1["prompt_id"]]["status"]["status_str"], "success")
        saved = [x["prompt_id"] for x in self.app.share.saved[(self.ca, "gpu0")]]
        self.assertEqual(saved, [p2["prompt_id"], p3["prompt_id"]])
        self.assertNotIn(p2["prompt_id"], eng.history)
        # B's saved picture goes by itself (B has no window: after SAVED_WS_WAIT_S)
        self.assertTrue(wait_for(lambda: q1["prompt_id"] in eng.history, 10))
        sa = self.state(self.A)
        ended = [n for n in sa["notices"] if n["kind"] == "turn_ended"][-1]
        self.assertEqual((ended["why"], ended["saved"]), ("time", 2))
        self.assertIn("2 saved pictures will run first thing next turn.", ended["text"])
        line = self.card(self.A)["line"]
        self.assertEqual([(x["you"], x["saved"]) for x in line], [(True, 2)], "A is back in line by itself")
        # B's turn ends (A waits): A's saved pictures go again, same ids, to A's own socket
        self.assertTrue(wait_for(lambda: self.holder() == self.ca, 10))
        self.assertTrue(wait_for(lambda: p3["prompt_id"] in eng.history, 10))
        again = [x for x in eng.submits() if x.get("prompt_id") in (p2["prompt_id"], p3["prompt_id"])][2:]
        self.assertEqual([x["prompt_id"] for x in again], [p2["prompt_id"], p3["prompt_id"]], "sent again, in order")
        self.assertEqual({x["client_id"] for x in again}, {sid})
        self.assertEqual({x["extra_data"]["aihost_person"] for x in again}, {self.ca})
        self.assertTrue(all(x["number"] >= host.GUEST_NUMBER for x in again))
        m = wa.recv_until(lambda m: m.get("type") == "execution_success" and m["data"]["prompt_id"] == p3["prompt_id"], 5)
        self.assertIsNotNone(m, "A's window sees its saved pictures run")

    def test_waiting_person_looks_and_is_admitted(self):
        s, a = self.start(self.A)
        door = a["proxy_port"]
        self.ws(door, self.A)
        s, b = self.start(self.B)
        # B may look (reads, its socket) while it waits
        s, _, _, _ = req(door, "GET", "/api/object_info", token=self.B)
        self.assertEqual(s, 200)
        wb, sidb = self.ws(door, self.B)
        st = self.state(self.B)
        c = st["cards"][0]
        self.assertEqual((c["state"], c["holder"]["name"], c["line"][0]["you"]), ("in_use", "Sara", True))
        self.assertIsNotNone(c["holder"]["ends_at"], "a deadline exists while someone waits")
        # A is done ("I'm done"): B's turn
        s, j, _, _ = req(self.P, "POST", "/v1/share/done", token=self.A, body={"card": "gpu0"})
        self.assertEqual((s, j), (200, {"ok": True}))
        self.assertTrue(wait_for(lambda: self.holder() == self.cb, 5))
        st = self.state(self.B)
        self.assertEqual(st["notices"][-1]["kind"] if st["notices"] else None, "your_turn")
        r = self.submit(door, self.B, 0.1)
        self.assertGreaterEqual(r["number"], host.GUEST_NUMBER, "B's picture runs now")
        st = self.state(self.B)
        self.assertEqual(st["cards"][0]["holder"]["you"], True)
        # (ui-seam 5: once the turn has started, "Start within 2:00..." is stale - the notice is retired)
        self.assertNotIn("your_turn", [n["kind"] for n in st["notices"]])

    def test_guest_stop_ends_its_turn_and_engine_is_let_go(self):
        s, a = self.start(self.A)
        port = a["port"]
        s, b = self.start(self.B)
        self.assertEqual(self.holder(), self.ca)
        s, r = self.env.agent(self.A, "engine-stop", "--port", port)
        self.assertEqual((s, r["still_running"], r["others_using"]), (200, True, True), r)
        self.assertEqual(self.holder(), self.cb, "A's window closed with nothing queued: B is next")
        s, r = self.env.agent(self.B, "engine-stop", "--port", port)
        self.assertIsNone(self.holder())
        self.assertTrue(r["still_running"], "kept ready (keep-warm), as before")


# ============================================================================ the owner
class OwnerOverride(Base):
    SETTINGS = dict(FAST, turn_minutes=60)                       # (60 min = 12 s)

    def test_use_now_bumps_with_owed_minutes_then_give_back(self):
        s, a = self.start(self.A)
        door, port = a["proxy_port"], a["port"]
        eng = self.fake.server(port)
        self.ws(door, self.A)
        p1 = self.submit(door, self.A, 5.0)
        self.assertTrue(eng.wait_running(p1["prompt_id"]))
        self.start(self.B)
        s, j = self.owner({"card": "gpu0", "action": "use_now", "how": "now"})
        self.assertEqual(s, 200, j)
        self.assertEqual(len(j["affected"]), 1)
        self.assertEqual(j["affected"][0]["name"], "Sara")
        self.assertRegex(j["affected"][0]["what"], r"^bumped, (59|60) min saved$")
        self.assertTrue(wait_for(lambda: self.card(self.OWN)["state"] == "owner", 5))
        self.assertTrue(wait_for(lambda: eng.history.get(p1["prompt_id"], {}).get("status", {}).get("status_str") == "error", 5),
                        "stopped right away (by its id)")
        saved = list(self.app.share.saved[(self.ca, "gpu0")])
        self.assertEqual(len(saved), 1)
        self.assertNotEqual(saved[0]["prompt_id"], p1["prompt_id"], "an interrupted picture gets a fresh id")
        cb = self.card(self.B)
        self.assertEqual((cb["state"], cb["why"]), ("owner", "The owner is using it — no estimate"))
        self.assertEqual([x["eta"] for x in cb["line"]], [None, None])
        bumped = [n for n in self.state(self.A)["notices"] if n["kind"] == "bumped"][-1]
        self.assertIn(bumped["saved_minutes"], (59, 60))
        s, j = self.owner({"card": "gpu0", "action": "give_back"})
        self.assertEqual(s, 200, j)
        t = self.app.share.cards["gpu0"].turn
        self.assertEqual((t.person, t.kind), (self.ca, "hand_back"))
        self.assertTrue(wait_for(lambda: saved[0]["prompt_id"] in eng.history, 10), "its stopped picture runs again")

    def test_owner_endpoint_only_on_this_computer(self):
        s, j = req(self.P, "POST", "/v1/share/owner", token=self.A, body={"card": "gpu0", "action": "pause"})[:2]
        self.assertEqual((s, j), (403, {"error": "Only on the host computer itself."}))
        # The owner's key from another computer: that computer reaches the host over TLS (plain http
        # from the network is never served), and the endpoint still refuses it.
        real = host._is_loopback
        host._is_loopback = lambda addr: False
        try:
            s, j = req_tls(self.P, "POST", "/v1/share/owner", token=self.OWN,
                           body={"card": "gpu0", "action": "pause"})[:2]
            self.assertEqual((s, j), (403, {"error": "Only on the host computer itself."}))
            s, j = self.owner({"card": "gpu0", "action": "pause"})
            self.assertEqual(s, 400, "plain http from another computer isn't served")
            self.assertIn("https://", j["error"])
        finally:
            host._is_loopback = real

    def test_gaming_ends_turns_frees_engine_blocks_starts(self):
        s, a = self.start(self.A)
        door, port = a["proxy_port"], a["port"]
        eng = self.fake.server(port)
        self.ws(door, self.A)
        p1 = self.submit(door, self.A, 5.0)
        p2 = self.submit(door, self.A, 0.1)
        self.assertTrue(eng.wait_running(p1["prompt_id"]))
        s, j = self.owner({"card": "gpu0", "action": "gaming"})
        self.assertEqual(s, 200, j)
        self.assertTrue(wait_for(lambda: port not in self.fake.running("comfy"), 10), "the engine was given back")
        self.assertTrue(wait_for(lambda: self.app.proxies.port_for(port) is None, 5), "its door closed")
        self.assertEqual(self.card(self.OWN)["state"], "gaming")
        self.assertEqual(sorted(x["prompt_id"] for x in self.app.share.saved[(self.ca, "gpu0")])[0:0], [])
        self.assertEqual(len(self.app.share.saved[(self.ca, "gpu0")]), 2, "the running and the waiting one saved")
        self.assertIn(p2["prompt_id"], [x["prompt_id"] for x in self.app.share.saved[(self.ca, "gpu0")]])
        # nothing starts while gaming: B waits, its engine-start is refused with its place in line
        s, b = self.start(self.B)
        self.assertEqual(s, 409, b)
        self.assertEqual(b["error"], "The owner is using the gpu0 right now. You're 2nd in line (no estimate).")
        self.assertEqual((b["sharing"]["state"], b["sharing"]["position"], b["sharing"]["eta"]), ("waiting", 2, None))
        s, j, _, _ = req(self.P, "POST", "/v1/share/join", token=self.B, body={"card": "gpu0", "app": "Flux"})
        self.assertEqual((s, j["state"]), (200, "waiting"))
        # done gaming: A first again
        s, j = self.owner({"card": "gpu0", "action": "give_back"})
        self.assertEqual(self.holder(), self.ca)
        s, a2 = self.start(self.A)
        self.assertEqual(s, 200, a2)
        eng2 = self.fake.server(a2["port"])
        self.assertTrue(wait_for(lambda: p2["prompt_id"] in eng2.history, 10), "its saved pictures run on the new engine")

    def test_pause_then_resume(self):
        s, a = self.start(self.A)
        door = a["proxy_port"]
        self.ws(door, self.A)
        self.start(self.B)
        s, j = self.owner({"card": "all", "action": "pause"})
        self.assertEqual((s, j["paused"]), (200, True), j)
        self.assertEqual(self.holder(), self.ca, "the current turn carries on")
        req(self.P, "POST", "/v1/share/done", token=self.A, body={"card": "gpu0"})
        self.assertTrue(wait_for(lambda: self.card(self.OWN)["state"] == "paused", 5))
        q = req(door, "POST", "/api/prompt", token=self.B, body={"prompt": prompt(0.1)})[1]
        self.assertEqual(q["number"], -1, "saved: nobody new starts")
        s, j, _, _ = req(self.P, "POST", "/ollama/api/chat", token=self.B,
                         body={"model": "m", "messages": [{"role": "user", "content": "hi"}]})
        self.assertEqual(s, 403)
        self.assertIn("paused by the owner", j["error"])
        s, j = self.owner({"card": "all", "action": "resume"})
        self.assertEqual(self.holder(), self.cb)
        eng = self.fake.server(a["port"])
        self.assertTrue(wait_for(lambda: q["prompt_id"] in eng.history, 10))


# ============================================================================ pages on the door
class DoorPages(Base):
    def setUp(self):
        super().setUp()
        self.ui = tempfile.mkdtemp(prefix="aihost_ui2_")
        self.saved_ui = host.UI_DIR
        with open(os.path.join(self.ui, "overlay.js"), "w", encoding="utf-8") as f:
            f.write("/* overlay stub */")
        with open(os.path.join(self.ui, "waiting.html"), "w", encoding="utf-8") as f:
            f.write("<!doctype html><title>wait stub</title>")
        host.UI_DIR = self.ui

    def tearDown(self):
        host.UI_DIR = self.saved_ui
        super().tearDown()
        shutil.rmtree(self.ui, ignore_errors=True)

    def test_overlay_state_act_and_waiting_page(self):
        s, a = self.start(self.A)
        door = a["proxy_port"]
        s, _, raw, h = req(door, "GET", "/", token=self.A, headers={"Accept": "text/html", "Accept-Encoding": "gzip"})
        self.assertEqual(s, 200)
        self.assertIn(b'<script src="/__aihost/overlay.js" defer></script></head>', raw)
        self.assertEqual(int(h["content-length"]), len(raw))
        s, _, raw, h = req(door, "GET", "/__aihost/overlay.js", token=self.A)
        self.assertEqual((s, raw, h["content-type"], h["cache-control"]),
                         (200, b"/* overlay stub */", "application/javascript; charset=utf-8", "no-store"))
        s, j, _, _ = req(door, "GET", "/__aihost/state?since=0&wait=0", token=self.A)
        self.assertEqual((s, j["this_card"], j["you"]["name"]), (200, "gpu0", "Sara"))
        # B waits; with get_ready off its page is the waiting page and its socket is refused
        req(self.P, "PUT", "/v1/share/settings", token=self.OWN, body={"get_ready": False})
        self.start(self.B)
        s, _, raw, h = req(door, "GET", "/", token=self.B)
        self.assertEqual((s, raw, h["cache-control"]), (200, b"<!doctype html><title>wait stub</title>", "no-store"))
        w = WSClient(door, "/ws?clientId=x", self.B)
        self.assertEqual(w.status, 409)
        w.close()
        r = req(door, "POST", "/api/prompt", token=self.B, body={"prompt": prompt(0.1)})
        self.assertEqual((r[0], r[1]["error"]["type"]), (400, "aihost_not_now"))
        # long-poll: answers when something changes (A says it's done 0.4 s later), not before
        time.sleep(0.5)                                         # (let the engine's own events settle)
        rev = req(door, "GET", "/__aihost/state", token=self.B)[1]["rev"]
        t0 = time.time()
        import threading
        tm = threading.Timer(0.4, lambda: req(self.P, "POST", "/v1/share/done", token=self.A, body={"card": "gpu0"}))
        tm.start()
        s, j, _, _ = req(door, "GET", f"/__aihost/state?since={rev}&wait=20", token=self.B, timeout=30)
        tm.join(10)
        self.assertGreater(j["rev"], rev)
        self.assertGreaterEqual(time.time() - t0, 0.35, "it waited for the change")
        self.assertLess(time.time() - t0, 10)
        self.assertTrue(wait_for(lambda: self.holder() == self.cb, 5))
        self.start(self.A)                                      # (A back in line behind B)
        # act: needs X-AIHost: 1; plain answers
        s, j, _, _ = req(door, "POST", "/__aihost/act", token=self.B, body={"action": "leave"})
        self.assertEqual((s, j["ok"]), (403, False))
        s, j, _, _ = req(door, "POST", "/__aihost/act", token=self.B, body={"action": "let_next_go"},
                         headers={"X-AIHost": "1"})
        self.assertEqual(s, 200)
        self.assertFalse(j["ok"])
        s, j, _, _ = req(door, "POST", "/__aihost/act", token=self.B, body={"action": "leave"}, headers={"X-AIHost": "1"})
        self.assertEqual((s, j["ok"]), (200, True))

    def test_engine_down_gives_the_waiting_page(self):
        s, a = self.start(self.A)
        door = a["proxy_port"]
        self.fake.kill(a["port"])
        s, _, raw, _ = req(door, "GET", "/", token=self.A)
        self.assertEqual((s, raw), (200, b"<!doctype html><title>wait stub</title>"))


# ============================================================================ stopping and starting again
class StopAndRestore(Base):
    def test_stop_saves_leftovers_and_restart_restores_the_line(self):
        s, a = self.start(self.A)
        door, port = a["proxy_port"], a["port"]
        eng = self.fake.server(port)
        self.ws(door, self.A)
        p1 = self.submit(door, self.A, 5.0)
        p2 = self.submit(door, self.A, 0.1)
        self.assertTrue(eng.wait_running(p1["prompt_id"]))
        self.start(self.B)
        self.app.stop("test")
        held = os.listdir(os.path.join(self.env.home, "share_held"))
        self.assertEqual(len(held), 1)
        with open(os.path.join(self.env.home, "share_held", held[0]), encoding="utf-8") as f:
            items = json.load(f)["items"]
        self.assertEqual(len(items), 2, "the waiting picture and the running one (fresh id)")
        self.assertIn(p2["prompt_id"], [x["prompt_id"] for x in items])
        self.assertEqual(eng.history.get(p1["prompt_id"], {}).get("status", {}).get("status_str"), "error")
        # a new server on the same home within 10 minutes: A first (its turn's minutes), B after; both "away"
        app2 = host.HostServer(self.env.st, "127.0.0.1", 0, discovery_port=None, turns=True)
        try:
            tks = sorted(app2.share.tickets.values(), key=lambda t: t.person != self.ca)
            self.assertEqual([(t.person, t.state) for t in tks], [(self.ca, "away"), (self.cb, "away")])
            self.assertIsNotNone(tks[0].saved_minutes)
            self.assertEqual(len(app2.share.saved[(self.ca, "gpu0")]), 2)
        finally:
            app2.share.closed = True


class GuestEndpoints(Base):
    def test_join_start_let_next_go_check_again_leave(self):
        s, a = self.start(self.A)
        self.ws(a["proxy_port"], self.A)
        C = self.env.pair("Lina", "10.0.0.13")
        s, jb, _, _ = req(self.P, "POST", "/v1/share/join", token=self.B, body={"card": "gpu0", "app": "Flux Dev"})
        self.assertEqual((s, jb["state"], jb["position"], jb["engine_running"]), (200, "waiting", 1, True))
        self.assertEqual(jb["ticket"]["app"], "Flux Dev")
        s, jb2, _, _ = req(self.P, "POST", "/v1/share/join", token=self.B, body={"card": "gpu0"})
        self.assertEqual(jb2["ticket"]["id"], jb["ticket"]["id"], "joining again is safe")
        req(self.P, "POST", "/v1/share/join", token=C, body={"card": "gpu0"})
        s, j, _, _ = req(self.P, "POST", "/v1/share/let-next-go", token=self.B, body={"ticket": jb["ticket"]["id"]})
        self.assertEqual((s, j), (200, {"ok": True, "position": 2}))
        s, j, _, _ = req(self.P, "POST", "/v1/share/check-again", token=self.B, body={"card": "gpu0"})
        self.assertEqual((s, j["state"]), (200, "in_use"))
        s, j, _, _ = req(self.P, "POST", "/v1/share/check-again", token=self.B, body={"card": "gpu0"})
        self.assertEqual(s, 429, "at most once a minute")
        s, j, _, _ = req(self.P, "POST", "/v1/share/start", token=self.B, body={"ticket": jb["ticket"]["id"]})
        self.assertEqual(s, 409)
        s, j, _, _ = req(self.P, "POST", "/v1/share/leave", token=self.A, body={"card": "gpu0"})
        self.assertEqual((s, j), (200, {"ok": True, "dropped_saved": 0}))
        self.assertTrue(wait_for(lambda: self.holder() == self.env.cid(C), 5), "C was let go first")
        s, j, _, _ = req(self.P, "POST", "/v1/share/start", token=C, body={"card": "gpu0"})
        self.assertEqual((s, j["ok"], j["turn"]["kind"]), (200, True, "line"))
        s, j, _, _ = req(self.P, "POST", "/v1/share/join", token=self.OWN, body={"card": "gpu0"})
        self.assertEqual(s, 400, "the owner never waits")
        s, j, _, _ = req(self.P, "POST", "/v1/share/join", token=self.B, body={"card": "any"})
        self.assertEqual(s, 400)


# ============================================================================ the API's seams
class Api(Base):
    def test_settings_people_me_hello(self):
        s, j, _, _ = req(self.P, "GET", "/v1/share/settings", token=self.OWN)
        self.assertEqual(s, 200)
        self.assertEqual(j["settings"]["turn_minutes"], 5)
        self.assertEqual([g["group"] for g in j["schema"]][:2], ["basics", "people"])
        s, g, _, _ = req(self.P, "GET", "/v1/share/settings", token=self.A)
        self.assertNotIn("owner_take", g["settings"])
        s, e, _, _ = req(self.P, "PUT", "/v1/share/settings", token=self.A, body={"turn_minutes": 10})
        self.assertEqual(s, 403)
        s, e, _, _ = req(self.P, "PUT", "/v1/share/settings", token=self.OWN, body={"turn_minutes": 11})
        self.assertEqual((s, e["key"]), (400, "turn_minutes"))
        s, e, _, _ = req(self.P, "PUT", "/v1/share/settings", token=self.OWN, body={"bookings": False})
        self.assertEqual(s, 400)
        self.assertIn("isn't available on this host yet", e["error"])
        s, p, _, _ = req(self.P, "GET", "/v1/share/people", token=self.OWN)
        self.assertEqual(sorted(x["name"] for x in p["people"]), ["Sam", "Sara"])
        self.assertTrue({"id", "name", "nick", "vip", "counts_as_me", "can_use", "blocked_until", "online",
                         "last_seen"} <= set(p["people"][0]))
        s, j, _, _ = req(self.P, "PUT", f"/v1/share/people/{self.cb}", token=self.OWN, body={"vip": True, "nick": "Bobby"})
        self.assertEqual((s, j["ok"], j["person"]["vip"], j["person"]["nick"]), (200, True, True, "Bobby"))
        s, j, _, _ = req(self.P, "PUT", f"/v1/share/people/{self.cb}", token=self.A, body={"vip": True})
        self.assertEqual(s, 403)
        s, j, _, _ = req(self.P, "PUT", "/v1/share/people/host", token=self.OWN, body={"vip": True})
        self.assertEqual(s, 404)
        s, me, _, _ = req(self.P, "GET", "/v1/me", token=self.B)
        self.assertEqual((me["share"]["api"], me["share"]["vip"], me["share"]["can_use"]), (1, True, "both"))
        s, j, _, _ = req(self.P, "GET", "/v1/hello")
        self.assertIn("sharing", j["features"])
        with open(os.path.join(self.env.home, "share.json"), encoding="utf-8") as f:
            saved = json.load(f)
        self.assertEqual((saved["settings"]["turn_minutes"], saved["people"][self.cb]["nick"]), (5, "Bobby"))
        s, j, _, _ = req(self.P, "GET", "/v1/share/bookings", token=self.A)
        self.assertEqual((s, j["error"]), (404, "Bookings aren't available on this host yet."))

    def test_blocked_and_chat_only_refused_plainly(self):
        req(self.P, "PUT", f"/v1/share/people/{self.ca}", token=self.OWN, body={"can_use": "chat"})
        s, j = self.start(self.A)
        self.assertEqual(s, 403)
        self.assertIn("use only chat", j["error"])
        req(self.P, "PUT", f"/v1/share/people/{self.cb}", token=self.OWN, body={"blocked_until": "manual"})
        s, j = self.start(self.B)
        self.assertEqual(s, 403)
        s, j, _, _ = req(self.P, "POST", "/ollama/api/chat", token=self.B, body={"model": "m", "messages": []})
        self.assertEqual(s, 403)
        for t in (j["error"],):
            self.assertNotRegex(t.lower(), r"busy|try again in a moment|think|tools")

    def test_admin_actions(self):
        s, a = self.start(self.A)
        self.ws(a["proxy_port"], self.A)
        self.start(self.B)
        C = self.env.pair("Lina", "10.0.0.13")
        req(self.P, "POST", "/v1/share/join", token=C, body={"card": "gpu0"})
        tb = self.app.share._ticket_of(self.cb, "gpu0").id
        tc = self.app.share._ticket_of(self.env.cid(C), "gpu0").id
        s, j, _, _ = req(self.P, "POST", "/v1/share/admin", token=self.OWN, body={"action": "move", "ticket": tc, "to": 1})
        self.assertEqual((s, j), (200, {"ok": True}))
        self.assertEqual([x["ticket"] for x in self.card(self.OWN)["line"]], [tc, tb])
        s, j, _, _ = req(self.P, "POST", "/v1/share/admin", token=self.OWN, body={"action": "add_time", "card": "gpu0", "minutes": 10})
        self.assertEqual(s, 200, j)
        s, j, _, _ = req(self.P, "POST", "/v1/share/admin", token=self.OWN, body={"action": "allow"})
        self.assertEqual(s, 400)
        s, j, _, _ = req(self.P, "POST", "/v1/share/admin", token=self.OWN, body={"action": "remove", "ticket": tc})
        self.assertEqual(s, 200, j)
        s, j, _, _ = req(self.P, "POST", "/v1/share/admin", token=self.OWN, body={"action": "end_turn", "card": "gpu0"})
        self.assertEqual(s, 200, j)
        self.assertTrue(wait_for(lambda: self.holder() == self.cb, 5))
        s, j, _, _ = req(self.P, "POST", "/v1/share/admin", token=self.A, body={"action": "end_turn", "card": "gpu0"})
        self.assertEqual(s, 403)


if __name__ == "__main__":
    unittest.main(verbosity=2)
