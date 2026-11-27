"""Phase 0 / 1 tests for host.py (docs/gpu-sharing.md 9): leases + refs, guest engine-stop, stop()
handing engines back, the per-request guest proxy (route table 4.3, numbering from 10^9,
aihost_person tags), the /ollama unload shield / keep_alive clamp / deferred warm-ups, store versions,
hello version 2, and the three round-3 leftovers (chat engine start during shutdown, an engine
another holder leases, the same-port restart counter).

  D:\\ComfyUI_windows_portable\\python_embeded\\python.exe node\\tests\\test_phase1_host.py [-v] [Test.name]

In-process host servers on throwaway homes; a FAKE agent (fake_agent.py) whose engines are the
stdlib fake ComfyUI / fake Ollama on random loopback ports. Nothing real is started or stopped."""
from __future__ import annotations

import itertools
import json
import os
import socket
import sys
import threading
import time
import unittest
import uuid

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

from helpers import Env, WSClient, host, prompt, raw_exchange, req, wait_for  # noqa: E402

SUITE_PID, BOOTLEG_PID, SUITE2_PID = 990001, 990002, 990003     # fake programs (never real pids)


def quiet(fn):
    """A thread body whose connection the test itself cuts (server stopping): no traceback."""
    def run():
        try:
            fn()
        except Exception:  # noqa: BLE001
            pass
    return run


class Base(unittest.TestCase):
    TUN = {}

    def setUp(self):
        self.env = Env(**self.TUN)
        self.app, self.fake, self.P, self.OWN = self.env.app, self.env.fake, self.env.port, self.env.own
        self.A = self.env.pair("Sara", "10.0.0.11")
        self.B = self.env.pair("Sam", "10.0.0.12")

    def tearDown(self):
        self.env.close()

    # helpers
    def start(self, tok, *extra):
        s, j = self.env.agent(tok, "engine-start", "--device", "gpu0", *extra)
        self.assertEqual(s, 200, j)
        self.assertTrue(j.get("ok"), j)
        return j

    def suite_lease(self, pid=SUITE_PID, device="gpu0", kind="comfy"):
        """What the owner's Suite does on this computer (LocalTransport straight to the agent)."""
        self.fake.live.add(pid)
        return self.fake(["engine-start", "--kind", kind, "--device", device, "--lease-pid", str(pid),
                          "--lease-role", "owner", "--lease-by", "suite" if pid != BOOTLEG_PID else "bootleg",
                          "--lease-label", "Visual Builder"])

    def alive(self, port):
        return port in self.fake.running("comfy") or port in self.fake.running("ollama")


# ============================================================================ leases and refs
class LeasesAndRefs(Base):
    TUN = {"KEEP_WARM_S": 0.4, "REF_TTL": 300}

    def test_start_takes_host_lease_and_ref(self):
        j = self.start(self.A)
        port = j["port"]
        self.assertNotIn("lease", j, "the host's lease id is never handed to another computer")
        self.assertIn("proxy_port", j)
        leases = self.fake.leases(port)
        self.assertEqual([(x["role"], x["by"], x.get("pid")) for x in leases.values()],
                         [("host", "host", os.getpid())])
        self.assertTrue(self.app.holds.has_ref(port, self.env.cid(self.A)))
        start = [c for c in self.fake.calls if c[0] == "engine-start"][-1]
        for k in ("--lease-pid", "--lease-role", "--lease-by", "--lease-label"):
            self.assertIn(k, start)
        # a second computer: the same engine, the same (renewed) lease, its own ref
        j2 = self.start(self.B)
        self.assertTrue(j2["already"])
        self.assertEqual(len(self.fake.leases(port)), 1)
        self.assertTrue(self.app.holds.has_ref(port, self.env.cid(self.B)))

    def test_g1_only_users_may_stop(self):
        j = self.start(self.A)
        C = self.env.pair("Lina", "10.0.0.13")
        s, ans = self.env.agent(C, "engine-stop", "--port", j["port"])
        self.assertEqual(s, 403, ans)
        s, ans = self.env.agent(C, "engine-stop", "--device", "gpu0")
        self.assertEqual(s, 403, ans)
        self.assertTrue(self.alive(j["port"]))
        # the owner's own engine (Suite lease only): no guest may stop it
        p1 = self.suite_lease(device="gpu1")["port"]
        self.assertNotEqual(p1, j["port"])
        s, ans = self.env.agent(self.A, "engine-stop", "--port", p1)
        self.assertEqual(s, 403, ans)
        s, ans = self.env.agent(self.A, "engine-stop", "--port", 1)
        self.assertEqual((s, "There's no engine" in ans.get("error", "")), (200, True), ans)

    def test_guest_stop_releases_only_its_ref(self):
        j = self.start(self.A)
        port = j["port"]
        self.start(self.B)
        s, ans = self.env.agent(self.A, "engine-stop", "--device", "gpu0")
        self.assertEqual(s, 200, ans)
        self.assertEqual(ans, {"ok": True, "stopped": [port], "released": True, "still_running": True,
                               "others_using": True})
        self.assertNotIn("message", ans)          # an old client's stop_refusal reads it as stopped
        self.assertTrue(self.alive(port))
        self.assertIsNotNone(self.app.proxies.port_for(port), "the door stays open for B")
        self.assertFalse(any(c[0] in ("engine-stop", "engine-release") for c in self.fake.calls))
        s, r, _, _ = req(j["proxy_port"], "GET", "/system_stats", token=self.B)
        self.assertEqual(s, 200)
        # B was the last: kept ready KEEP_WARM_S, then the lease goes back and (no owner) it stops
        s, ans = self.env.agent(self.B, "engine-stop", "--port", port)
        self.assertEqual((ans["still_running"], ans["others_using"]), (True, False), ans)
        self.assertTrue(self.alive(port))
        self.assertTrue(wait_for(lambda: not self.alive(port), 5), "stopped after the keep-warm")
        self.assertEqual(self.fake.count("engine-release"), 1)
        self.assertTrue(wait_for(lambda: self.app.proxies.port_for(port) is None, 3), "its door closed")
        self.assertEqual(self.app.started_engines, {})

    def test_guest_survives_other_guest_closing(self):
        """Manual case 1 of phase 0: A starts, B uses it, A closes, B's picture survives."""
        j = self.start(self.A)
        self.start(self.B)
        eng = self.fake.server(j["port"])
        s, r, _, _ = req(j["proxy_port"], "POST", "/prompt", token=self.B, body={"prompt": prompt(1.0)})
        self.assertEqual(s, 200, r)
        self.assertTrue(eng.wait_running(r["prompt_id"]))
        self.env.agent(self.A, "engine-stop", "--device", "gpu0")
        self.assertTrue(eng.wait_idle(5))
        self.assertEqual(eng.history[r["prompt_id"]]["status"]["status_str"], "success")

    def test_owner_closes_guest_survives(self):
        """Manual case 2: the owner opens the same card as a guest, then closes it."""
        own = self.suite_lease()
        j = self.start(self.A)
        self.assertTrue(j["already"])
        self.assertEqual(j["port"], own["port"])
        self.fake.live.discard(SUITE_PID)            # the Suite closes its window ...
        r = self.fake(["engine-release", "--lease", own["lease"]])
        self.assertEqual(r["stopped"], [], r)        # ... and the host's lease keeps the engine
        self.assertTrue(self.alive(j["port"]))
        s, _, _, _ = req(j["proxy_port"], "GET", "/system_stats", token=self.A)
        self.assertEqual(s, 200)

    def test_host_lets_go_owner_lease_keeps_engine(self):
        own = self.suite_lease()
        j = self.start(self.A)
        self.env.agent(self.A, "engine-stop", "--port", j["port"])
        self.assertTrue(wait_for(lambda: self.fake.count("engine-release") == 1, 5))
        time.sleep(0.2)
        self.assertTrue(self.alive(own["port"]), "the owner's window still holds it")
        self.assertEqual([x["by"] for x in self.fake.leases(own["port"]).values()], ["suite"])

    def test_every_close_order_two_guests_and_owner(self):
        host.KEEP_WARM_S = 0
        for order in itertools.permutations(("A", "B", "suite")):
            with self.subTest(order=order):
                own = self.suite_lease()
                ja = self.start(self.A)
                self.start(self.B)
                port = ja["port"]
                for i, who in enumerate(order):
                    if who == "suite":
                        self.fake.live.discard(SUITE_PID)
                        self.fake(["engine-release", "--lease", own["lease"]])
                    else:
                        s, ans = self.env.agent(self.A if who == "A" else self.B, "engine-stop", "--port", port)
                        self.assertEqual(s, 200, ans)
                    last = i == len(order) - 1
                    if last:
                        self.assertTrue(wait_for(lambda: not self.alive(port), 3), (order, i))
                    else:
                        time.sleep(0.05)
                        self.assertTrue(self.alive(port), (order, i, who))
                self.assertEqual(self.app.started_engines, {})

    def test_ref_lapses_without_contact(self):
        host.REF_TTL = 0.5
        j = self.start(self.A)
        port = j["port"]
        self.assertTrue(self.alive(port))
        self.assertTrue(wait_for(lambda: not self.alive(port), 5), "ref lapsed, keep-warm ran, lease given back")
        self.assertTrue(wait_for(lambda: self.app.proxies.port_for(port) is None, 3))

    def test_open_websocket_keeps_ref(self):
        host.REF_TTL = 0.5
        j = self.start(self.A)
        ws = WSClient(j["proxy_port"], "/ws", self.A)
        self.assertEqual(ws.status, 101)
        time.sleep(1.5)
        self.assertTrue(self.alive(j["port"]), "an open connection is contact")
        ws.close()
        self.assertTrue(wait_for(lambda: not self.alive(j["port"]), 5))

    def test_requests_renew_ref_and_cancel_keep_warm(self):
        host.KEEP_WARM_S = 1.0
        j = self.start(self.A)
        self.env.agent(self.A, "engine-stop", "--port", j["port"])
        self.assertIsNotNone(self.app.holds.warm_until(j["port"]))
        s, _, _, _ = req(j["proxy_port"], "GET", "/object_info", token=self.A)
        self.assertEqual(s, 200)
        self.assertIsNone(self.app.holds.warm_until(j["port"]), "a request takes the engine again")
        time.sleep(1.3)
        self.assertTrue(self.alive(j["port"]))

    def test_fullscreen_skips_keep_warm(self):
        host.KEEP_WARM_S = 60
        self.app.holds.fullscreen = lambda: True
        j = self.start(self.A)
        s, ans = self.env.agent(self.A, "engine-stop", "--port", j["port"])
        self.assertEqual(ans["still_running"], False, ans)
        self.assertFalse(self.alive(j["port"]))

    def test_stop_hands_engines_back(self):
        own = self.suite_lease(device="gpu0")
        j0 = self.start(self.A)                       # held by the Suite too
        j1 = self.start(self.B, "--device", "gpu1")   # only by the host
        self.assertTrue(j0["already"])
        self.app.stop("test")
        self.assertTrue(self.alive(own["port"]), "an engine the owner still holds keeps running")
        self.assertFalse(self.alive(j1["port"]))
        self.assertEqual(self.fake.count("engine-stop"), 0, "the server never force-stops on the way out")
        self.assertEqual(self.fake.count("engine-release"), 2)

    def test_lease_options_refused_for_guests(self):
        for opt, val in (("--owner-pid", "1"), ("--lease-pid", "1"), ("--lease-name", "x"), ("--lease-ttl", "5"),
                         ("--lease-role", "host"), ("--lease-by", "suite"), ("--lease-label", "x"),
                         ("--lease", "L-1234"), ("--keep-warm", "5")):
            s, ans = self.env.agent(self.A, "engine-start", "--device", "gpu0", opt, val)
            self.assertEqual(s, 403, (opt, ans))
        for cmd in (["engine-release", "--lease", "L-1234"], ["engine-sweep"]):
            s, ans = self.env.agent(self.A, *cmd)
            self.assertEqual(s, 403, (cmd, ans))
        self.assertEqual(self.fake.count("engine-start"), 0)

    def test_owner_own_lease_passed_through(self):
        self.fake.live.add(SUITE2_PID)
        s, j = self.env.agent(self.OWN, "engine-start", "--device", "gpu0", "--lease-pid", SUITE2_PID,
                              "--lease-by", "suite")
        self.assertTrue(j.get("ok"), j)
        self.assertIn("lease", j)
        self.assertNotIn("proxy_port", j)
        self.assertEqual(self.app.started_engines, {})
        self.assertEqual([x["pid"] for x in self.fake.leases(j["port"]).values()], [SUITE2_PID])
        # the owner without options: the host's lease + the owner's ref, and a door
        s, j2 = self.env.agent(self.OWN, "engine-start", "--device", "gpu1")
        self.assertIn("proxy_port", j2)
        self.assertNotIn("lease", j2)
        self.assertIn(j2["port"], self.app.started_engines)

    def test_owner_engine_stop_is_forced_and_forgets(self):
        j = self.start(self.A)
        self.suite_lease()
        s, ans = self.env.agent(self.OWN, "engine-stop", "--port", j["port"])
        self.assertEqual(ans.get("stopped"), [j["port"]], ans)
        self.assertEqual(self.app.started_engines, {})
        self.assertIsNone(self.app.proxies.port_for(j["port"]))

    def test_engines_view(self):
        j = self.start(self.A)
        self.start(self.B)
        s, ans = self.env.agent(self.OWN, "engines")
        row = next(r for r in ans["engines"] if r["port"] == j["port"])
        self.assertEqual(sorted(g["name"] for g in row["guests"]), ["Sam", "Sara"])
        self.assertTrue(row["host_holds"])
        self.assertTrue(row["can_stop"])
        s, ans = self.env.agent(self.A, "engines")
        row = next(r for r in ans["engines"] if r["port"] == j["port"])
        self.assertEqual(sorted((g["name"] or "", g["you"]) for g in row["guests"]), [("", False), ("Sara", True)])
        self.assertTrue(row["can_stop"])
        C = self.env.pair("Lina", "10.0.0.13")
        s, ans = self.env.agent(C, "engines")
        row = next(r for r in ans["engines"] if r["port"] == j["port"])
        self.assertFalse(row["can_stop"])

    def test_release_renew_race_asks_again(self):
        """A release of the host's lease that meets a start renewing it: the start asks once more."""
        holds = self.app.holds
        orig = self.fake.on_start
        seen = []

        def hook(argv):
            if not seen:
                seen.append(1)
                r = self.fake.__class__._start(self.fake, argv, __import__("fake_agent").parse(argv[1:])[0])
                with holds.cond:
                    holds._note_release(r.get("lease"))   # a release of that very lease ran meanwhile ...
                holds.release_done(r.get("lease"))        # ... and finished
                return r
            return None
        self.fake.on_start = hook
        try:
            self.start(self.A)
        finally:
            self.fake.on_start = orig
        self.assertEqual(self.fake.count("engine-start"), 2)


# ======================================================================= the round-3 leftovers
class Leftovers(Base):
    TUN = {"KEEP_WARM_S": 0.3, "START_WAIT": 20}

    def test_chat_engine_start_during_shutdown_is_given_back(self):
        self.fake.start_sleep = 1.5
        out = {}
        t = threading.Thread(target=quiet(lambda: out.update(r=req(self.P, "GET", "/ollama/api/tags", token=self.OWN,
                                                                    timeout=20))), daemon=True)
        t.start()
        self.assertTrue(wait_for(lambda: self.fake.count("engine-start") == 1, 5))
        t0 = time.time()
        self.app.stop("test")
        took = time.time() - t0
        chat = [p for p, r in self.fake.engines.items() if r["kind"] == "ollama"]
        self.assertEqual(chat, [], "the chat engine that was starting is stopped too")
        self.assertEqual(self.fake.count("engine-release"), 1)
        self.assertLess(took, 10)

    def test_image_engine_start_during_shutdown_is_given_back(self):
        self.fake.start_sleep = 1.0
        out = {}
        t = threading.Thread(target=quiet(lambda: out.update(r=self.env.agent(self.A, "engine-start", "--device", "gpu0"))),
                             daemon=True)
        t.start()
        self.assertTrue(wait_for(lambda: self.fake.count("engine-start") == 1, 5))
        self.app.stop("test")
        t.join(10)
        self.assertEqual(self.fake.running("comfy"), [])

    def test_engine_another_holder_leases_is_not_stopped(self):
        s, _, _, _ = req(self.P, "GET", "/ollama/api/tags", token=self.OWN)
        self.assertEqual(s, 200)
        p_ = self.app._ollama_port
        bc = self.suite_lease(pid=BOOTLEG_PID, device="gpu1", kind="ollama")   # Bootleg Claude's LlmEngine
        self.assertTrue(bc["already"])
        self.assertEqual(bc["port"], p_)
        self.app.stop("test")
        self.assertTrue(self.alive(p_), "Bootleg Claude still holds it")
        self.assertEqual(self.fake.count("engine-stop"), 0)
        # and the other way round: Bootleg closes first, then the host: stopped
        self.fake.live.discard(BOOTLEG_PID)
        r = self.fake(["engine-sweep"])
        self.assertIn(p_, r["stopped"])

    def test_bootleg_closing_keeps_hosts_chat_engine(self):
        """Manual case 3 of phase 0: Bootleg Claude closes while a guest chats."""
        s, _, _, _ = req(self.P, "GET", "/ollama/api/tags", token=self.A)
        p_ = self.app._ollama_port
        bc = self.suite_lease(pid=BOOTLEG_PID, device="gpu1", kind="ollama")
        self.fake.live.discard(BOOTLEG_PID)
        r = self.fake(["engine-release", "--lease", bc["lease"]])
        self.assertEqual(r["stopped"], [])
        s, j, raw, _ = req(self.P, "POST", "/ollama/api/chat", token=self.A,
                           body={"model": "qwen3:8b", "messages": [{"role": "user", "content": "hi"}]})
        self.assertEqual(s, 200)
        self.assertIn(b'"done": true', raw)
        self.assertEqual(self.app._ollama_port, p_)

    def test_same_port_restart_one_start(self):
        s, _, _, _ = req(self.P, "GET", "/ollama/api/tags", token=self.OWN)
        pA = self.app._ollama_port
        self.fake.kill(pA)
        n0 = self.fake.count("engine-start")
        res = []
        ths = [threading.Thread(target=lambda: res.append(req(self.P, "GET", "/ollama/api/tags", token=self.OWN,
                                                              timeout=30)[0])) for _ in range(10)]
        for t in ths:
            t.start()
        for t in ths:
            t.join()
        self.assertEqual(res.count(200), 10, res)
        self.assertEqual(self.app._ollama_port, pA, "back on the same port")
        self.assertEqual(self.fake.count("engine-start") - n0, 1)

    def test_owner_chat_engine_start_via_agent_is_held(self):
        s, j = self.env.agent(self.OWN, "engine-start", "--kind", "ollama")
        self.assertTrue(j.get("ok"), j)
        self.assertNotIn("proxy_port", j)
        rec = self.app.started_engines.get(j["port"])
        self.assertTrue(rec and rec["chat"], self.app.started_engines)


# ============================================================================ the guest proxy
class GuestProxy(Base):
    TUN = {"KEEP_WARM_S": 30}

    def setUp(self):
        super().setUp()
        j = self.start(self.A)
        self.port, self.door = j["port"], j["proxy_port"]
        self.start(self.B)
        self.eng = self.fake.server(self.port)
        self.ca, self.cb = self.env.cid(self.A), self.env.cid(self.B)

    def submit(self, tok, body):
        return req(self.door, "POST", "/api/prompt", token=tok, body=body)

    def owner_submit(self, seconds=0.2):
        """The owner's own window: straight to the engine (no tag, ComfyUI's own counter)."""
        return req(self.port, "POST", "/prompt", body={"prompt": prompt(seconds)})

    def test_guest_prompts_numbered_and_tagged(self):
        s, r, _, h = self.submit(self.A, {"prompt": prompt(0.1), "number": 3, "front": True,
                                          "extra_data": {"aihost_person": "someone-else", "client_id": "spy"}})
        self.assertEqual(s, 200, r)
        self.assertGreaterEqual(r["number"], host.GUEST_NUMBER)
        sent = self.eng.submits()[-1]
        self.assertNotIn("front", sent)
        self.assertEqual(sent["extra_data"]["aihost_person"], self.ca)
        self.assertNotIn("client_id", sent["extra_data"])
        self.assertEqual(h.get("connection", "").lower(), "close")
        s2, r2, _, _ = self.submit(self.B, {"prompt": prompt(0.1)})
        self.assertGreater(r2["number"], r["number"])

    def test_owner_prompt_runs_before_queued_guest_prompts(self):
        s, g1, _, _ = self.submit(self.A, {"prompt": prompt(0.6)})
        self.assertTrue(self.eng.wait_running(g1["prompt_id"]))
        s, g2, _, _ = self.submit(self.B, {"prompt": prompt(0.1)})
        s, g3, _, _ = self.submit(self.A, {"prompt": prompt(0.1)})
        s, o1, _, _ = self.owner_submit(0.1)
        self.assertEqual(s, 200)
        self.assertLess(o1["number"], host.GUEST_NUMBER)
        self.assertTrue(self.eng.wait_idle(10))
        self.assertEqual(self.eng.started, [g1["prompt_id"], o1["prompt_id"], g2["prompt_id"], g3["prompt_id"]])

    def test_prompt_id_rules(self):
        s, r, _, _ = self.submit(self.A, {"prompt": prompt(0.6), "prompt_id": "not-a-uuid"})
        self.assertEqual(s, 200, r)
        self.assertNotEqual(r["prompt_id"], "not-a-uuid")
        mine = str(uuid.uuid4())
        s, r2, _, _ = self.submit(self.A, {"prompt": prompt(0.1), "prompt_id": mine})
        self.assertEqual(r2["prompt_id"], mine, "a fresh canonical UUID is kept")
        s, r3, _, _ = self.submit(self.B, {"prompt": prompt(0.1), "prompt_id": mine})
        self.assertNotEqual(r3["prompt_id"], mine, "one already queued is replaced")
        s, o, _, _ = self.owner_submit(0.05)
        self.assertTrue(self.eng.wait_idle(10))
        s, r4, _, _ = self.submit(self.B, {"prompt": prompt(0.05), "prompt_id": o["prompt_id"]})
        self.assertNotEqual(r4["prompt_id"], o["prompt_id"], "the owner's finished picture keeps its id")
        s, r5, _, _ = self.submit(self.A, {"prompt": prompt(0.05), "prompt_id": mine})
        self.assertEqual(r5["prompt_id"], mine, "its own finished picture's id may be used again")

    def test_client_id_rules(self):
        ws = WSClient(self.door, "/ws", self.A)
        first = ws.recv(5)
        sid = first["data"]["sid"]
        self.assertTrue(sid.startswith(f"aihost-{self.ca[:8]}-"), sid)
        s, r, _, _ = self.submit(self.A, {"prompt": prompt(0.2), "client_id": "someone-elses"})
        self.assertEqual(self.eng.submits()[-1]["client_id"], sid)
        m = ws.recv_until(lambda m: m.get("type") == "execution_success", 5)
        self.assertIsNotNone(m, "progress reaches the guest's own socket")
        # B can't take A's clientId
        wsb = WSClient(self.door, f"/ws?clientId={sid}", self.B)
        sb = wsb.recv(5)["data"]["sid"]
        self.assertNotEqual(sb, sid)
        self.assertTrue(sb.startswith(f"aihost-{self.cb[:8]}-"))
        s, r, _, _ = self.submit(self.B, {"prompt": prompt(0.05), "client_id": sid})
        self.assertEqual(self.eng.submits()[-1]["client_id"], sb)
        # A reconnecting with its own id keeps it
        ws.close()
        time.sleep(0.2)
        ws2 = WSClient(self.door, f"/ws?clientId={sid}", self.A)
        self.assertEqual(ws2.recv(5)["data"]["sid"], sid)
        ws2.close()
        wsb.close()

    def test_global_interrupt_leaves_owner_job_alone(self):
        s, o, _, _ = self.owner_submit(0.8)
        self.assertTrue(self.eng.wait_running(o["prompt_id"]))
        s, r, _, h = req(self.door, "POST", "/interrupt", token=self.A, body={})
        self.assertEqual(s, 200)
        s, r, _, h = req(self.door, "POST", "/api/interrupt", token=self.A, body={"prompt_id": o["prompt_id"]})
        self.assertEqual(s, 200)
        self.assertEqual(self.eng.seen("POST", "/interrupt"), [], "nothing reached the engine")
        self.assertTrue(self.eng.wait_idle(5))
        self.assertEqual(self.eng.history[o["prompt_id"]]["status"]["status_str"], "success")
        # its own running picture: stopped, by id
        s, g, _, _ = self.submit(self.A, {"prompt": prompt(3)})
        self.assertTrue(self.eng.wait_running(g["prompt_id"]))
        req(self.door, "POST", "/interrupt", token=self.A, body={})
        self.assertTrue(self.eng.wait_idle(5))
        self.assertEqual(self.eng.history[g["prompt_id"]]["status"]["status_str"], "error")
        sent = json.loads(self.eng.seen("POST", "/interrupt")[-1][3])
        self.assertEqual(sent, {"prompt_id": g["prompt_id"]})

    def test_queue_clear_and_delete_narrowed(self):
        s, o0, _, _ = self.owner_submit(1.0)
        self.assertTrue(self.eng.wait_running(o0["prompt_id"]))
        s, o1, _, _ = self.owner_submit(0.05)
        s, a1, _, _ = self.submit(self.A, {"prompt": prompt(0.05)})
        s, b1, _, _ = self.submit(self.B, {"prompt": prompt(0.05)})
        s, a2, _, _ = self.submit(self.A, {"prompt": prompt(0.05)})
        s, _, _, _ = req(self.door, "POST", "/queue", token=self.B, body={"delete": [o1["prompt_id"], a1["prompt_id"]]})
        self.assertEqual(s, 200)
        q = [i[1] for i in self.eng.queue_view()["queue_pending"]]
        self.assertEqual(sorted(q), sorted([o1["prompt_id"], a1["prompt_id"], b1["prompt_id"], a2["prompt_id"]]))
        s, _, _, _ = req(self.door, "POST", "/api/queue", token=self.A, body={"clear": True})
        q = [i[1] for i in self.eng.queue_view()["queue_pending"]]
        self.assertEqual(sorted(q), sorted([o1["prompt_id"], b1["prompt_id"]]))
        self.assertEqual(json.loads(self.eng.seen("POST", "/queue")[-1][3]),
                         {"delete": [a1["prompt_id"], a2["prompt_id"]]})

    def test_history_clear_narrowed(self):
        s, o, _, _ = self.owner_submit(0.05)
        s, a, _, _ = self.submit(self.A, {"prompt": prompt(0.05)})
        s, b, _, _ = self.submit(self.B, {"prompt": prompt(0.05)})
        self.assertTrue(self.eng.wait_idle(5))
        s, _, _, _ = req(self.door, "POST", "/history", token=self.A, body={"clear": True})
        self.assertEqual(s, 200)
        self.assertEqual(sorted(self.eng.history), sorted([o["prompt_id"], b["prompt_id"]]))
        s, _, _, _ = req(self.door, "POST", "/history", token=self.A, body={"delete": [o["prompt_id"]]})
        self.assertIn(o["prompt_id"], self.eng.history)

    def test_jobs_cancel_narrowed(self):
        s, o0, _, _ = self.owner_submit(1.0)
        self.assertTrue(self.eng.wait_running(o0["prompt_id"]))
        s, a, _, _ = self.submit(self.A, {"prompt": prompt(0.05)})
        s, r, _, _ = req(self.door, "POST", f"/api/jobs/{o0['prompt_id']}/cancel", token=self.A, body={})
        self.assertEqual((s, r), (200, {"cancelled": False}))
        s, r, _, _ = req(self.door, "POST", "/api/jobs/cancel", token=self.A,
                         body={"job_ids": [o0["prompt_id"], a["prompt_id"]]})
        self.assertEqual((s, r), (200, {"cancelled": True}))
        self.assertTrue(self.eng.wait_idle(5))
        self.assertEqual(self.eng.history[o0["prompt_id"]]["status"]["status_str"], "success")
        self.assertNotIn(a["prompt_id"], self.eng.history)

    def test_free_manager_settings_userdata(self):
        s, _, raw, _ = req(self.door, "POST", "/free", token=self.A, body={"unload_models": True})
        self.assertEqual(s, 200)
        for path in ("/manager/queue/install", "/api/customnode/install", "/snapshot/restore",
                     "/externalmodel/install", "/api/v2/manager/queue/start", "/internal/logs/subscribe"):
            s, j, _, _ = req(self.door, "POST", path, token=self.A, body={})
            self.assertEqual(s, 403, path)
            self.assertIn("add-ons", j["error"])
        s, _, _, _ = req(self.door, "POST", "/api/settings", token=self.A, body={"Comfy.Theme": "light"})
        self.assertEqual(s, 200)
        s, j, _, _ = req(self.door, "POST", "/api/userdata/workflows%2Fmine.json?overwrite=true&full_info=true",
                         token=self.A, raw_body=b'{"x":1}')
        self.assertEqual(s, 200)
        self.assertEqual(j["path"], "workflows/mine.json")
        s, _, _, _ = req(self.door, "DELETE", "/api/userdata/workflows%2Fx.json", token=self.A)
        self.assertEqual(s, 204)
        writes = [r for r in self.eng.requests if r[0] != "GET"]
        self.assertEqual(writes, [], "none of these reached the engine")
        # reads pass
        s, _, _, _ = req(self.door, "GET", "/api/userdata?dir=workflows", token=self.A)
        self.assertEqual(s, 200)
        # the owner's key still changes settings (raw pipe)
        s, _, _, _ = req(self.door, "POST", "/api/settings", token=self.OWN, body={"Comfy.Theme": "dark"})
        self.assertEqual(len(self.eng.seen("POST", "/settings")), 1)

    def test_one_request_per_connection(self):
        two = (b"GET /api/object_info HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer " + self.A.encode() + b"\r\n\r\n"
               b"POST /api/queue HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer " + self.A.encode()
               + b"\r\nContent-Length: 14\r\n\r\n{\"clear\":true}")
        n0 = len(self.eng.requests)
        out = raw_exchange(self.door, two)
        self.assertTrue(out.startswith(b"HTTP/1.1 200"), out[:100])
        self.assertEqual(out.count(b"HTTP/1.1 "), 1)
        self.assertIn(b"Connection: close", out.split(b"\r\n\r\n")[0])
        self.assertEqual(len(self.eng.requests) - n0, 1, "the second request never reached the engine")

    def test_owner_raw_pipe_keepalive(self):
        two = (b"GET /api/object_info HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer " + self.OWN.encode() + b"\r\n\r\n"
               b"GET /api/system_stats HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n")
        out = raw_exchange(self.door, two)
        self.assertEqual(out.count(b"HTTP/1.1 200"), 2)
        s, r, _, _ = req(self.door, "POST", "/prompt", token=self.OWN, body={"prompt": prompt(0.05)})
        self.assertLess(r["number"], host.GUEST_NUMBER)
        self.assertNotIn("aihost_person", self.eng.submits()[-1].get("extra_data") or {})

    def test_chunked_body_forwarded(self):
        body = b"x" * 70000
        chunks = b"".join(b"%x\r\n" % len(body[i:i + 30000]) + body[i:i + 30000] + b"\r\n"
                          for i in range(0, len(body), 30000)) + b"0\r\n\r\n"
        data = (b"POST /api/upload/image HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer " + self.A.encode()
                + b"\r\nTransfer-Encoding: chunked\r\n\r\n" + chunks + b"GET /api/queue HTTP/1.1\r\n\r\n")
        out = raw_exchange(self.door, data)
        self.assertTrue(out.startswith(b"HTTP/1.1 200"), out[:200])
        up = self.eng.seen("POST", "/upload/image")
        self.assertEqual(len(up), 1)
        self.assertEqual(up[0][3], body)
        self.assertEqual(self.eng.seen("GET", "/queue"), [])

    def test_bad_requests(self):
        dup = (b"POST /api/prompt HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer " + self.A.encode()
               + b"\r\nContent-Length: 2\r\nContent-Length: 3\r\n\r\n{}")
        self.assertTrue(raw_exchange(self.door, dup).startswith(b"HTTP/1.1 400"))
        s, j, _, _ = req(self.door, "POST", "/prompt", token=self.A, raw_body=b"not json")
        self.assertEqual(s, 400)
        self.assertIn("error", j)
        s, j, _, _ = req(self.door, "POST", "/prompt", token=self.A, body={"prompt": prompt(bad=True)})
        self.assertEqual(s, 400, "ComfyUI's own validation error reaches the guest")
        self.assertIn("node_errors", j)

    def test_frontend_like_session(self):
        """A synthetic replay of what the ComfyUI frontend does on load and Run (not a recording
        of the real frontend): page, settings, user data, a socket, a prompt, history, the image."""
        s, _, raw, h = req(self.door, "GET", "/", token=self.A, headers={"Accept": "text/html"})
        self.assertEqual(s, 200)
        self.assertIn(b"ComfyUI", raw)
        for path in ("/api/settings", "/api/userdata?dir=workflows&recurse=true", "/api/object_info",
                     "/api/system_stats", "/api/queue", "/api/history?max_items=64"):
            s, _, _, _ = req(self.door, "GET", path, token=self.A)
            self.assertEqual(s, 200, path)
        ws = WSClient(self.door, "/ws?clientId=abc123", self.A)
        sid = ws.recv(5)["data"]["sid"]
        self.assertTrue(sid.startswith(f"aihost-{self.ca[:8]}-"), "the clientId lives in the guest's own namespace")
        ws.close()
        time.sleep(0.2)
        ws = WSClient(self.door, "/ws?clientId=abc123", self.A)
        self.assertEqual(ws.recv(5)["data"]["sid"], sid, "the same id maps the same way (a reconnect keeps it)")
        s, r, _, _ = req(self.door, "POST", "/api/prompt", token=self.A,
                         body={"client_id": sid, "prompt": prompt(0.1), "extra_data": {"extra_pnginfo": {}}})
        self.assertEqual(s, 200)
        done = ws.recv_until(lambda m: m.get("type") == "executing" and m["data"].get("node") is None, 5)
        self.assertIsNotNone(done)
        s, hist, _, _ = req(self.door, "GET", f"/api/history/{r['prompt_id']}", token=self.A)
        img = hist[r["prompt_id"]]["outputs"]["9"]["images"][0]
        s, _, raw, _ = req(self.door, "GET", f"/api/view?filename={img['filename']}&type=output", token=self.A)
        self.assertEqual(s, 200)
        ws.close()


# ============================================================================== /ollama gate
class OllamaGate(Base):
    def setUp(self):
        super().setUp()
        s, _, _, _ = req(self.P, "GET", "/ollama/api/tags", token=self.OWN)
        self.assertEqual(s, 200)
        self.oll = self.fake.server(self.app._ollama_port)

    def chat(self, tok, model, msg="hi", **kw):
        body = {"model": model, "messages": [{"role": "user", "content": msg}] if msg else []}
        body.update(kw)
        return req(self.P, "POST", "/ollama/api/chat", token=tok, body=body, timeout=30)

    def test_keep_alive_clamp(self):
        for given, want in ((None, "10m"), (-1, "10m"), ("-1", "10m"), ("24h", "10m"), ("5m", "5m"), (60, 60),
                            ("nonsense", "10m")):
            kw = {} if given is None else {"keep_alive": given}
            s, _, raw, _ = self.chat(self.A, "tiny:1b", **kw)
            self.assertEqual(s, 200)
            self.assertEqual(self.oll.posts("/api/chat")[-1].get("keep_alive"), want, given)
        s, _, _, _ = self.chat(self.OWN, "tiny:1b", keep_alive="24h")
        self.assertEqual(self.oll.posts("/api/chat")[-1].get("keep_alive"), "24h", "the owner's is left as it is")
        s, _, _, _ = req(self.P, "POST", "/ollama/api/embed", token=self.A, body={"model": "tiny:1b", "input": "x"})
        self.assertEqual(self.oll.posts("/api/embed")[-1].get("keep_alive"), "10m")

    def test_unload_shield(self):
        self.oll.answer_seconds = 1.0
        t = threading.Thread(target=lambda: self.chat(self.A, "qwen3:8b"), daemon=True)
        t.start()
        self.assertTrue(wait_for(lambda: self.app.chat_others("qwen3:8b", "x"), 5))
        n0 = len(self.oll.posts("/api/chat"))
        for tok in (self.OWN, self.B):
            s, j, _, _ = self.chat(tok, "qwen3:8b", msg=None, keep_alive=0)
            self.assertEqual(s, 200)
            self.assertEqual((j["done"], j["done_reason"]), (True, "unload"))
        s, j, _, _ = req(self.P, "POST", "/ollama/api/generate", token=self.OWN,
                         body={"model": "QWEN3:8b", "keep_alive": "0s"})
        self.assertEqual(j["done_reason"], "unload")
        self.assertEqual(len(self.oll.posts("/api/chat")), n0, "never sent")
        self.assertEqual(self.oll.posts("/api/generate"), [])
        t.join(10)
        # the same computer's own unload, and anyone's once nobody else used it lately
        s, j, _, _ = self.chat(self.A, "qwen3:8b", msg=None, keep_alive=0)
        self.assertEqual(len(self.oll.posts("/api/chat")), n0 + 1)
        host.CHAT_RECENT = 0
        s, j, _, _ = self.chat(self.OWN, "qwen3:8b", msg=None, keep_alive=0)
        self.assertEqual(len(self.oll.posts("/api/chat")), n0 + 2)

    def test_deferred_warm_up(self):
        self.oll.answer_seconds = 1.0
        t = threading.Thread(target=lambda: self.chat(self.A, "qwen3:8b"), daemon=True)
        t.start()
        self.assertTrue(wait_for(lambda: self.app.chat_others("qwen3:8b", "x"), 5))
        n0 = len(self.oll.posts("/api/chat"))
        s, j, _, _ = self.chat(self.B, "gemma3:12b", msg=None, keep_alive="30m")
        self.assertEqual((s, j.get("done_reason"), j.get("aihost")), (200, "load", {"deferred": True}))
        s, j, _, _ = req(self.P, "POST", "/ollama/api/generate", token=self.B, body={"model": "gemma3:12b"})
        self.assertEqual(j.get("aihost"), {"deferred": True})
        self.assertEqual(len(self.oll.posts("/api/chat")), n0)
        # a warm-up of the model that is loaded goes through; so does the owner's
        s, j, _, _ = self.chat(self.B, "qwen3:8b", msg=None)
        self.assertNotIn("aihost", j or {})
        self.assertEqual(len(self.oll.posts("/api/chat")), n0 + 1)
        t.join(10)
        s, j, _, _ = self.chat(self.OWN, "gemma3:12b", msg=None)
        self.assertNotIn("aihost", j or {})

    def test_messages_have_no_trap_words(self):
        import re
        with open(host.__file__, encoding="utf-8") as f:
            src = f.read()
        for name in ("MSG_AUTH", "MSG_OWNER", "MSG_SHUTTING", "MSG_CHAT_ENGINE", "MSG_ENGINE_GONE", "MSG_ADDONS",
                     "MSG_OWNER_ENGINE"):
            text = getattr(host, name)
            self.assertNotRegex(text.lower(), r"\bthink|\btools?\b", name)
            self.assertIsNone(re.search(r"busy|try again in a moment", text, re.I), name)
        self.assertIn("chat engine couldn't start", src)


# ================================================================================== store
class StoreVersions(Base):
    def test_etag_and_if_match(self):
        import hashlib
        s, j, _, h = req(self.P, "GET", "/v1/store/axioms", token=self.A)
        self.assertEqual((s, j["error"], h.get("etag")), (404, "not set", '"none"'))
        # only if nothing is stored yet
        for v in ('""', '"none"'):
            s, j, _, h = req(self.P, "PUT", "/v1/store/axioms", token=self.OWN, raw_body=b"one",
                             headers={"If-Match": v})
            self.assertEqual(s, 200 if v == '""' else 409, (v, j))
        full = hashlib.sha256(b"one").hexdigest()
        self.assertEqual(j["version"], full)
        self.assertEqual(j["text"], "one")
        self.assertTrue(j["conflict"])
        s, raw_j, raw, h = req(self.P, "GET", "/v1/store/axioms", token=self.A)
        self.assertEqual((raw, h["etag"], h["x-store-version"]), (b"one", f'"{full}"', full))
        for v in (full, f'"{full}"', full[:16], f'W/"{full[:20]}"'):
            s, j, _, _ = req(self.P, "PUT", "/v1/store/axioms", token=self.OWN, raw_body=b"one",
                             headers={"If-Match": v})
            self.assertEqual(s, 200, v)
        s, j, _, _ = req(self.P, "PUT", "/v1/store/axioms", token=self.OWN, raw_body=b"two",
                         headers={"If-Match": full[:15]})
        self.assertEqual(s, 409, "fewer than 16 digits never match")
        s, j, _, _ = req(self.P, "PUT", "/v1/store/axioms", token=self.OWN, raw_body=b"two",
                         headers={"If-Match": "*"})
        self.assertEqual((s, j["version"]), (200, hashlib.sha256(b"two").hexdigest()))
        s, j, _, _ = req(self.P, "PUT", "/v1/store/axioms", token=self.OWN, raw_body=b"three",
                         headers={"If-Match": full})
        self.assertEqual((s, j["text"], j["version"]), (409, "two", hashlib.sha256(b"two").hexdigest()))
        s, _, raw, _ = req(self.P, "GET", "/v1/store/axioms", token=self.A)
        self.assertEqual(raw, b"two", "nothing written on a mismatch")
        s, j, _, _ = req(self.P, "PUT", "/v1/store/axioms", token=self.OWN, raw_body=b"x",
                         headers={"If-None-Match": "*"})
        self.assertEqual(s, 409)
        s, j, _, _ = req(self.P, "PUT", "/v1/store/dogmas", token=self.OWN, raw_body=b"x",
                         headers={"If-None-Match": "*"})
        self.assertEqual(s, 200)
        s, j, _, _ = req(self.P, "PUT", "/v1/store/prefs", token=self.OWN, raw_body=b"plain")
        self.assertEqual((s, j["version"]), (200, hashlib.sha256(b"plain").hexdigest()))

    def test_conditional_puts_race(self):
        req(self.P, "PUT", "/v1/store/theme", token=self.OWN, raw_body=b"base")
        import hashlib
        v = hashlib.sha256(b"base").hexdigest()
        res = []
        ths = [threading.Thread(target=lambda i=i: res.append(req(self.P, "PUT", "/v1/store/theme", token=self.OWN,
                                                                  raw_body=b"w%d" % i, headers={"If-Match": v})[0]))
               for i in range(8)]
        for t in ths:
            t.start()
        for t in ths:
            t.join()
        self.assertEqual(sorted(res), [200] + [409] * 7)


# ================================================================================== hello
class HelloAndPoke(Base):
    def test_hello(self):
        s, j, _, h = req(self.P, "GET", "/v1/hello")
        self.assertEqual(j["version"], 2)
        self.assertEqual(j["features"], ["leases", "guest-proxy", "store-versions", "sharing", "history", "tls"])
        self.assertEqual(len(j["tls"]["pin"]), 64)                       # (TLS: the key other computers pin)
        self.assertTrue(h["server"].startswith("ai-host/2"))

    def test_poke(self):
        s, j, _, _ = req(self.P, "POST", "/v1/share/poke", token=self.OWN,
                         body={"port": 8188, "device": "gpu0", "change": "added"})
        self.assertEqual((s, j), (200, {"ok": True, "note": None}))
        s, j, _, _ = req(self.P, "POST", "/v1/share/poke", token=self.A, body={})
        self.assertEqual(s, 403)

    def test_poke_forgets_an_engine_stopped_elsewhere(self):
        """Cross-check 6: the owner's Stop in the hub goes straight to the agent; its poke makes the
        host drop the hold and close the door at once (not after REF_TTL + keep-warm)."""
        j = self.start(self.A)
        port = j["port"]
        self.fake(["engine-stop", "--port", str(port)])           # (the hub's Stop: not through the host)
        self.assertIsNotNone(self.app.holds.get(port))
        s, r, _, _ = req(self.P, "POST", "/v1/share/poke", token=self.OWN,
                         body={"port": port, "device": "gpu0", "change": "stopped"})
        self.assertEqual((s, r), (200, {"ok": True, "note": None}))
        self.assertTrue(wait_for(lambda: self.app.holds.get(port) is None and self.app.proxies.port_for(port) is None, 5))


# ================================================================ fixes after the phase-1 review
def _raw(door, tok, method, path, body=b"", extra="", timeout=5):
    return raw_exchange(door, (f"{method} {path} HTTP/1.1\r\nHost: 10.0.0.1\r\nAuthorization: Bearer {tok}\r\n{extra}"
                               f"Content-Length: {len(body)}\r\n\r\n").encode() + body, timeout)


class GuestGateFixes(Base):
    """test:host D1 (Upgrade-header bypass), D2 (charset smuggling), D3 (the owner's clientId), plus
    the stricter framing and /assets."""
    TUN = {"KEEP_WARM_S": 30}

    def setUp(self):
        super().setUp()
        j = self.start(self.A)
        self.port, self.door = j["port"], j["proxy_port"]
        self.eng = self.fake.server(self.port)
        self.ca, self.cb = self.env.cid(self.A), self.env.cid(self.B)

    def raw(self, method, path, body=b"", extra="", tok=None):
        return _raw(self.door, tok or self.A, method, path, body, extra)

    def owner_jobs(self):
        r1 = req(self.port, "POST", "/prompt", body={"prompt": prompt(3.0)})[1]
        r2 = req(self.port, "POST", "/prompt", body={"prompt": prompt(3.0)})[1]
        self.assertTrue(self.eng.wait_running(r1["prompt_id"]))
        return r1["prompt_id"], r2["prompt_id"]

    def pending(self):
        return [i[1] for i in self.eng.queue_view()["queue_pending"]]

    def test_d1_only_get_ws_with_both_headers_is_a_websocket(self):
        both = {"upgrade": "websocket", "connection": "keep-alive, Upgrade"}
        self.assertEqual(host._classify("GET", "/ws", both), "ws")
        for m, p, h in (("POST", "/ws", both), ("GET", "/queue", both), ("POST", "/queue", both),
                        ("GET", "/ws", {"upgrade": "websocket"}), ("GET", "/ws", {"connection": "upgrade"}),
                        ("GET", "/ws", {"upgrade": "h2c", "connection": "upgrade"})):
            self.assertNotEqual(host._classify(m, p, h), "ws", (m, p, h))

    def test_d1_upgrade_header_is_no_bypass(self):
        run_id, pend_id = self.owner_jobs()
        for extra in ("Upgrade: websocket\r\n", "Upgrade: websocket\r\nConnection: Upgrade\r\n"):
            for path, body in (("/api/queue", b'{"clear":true}'), ("/api/interrupt", b"{}"),
                               ("/api/settings", b'{"Comfy.X":1}')):
                out = self.raw("POST", path, body, extra)
                self.assertTrue(out.startswith(b"HTTP/1.1 200"), (extra, path, out[:80]))
                self.assertEqual(out.count(b"HTTP/1.1 "), 1)
        self.assertIn(pend_id, self.pending(), "the owner's queued picture is still there")
        for path in ("/queue", "/interrupt", "/settings"):
            self.assertEqual(self.eng.seen("POST", path), [], path)
        self.raw("POST", "/api/prompt", json.dumps({"prompt": prompt(0.05), "front": True, "number": -5}).encode(),
                 "Upgrade: websocket\r\nConnection: Upgrade\r\n")
        last = self.eng.submits()[-1]
        self.assertEqual(last["extra_data"]["aihost_person"], self.ca)
        self.assertGreaterEqual(last["number"], host.GUEST_NUMBER)
        self.assertNotIn("front", last)

    def test_d1_pipelined_after_upgrade_get_never_reaches_engine(self):
        run_id, pend_id = self.owner_jobs()
        n0 = len(self.eng.requests)
        body = b'{"clear": true}'
        for first in ("GET /system_stats", "GET /ws?clientId=x"):   # (the second: a handshake without a key)
            data = (f"{first} HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer {self.A}\r\nUpgrade: websocket\r\n"
                    f"Connection: Upgrade\r\n\r\n"
                    f"POST /queue HTTP/1.1\r\nHost: x\r\nContent-Length: {len(body)}\r\n\r\n").encode() + body
            out = raw_exchange(self.door, data, 3)
            self.assertEqual(out.count(b"HTTP/1.1 "), 1, out[:300])
        self.assertTrue(out.startswith(b"HTTP/1.1 400"), "the engine's refusal of the handshake is passed on")
        self.assertIn(pend_id, self.pending())
        self.assertEqual([r[0] for r in self.eng.requests[n0:]], ["GET", "GET"])
        self.assertEqual(self.eng.seen("POST", "/queue"), [])
        # a handshake with a body: refused here
        out = self.raw("GET", "/ws", b"POST /queue", "Upgrade: websocket\r\nConnection: Upgrade\r\n")
        self.assertTrue(out.startswith(b"HTTP/1.1 400"), out[:80])

    def test_d1_websocket_still_works(self):
        ws = WSClient(self.door, "/api/ws?clientId=page1", self.A)
        self.assertEqual(ws.status, 101)
        sid = ws.recv(5)["data"]["sid"]
        s, r, _, _ = req(self.door, "POST", "/api/prompt", token=self.A, body={"prompt": prompt(0.1), "client_id": "page1"})
        self.assertEqual(s, 200, r)
        self.assertIsNotNone(ws.recv_until(lambda m: m.get("type") == "execution_success", 5))
        ws.close()
        self.assertTrue(sid.startswith(f"aihost-{self.ca[:8]}-"))

    def test_d2_other_charsets_and_codings_refused(self):
        body = json.dumps({"prompt": prompt(0.05)}).encode()
        n0 = len(self.eng.submits())
        for ct in ("application/json; charset=utf-7", 'application/json; charset="UTF-16"',
                   "application/json;charset=latin-1"):
            out = self.raw("POST", "/api/prompt", body, f"Content-Type: {ct}\r\n")
            self.assertTrue(out.startswith(b"HTTP/1.1 415"), (ct, out[:100]))
        out = self.raw("POST", "/api/queue", b'{"clear":true}', "Content-Encoding: gzip\r\n")
        self.assertTrue(out.startswith(b"HTTP/1.1 415"), out[:100])
        self.assertEqual(len(self.eng.submits()), n0)
        self.assertEqual(self.eng.seen("POST", "/queue"), [])
        out = self.raw("POST", "/api/prompt", body,
                       "Content-Type: application/json; charset=UTF-8\r\nContent-Encoding: identity\r\n")
        self.assertTrue(out.startswith(b"HTTP/1.1 200"), out[:200])
        h = {k.lower(): v for k, v in self.eng.seen("POST", "/prompt")[-1][2].items()}
        self.assertEqual(h.get("content-type"), "application/json", "sent on as plain JSON")
        self.assertNotIn("content-encoding", h)

    def test_d3_owner_client_id_is_never_taken(self):
        own_ws = WSClient(self.port, "/ws?clientId=ownerwindow1")       # the owner's window, direct
        self.assertEqual(own_ws.recv(2)["data"]["sid"], "ownerwindow1")
        g = WSClient(self.door, "/ws?clientId=ownerwindow1", self.A)
        gsid = g.recv(2)["data"]["sid"]
        self.assertNotEqual(gsid, "ownerwindow1")
        self.assertTrue(gsid.startswith(f"aihost-{self.ca[:8]}-"))
        s, r, _, _ = req(self.door, "POST", "/api/prompt", token=self.A,
                         body={"prompt": prompt(0.1), "client_id": "ownerwindow1"})
        self.assertEqual(self.eng.submits()[-1]["client_id"], gsid, "a guest prompt naming it goes to its own socket")
        req(self.port, "POST", "/prompt", body={"prompt": prompt(0.1), "client_id": "ownerwindow1"})
        self.assertIsNotNone(own_ws.recv_until(lambda x: x.get("type") == "execution_start", 5),
                             "the owner's window still gets its own picture's progress")
        own_ws.close()
        g.close()
        # a prompt before its socket opens: the id it names maps where that socket will be
        s, r, _, _ = req(self.door, "POST", "/api/prompt", token=self.B, body={"prompt": prompt(0.05), "client_id": "later1"})
        sent = self.eng.submits()[-1]["client_id"]
        self.assertTrue(sent.startswith(f"aihost-{self.cb[:8]}-"), sent)
        wsb = WSClient(self.door, "/ws?clientId=later1", self.B)
        self.assertEqual(wsb.recv(2)["data"]["sid"], sent)
        wsb.close()

    def test_strict_framing_and_assets(self):
        n0 = len(self.eng.requests)
        for extra in ("Transfer-Encoding: gzip, chunked\r\n", "Transfer-Encoding: chunked\r\nTransfer-Encoding: chunked\r\n",
                      "X-A: 1\r\n Upgrade: websocket\r\n", "X-A: 1\nUpgrade: websocket\r\n"):
            out = raw_exchange(self.door, (f"POST /api/upload/image HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer {self.A}\r\n"
                                           f"{extra}\r\n0\r\n\r\n").encode(), 3)
            self.assertTrue(out.startswith(b"HTTP/1.1 400"), (extra, out[:80]))
        self.assertEqual(len(self.eng.requests), n0, "none reached the engine")
        for m, p in (("DELETE", "/api/assets/abc"), ("POST", "/api/assets/prune"), ("PUT", "/assets/abc")):
            s, j, _, _ = req(self.door, m, p, token=self.A, body={})
            self.assertEqual(s, 403, (m, p))
        s, _, _, _ = req(self.door, "POST", "/api/assets", token=self.A, body={})
        self.assertNotEqual(s, 403, "an upload passes")


class OwnerDoor(Base):
    """test:host D5: the owner's connections through a door hold the engine."""
    TUN = {"KEEP_WARM_S": 0.3, "REF_TTL": 0.5}

    def test_d5_owner_websocket_through_door_holds_engine(self):
        s, j = self.env.agent(self.OWN, "engine-start", "--device", "gpu0")
        self.assertTrue(j.get("ok"), j)
        ws = WSClient(j["proxy_port"], "/ws", self.OWN)
        self.assertEqual(ws.status, 101)
        time.sleep(1.5)
        self.assertTrue(self.alive(j["port"]), "held while the owner's connection is open")
        ws.close()
        self.assertTrue(wait_for(lambda: not self.alive(j["port"]), 5), "let go once it closed (REF_TTL, keep-warm)")


class ReleaseRaces(Base):
    """test:host D4 (a start renewing the lease while its release is under way) and D8 (a release
    the agent fails), plus the kept_lease retry against the real answer shape."""
    TUN = {"KEEP_WARM_S": 0.2, "REF_TTL": 0.3}

    def test_d4_start_renewing_lease_while_release_in_flight(self):
        fake = self.fake
        in_release, go = threading.Event(), threading.Event()

        def wrapped(argv, home=None):
            if argv and argv[0] == "engine-release" and not go.is_set():
                in_release.set()
                go.wait(5)                        # the agent's release work happens a bit later
            return fake(argv, home)
        host.agent.run = wrapped
        j = self.start(self.A)
        self.assertTrue(in_release.wait(5), "the keep-warm release came")
        host.REF_TTL = 300                        # (B's own ref must not lapse during the checks)
        res = {}
        t = threading.Thread(target=lambda: res.update(j=self.env.agent(self.B, "engine-start", "--device", "gpu0")[1]))
        t.start()
        self.assertTrue(wait_for(lambda: fake.count("engine-start") == 2, 5), "B's start renewed the lease first")
        time.sleep(0.2)
        go.set()                                  # ... then the release removes it and stops the engine
        t.join(15)
        jb = res.get("j") or {}
        self.assertTrue(jb.get("ok"), jb)
        s = req(jb["proxy_port"], "GET", "/system_stats", token=self.B)[0]
        self.assertEqual(s, 200, "B's door reaches a live engine")
        self.assertTrue(self.alive(jb["port"]))
        self.assertTrue(self.app.holds.held(jb["port"]))
        self.assertEqual(fake.count("engine-start"), 3, "asked the agent again after the release")
        self.assertEqual([x["by"] for x in fake.leases(jb["port"]).values()], ["host"], "and holds its lease")
        self.assertTrue(j.get("ok"))

    def test_d8_failed_release_keeps_hold_and_retries(self):
        host.REF_TTL = 300
        host.RELEASE_RETRY = 0.3
        self.fake.release_errors = 1
        j = self.start(self.A)
        port = j["port"]
        self.env.agent(self.A, "engine-stop", "--port", port)
        self.assertTrue(wait_for(lambda: self.fake.count("engine-release") >= 1, 3))
        time.sleep(0.1)
        self.assertIsNotNone(self.app.holds.get(port), "the hold stays after a failed release")
        self.assertTrue(self.alive(port))
        self.assertTrue(wait_for(lambda: not self.alive(port), 5), "tried again later, then stopped")
        self.assertTrue(wait_for(lambda: self.app.holds.get(port) is None, 3), "then forgotten")
        self.assertEqual(self.fake.count("engine-release"), 2)

    def test_kept_lease_is_retried(self):
        host.REF_TTL = 300
        host.RELEASE_RETRY = 0.3
        j = self.start(self.A)
        port = j["port"]
        self.fake.fail_stop.add(port)
        self.env.agent(self.A, "engine-stop", "--port", port)
        self.assertTrue(wait_for(lambda: self.fake.count("engine-release") >= 1, 3))
        time.sleep(0.1)
        self.assertTrue(self.alive(port))
        self.assertIsNotNone(self.app.holds.get(port))
        self.assertEqual([x["by"] for x in self.fake.leases(port).values()], ["host"], "the agent holds it for us again")
        self.fake.fail_stop.discard(port)
        self.assertTrue(wait_for(lambda: not self.alive(port), 5))
        self.assertTrue(wait_for(lambda: self.app.holds.get(port) is None, 3), "then forgotten")

    def test_fake_agent_unknown_lease_like_real(self):
        r = self.fake(["engine-release", "--lease", "L-deadbeef"])
        self.assertEqual((r["ok"], r["released"], r["count"], r["stopped"]), (True, False, 0, []))
        self.assertIn("note", r)
        self.assertNotIn("error", r)
        self.assertIn("error", self.fake(["engine-release", "--lease-name", "pc-suite@x"]))
        # the host releasing a lease the agent no longer knows: just forgotten
        host.REF_TTL = 300
        j = self.start(self.A)
        with self.fake.lock:
            self.fake.engines[j["port"]]["leases"].clear()
        self.env.agent(self.A, "engine-stop", "--port", j["port"])
        self.assertTrue(wait_for(lambda: self.app.holds.get(j["port"]) is None, 3))
        self.assertIsNone(self.app.proxies.port_for(j["port"]))


class StoreAgainstAgent(Base):
    """test:host D6 / cross-check 1: the store PUT and the agent's store-set take the same file lock."""

    def test_d6_put_and_agent_store_set_cant_both_win(self):
        import base64
        st, real = self.env.st, self.env.real_run
        st.put_store("prefs", b"v0")
        v0 = host.store_version(b"v0")
        orig, gate, agent_done = st.get_store, threading.Event(), threading.Event()

        def slow_get(name):
            d = orig(name)                        # the host's check reads v0 ...
            gate.set()
            agent_done.wait(3)                    # ... and the owner's local store-set tries meanwhile
            return d
        st.get_store = slow_get
        out = {}
        t = threading.Thread(target=lambda: out.update(h=req(self.P, "PUT", "/v1/store/prefs", token=self.A,
                                                             raw_body=b"from-guest", headers={"If-Match": f'"{v0}"'})[:2]))
        t.start()
        try:
            self.assertTrue(gate.wait(5))
            r = real(["store-set", "prefs", "--b64", base64.b64encode(b"from-owner").decode(), "--if-version", v0],
                     home=self.env.home)
            agent_done.set()
            t.join(20)
        finally:
            st.get_store = orig
        self.assertEqual(out["h"][0], 200, out)
        self.assertTrue(r.get("conflict") and not r.get("ok"), r)
        self.assertEqual(orig("prefs"), b"from-guest")
        self.assertFalse(os.path.exists(os.path.join(st.store_dir, "prefs.lock")), "no lock file left")

    def test_put_waits_for_the_agents_lock(self):
        st = self.env.st
        os.makedirs(st.store_dir, exist_ok=True)
        fl = host.agent.FileLock(os.path.join(st.store_dir, "theme.lock"), timeout=1, max_age=60)
        self.assertTrue(fl.acquire())
        out = {}
        t = threading.Thread(target=lambda: out.update(s=req(self.P, "PUT", "/v1/store/theme", token=self.OWN,
                                                             raw_body=b"dark")[0]))
        t.start()
        time.sleep(0.6)
        self.assertTrue(t.is_alive(), "the PUT waits while another program holds the store lock")
        fl.release()
        t.join(10)
        self.assertEqual(out.get("s"), 200)
        self.assertEqual(st.get_store("theme"), b"dark")


class OllamaKeysAndBodies(Base):
    """test:host D7: the /ollama gate reads keys the way Go does."""

    def setUp(self):
        super().setUp()
        s, _, _, _ = req(self.P, "GET", "/ollama/api/tags", token=self.OWN)
        self.assertEqual(s, 200)
        self.oll = self.fake.server(self.app._ollama_port)

    def gen(self, tok, raw_body):
        return req(self.P, "POST", "/ollama/api/generate", token=tok, raw_body=raw_body,
                   headers={"Content-Type": "application/json"}, timeout=30)

    def test_d7_keys_in_any_case(self):
        s, _, _, _ = self.gen(self.A, b'{"model":"tiny:1b","prompt":"hi","stream":false,"KEEP_ALIVE":-1}')
        self.assertEqual(s, 200)
        last = self.oll.posts("/api/generate")[-1]
        self.assertEqual(last.get("keep_alive"), "10m", last)
        self.assertNotIn("KEEP_ALIVE", last)
        s, _, _, _ = self.gen(self.A, '{"model":"tiny:1b","prompt":"hi","Keep_alive":-1}'.encode())  # (Kelvin K)
        self.assertEqual(self.oll.posts("/api/generate")[-1].get("keep_alive"), "10m")
        for body in (b'{"model":"tiny:1b","prompt":"hi","keep_alive":"5m","KEEP_ALIVE":-1}',
                     b'{"model":"zzz","Model":"tiny:1b","keep_alive":0}'):
            n0 = len(self.oll.posts("/api/generate"))
            s, j, _, _ = self.gen(self.B, body)
            self.assertEqual(s, 400, (body, j))
            self.assertEqual(len(self.oll.posts("/api/generate")), n0)

    def test_d7_unload_shield_any_case(self):
        self.oll.answer_seconds = 1.0
        t = threading.Thread(target=lambda: req(self.P, "POST", "/ollama/api/chat", token=self.A, timeout=30,
                                                body={"model": "qwen3:8b", "messages": [{"role": "user", "content": "x"}]}),
                             daemon=True)
        t.start()
        self.assertTrue(wait_for(lambda: self.app.chat_others("qwen3:8b", "x"), 5))
        n0 = len(self.oll.posts("/api/generate"))
        for tok in (self.B, self.OWN):
            s, j, _, _ = self.gen(tok, b'{"MODEL":"qwen3:8b","Keep_Alive":0}')
            self.assertEqual((s, j.get("done_reason")), (200, "unload"), j)
        self.assertEqual(len(self.oll.posts("/api/generate")), n0, "never sent")
        t.join(10)

    def test_d7_unreadable_guest_bodies_refused(self):
        n0 = len(self.oll.posts("/api/generate"))
        for body in (b'{"model":"tiny:1b","prompt":"hi","keep_alive":-1} trailing', b'{"model":"tiny:1b","x":"\xff"}',
                     b'[1]', b'{"model":"tiny:1b","keep_alive":NaN}'):
            s, j, _, _ = self.gen(self.A, body)
            self.assertEqual(s, 400, body)
        self.assertEqual(len(self.oll.posts("/api/generate")), n0)

    def test_go_durations(self):
        for v, want in (("5m", 300), (".5m", 30), ("5.s", 5), ("1h30m", 5400), ("300ms", 0.3), ("2μs", 2e-6),
                        ("-1", -1), ("0", 0), ("x", None), (".s", None)):
            got = host._dur_seconds(v)
            self.assertTrue(got == want or (got is not None and want is not None and abs(got - want) < 1e-9), (v, got))


class BigEngineAnswers(Base):
    """test:host D9: a queue or history too big to read whole doesn't refuse other computers."""
    TUN = {"KEEP_WARM_S": 30}

    def setUp(self):
        super().setUp()
        j = self.start(self.A)
        self.port, self.door = j["port"], j["proxy_port"]
        self.eng = self.fake.server(self.port)

    def test_d9_big_queue_doesnt_refuse_pictures(self):
        host.ENGINE_READ_MAX = 4096               # (stands for 8 MB of queued workflows)
        big = {"prompt": prompt(3.0), "extra_data": {"extra_pnginfo": {"workflow": "x" * 3000}}}
        req(self.port, "POST", "/prompt", body=big)
        req(self.port, "POST", "/prompt", body=big)
        mine = str(uuid.uuid4())
        s, r, _, _ = req(self.door, "POST", "/api/prompt", token=self.A, body={"prompt": prompt(0.05), "prompt_id": mine})
        self.assertEqual(s, 200, r)
        self.assertNotEqual(r["prompt_id"], mine, "a fresh id, since the queue couldn't be checked")
        self.assertEqual(self.eng.submits()[-1]["extra_data"]["aihost_person"], self.env.cid(self.A))

    def test_d9_big_history_is_read_in_pages(self):
        big = {"prompt": prompt(0.01), "extra_data": {"extra_pnginfo": {"workflow": "x" * 2500}}}
        owner = [req(self.port, "POST", "/prompt", body=big)[1]["prompt_id"] for _ in range(4)]
        a = [req(self.door, "POST", "/api/prompt", token=self.A, body={"prompt": prompt(0.01)})[1]["prompt_id"]
             for _ in range(2)]
        b = req(self.door, "POST", "/api/prompt", token=self.B, body={"prompt": prompt(0.01)})[1]["prompt_id"]
        self.assertTrue(self.eng.wait_idle(10))
        host.ENGINE_READ_MAX = 6000               # (the whole history is more than this; one entry less)
        s, _, _, _ = req(self.door, "POST", "/history", token=self.A, body={"clear": True})
        self.assertEqual(s, 200)
        self.assertEqual(sorted(self.eng.history), sorted(owner + [b]))
        self.assertTrue(any("max_items=" in r[1] for r in self.eng.seen("GET", "/history")), "read in pages")


class ReleaseByPortAndKeepWarm(Base):
    """Cross-check 5 (engine-release --port/--device = let go of one's own use, any role), 7 (an
    unreadable full-screen check means no keep-warm) and 8 (keep_warm_minutes from share.json)."""
    TUN = {"KEEP_WARM_S": 30}

    def test_engine_release_by_port_drops_only_own_use(self):
        j = self.start(self.A)
        port = j["port"]
        self.start(self.B)
        s, r = self.env.agent(self.A, "engine-release", "--port", port)
        self.assertEqual(s, 200, r)
        self.assertEqual((r["ok"], r["released"], r["count"], r["stopped"], r["others_using"]), (True, True, 1, [], True))
        self.assertFalse(self.app.holds.has_ref(port, self.env.cid(self.A)))
        self.assertTrue(self.app.holds.has_ref(port, self.env.cid(self.B)))
        s, r = self.env.agent(self.A, "engine-release", "--port", port)
        self.assertEqual((s, r["ok"], r["released"]), (200, True, False), r)
        self.assertNotIn("error", r)
        C = self.env.pair("Lina", "10.0.0.13")
        s, r = self.env.agent(C, "engine-release", "--device", "gpu0")
        self.assertEqual((s, r.get("released")), (200, False), r)
        self.assertTrue(self.app.holds.has_ref(port, self.env.cid(self.B)), "nobody else's use is touched")
        s, r = self.env.agent(self.A, "engine-release", "--port", port, "--keep-warm", "5")
        self.assertEqual(s, 403, "lease options stay the owner's")
        s, r = self.env.agent(self.A, "engine-release", "--port", port, "--kind", "ollama")
        self.assertEqual(s, 403)
        # the owner's key over the network: its own use only, never a forced stop of everyone's work
        s, jo = self.env.agent(self.OWN, "engine-start", "--device", "gpu0")
        self.assertTrue(jo.get("ok"), jo)
        s, r = self.env.agent(self.OWN, "engine-release", "--port", port)
        self.assertEqual((r["released"], r["stopped"]), (True, []), r)
        self.assertTrue(self.alive(port))
        self.assertEqual(self.fake.count("engine-stop"), 0)
        self.assertTrue(self.app.holds.has_ref(port, self.env.cid(self.B)))

    def test_fullscreen_unknown_means_no_keep_warm(self):
        self.app.holds.fullscreen = lambda: None
        j = self.start(self.A)
        s, ans = self.env.agent(self.A, "engine-stop", "--port", j["port"])
        self.assertEqual((ans["still_running"], self.alive(j["port"])), (False, False), ans)
        self.assertIn(host.fullscreen_app(), (True, False, None))

    def test_keep_warm_minutes_from_share_json(self):
        path = os.path.join(self.env.home, "share.json")
        self.assertEqual(self.app.keep_warm_s(), host.KEEP_WARM_S)
        for v, want in ((2, 120.0), (0, 0.0), (99, host.KEEP_WARM_S), ("3", host.KEEP_WARM_S), (True, host.KEEP_WARM_S)):
            with open(path, "w", encoding="utf-8") as f:
                json.dump({"settings": {"keep_warm_minutes": v}}, f)
            self.assertEqual(self.app.keep_warm_s(), want, v)
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"settings": {"keep_warm_minutes": 0}}, f)
        j = self.start(self.A)
        s, ans = self.env.agent(self.A, "engine-stop", "--port", j["port"])
        self.assertEqual(ans["still_running"], False, "keep_warm_minutes 0: given back at once")


if __name__ == "__main__":
    unittest.main(verbosity=2)
