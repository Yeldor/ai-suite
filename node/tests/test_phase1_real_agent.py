"""Phase-1 integration: host.py with the REAL agent.py lease code (engines.json leases, engine-release,
engine-sweep, same_process on real pids), where every "ComfyUI" is fake_comfy.py in its own process.

  D:\\ComfyUI_windows_portable\\python_embeded\\python.exe node\\tests\\test_phase1_real_agent.py [-v]

Only the agent's hardware edges are replaced: gpus() answers one test device ("cpu"), _need_comfy()
is a no-op and _spawn() starts fake_comfy.py instead of ComfyUI's main.py. A throwaway home with a
random base port (36000-37999, never 8188), so no real engine or the user's ~/ai-host is touched. The
"AI Suite" holding a lease is a sleeping helper process this test starts and ends. Every process the
test starts is stopped at the end (checked)."""
from __future__ import annotations

import json
import os
import random
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
NODE = os.path.dirname(HERE)
for p in (HERE, NODE):
    if p not in sys.path:
        sys.path.insert(0, p)

import agent  # noqa: E402
import host  # noqa: E402
from helpers import REAL_HOME, req, wait_for  # noqa: E402

FAKE_DEV = {"id": "cpu", "name": "Test processor", "vendor": "cpu", "backend": "cpu", "usable": True, "why": None,
            "state": "ok", "bind": {"env": {}, "args": []}, "vram_bytes": 0, "shared": True}
FAKE = os.path.join(HERE, "fake_comfy.py")
NO_WINDOW = 0x08000000 if os.name == "nt" else 0
SPAWNED: list = []


def _gpus(self, refresh=False):
    return {"gpus": [dict(FAKE_DEV)], "assign": {"image": ["cpu"], "llm": []}, "assign_default": []}


def _spawn(self, dev, port, cfg):
    log = open(os.path.join(self.home, f"engine-{port}.log"), "wb")
    try:
        p = agent.popen_detached([sys.executable, FAKE, "--port", str(port), "--job-seconds", "0.2"], cwd=HERE,
                                 stdout=log, stderr=subprocess.STDOUT)
    finally:
        log.close()
    SPAWNED.append(p.pid)
    return p


class RealAgent(unittest.TestCase):
    def setUp(self):
        self.saved = {"gpus": agent.Host.gpus, "_need_comfy": agent.Host._need_comfy, "_spawn": agent.Host._spawn}
        agent.Host.gpus, agent.Host._need_comfy, agent.Host._spawn = _gpus, (lambda self: None), _spawn
        self.tun = {k: getattr(host, k) for k in ("KEEP_WARM_S", "REF_TTL")}
        host.KEEP_WARM_S = 0.5
        self.home = tempfile.mkdtemp(prefix="aihost_p1r_")
        self.assertNotEqual(os.path.abspath(self.home), REAL_HOME)
        with open(os.path.join(self.home, "node.json"), "w", encoding="utf-8") as f:
            json.dump({"base_port": random.randrange(36000, 38000), "listen": "127.0.0.1"}, f)
        self.st = host.State(self.home)
        self.app = host.HostServer(self.st, "127.0.0.1", 0, discovery_port=None)
        self.app._mac = False
        self.app.holds.fullscreen = lambda: False
        self.app.start()
        self.P, self.OWN = self.app.port, self.st.admin_token
        self.A, self.B = self.pair("Sara"), self.pair("Sam")
        self.helpers = []

    def tearDown(self):
        try:
            self.app.stop("test over")
        finally:
            agent.run(["engine-stop", "--all", "--kind", "all"], home=self.home)
            for h in self.helpers:
                if h.poll() is None:
                    h.kill()
                    h.wait(5)
            for k, v in self.saved.items():
                setattr(agent.Host, k, v)
            for k, v in self.tun.items():
                setattr(host, k, v)
            left = [p for p in SPAWNED if agent.pid_alive(p) and agent.proc_cmdline(p)
                    and "fake_comfy.py" in " ".join(agent.proc_cmdline(p) or [])]
            for p in left:
                agent.kill_tree(p)
            self.assertEqual(left, [], "every fake engine this test started is gone")
            shutil.rmtree(self.home, ignore_errors=True)

    def pair(self, name):
        code = self.st.new_code()["code"]
        return self.st.pair(code, name, "10.0.0.20")[1]["token"]

    def call(self, tok, *args):
        s, j, _, _ = req(self.P, "POST", "/v1/agent", token=tok, body={"args": [str(a) for a in args]}, timeout=60)
        return s, j

    def suite(self):
        """A stand-in AI Suite process holding an owner lease (as LocalTransport would ask)."""
        h = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"], creationflags=NO_WINDOW)
        self.helpers.append(h)
        r = agent.run(["engine-start", "--device", "cpu", "--lease-pid", str(h.pid), "--lease-role", "owner",
                       "--lease-by", "suite", "--lease-label", "Visual Builder"], home=self.home)
        self.assertTrue(r.get("ok"), r)
        return h, r

    def record(self, port):
        st = agent._load(os.path.join(self.home, "engines.json"), {})
        return (st.get("running") or {}).get(str(port))

    def test_two_guests_then_keep_warm_then_stopped(self):
        s, a = self.call(self.A, "engine-start", "--device", "cpu")
        self.assertTrue(a.get("ok"), a)
        port, pid = a["port"], a["pid"]
        self.assertNotIn("lease", a)
        leases = self.record(port)["leases"]
        self.assertEqual([(x["holder"], x["role"], x["by"], x["pid"]) for x in leases.values()],
                         [("proc", "host", "host", os.getpid())])
        s, b = self.call(self.B, "engine-start", "--device", "cpu")
        self.assertTrue(b["already"])
        self.assertEqual(len(self.record(port)["leases"]), 1, "one lease per engine for the host")
        s, r = self.call(self.A, "engine-stop", "--port", port)
        self.assertEqual(r, {"ok": True, "stopped": [port], "released": True, "still_running": True,
                             "others_using": True})
        self.assertTrue(agent.pid_alive(pid))
        s, r = self.call(self.B, "engine-stop", "--port", port)
        self.assertTrue(r["still_running"])
        self.assertTrue(wait_for(lambda: not agent.pid_alive(pid), 15), "keep-warm over: the real agent stopped it")
        # (The process ends a moment before the agent drops its record - still "stopping" with no
        # leases - so wait for the record to go too, instead of reading it the instant the pid dies.)
        self.assertTrue(wait_for(lambda: self.record(port) is None, 10), self.record(port))

    def test_suite_lease_keeps_engine_then_sweep(self):
        h, own = self.suite()
        s, a = self.call(self.A, "engine-start", "--device", "cpu")
        self.assertTrue(a["already"])
        self.assertEqual(sorted(x["by"] for x in self.record(a["port"])["leases"].values()), ["host", "suite"])
        s, rows = self.call(self.OWN, "engines")
        row = next(r for r in rows["engines"] if r["port"] == a["port"])
        self.assertEqual(sorted(u["by"] for u in row["users"]), ["host", "suite"])
        self.assertEqual([g["name"] for g in row["guests"]], ["Sara"])
        self.call(self.A, "engine-stop", "--port", a["port"])
        self.assertTrue(wait_for(lambda: not self.app.holds.held(a["port"]), 10))
        time.sleep(0.3)
        self.assertTrue(agent.pid_alive(a["pid"]), "the Suite's lease keeps it")
        self.assertEqual([x["by"] for x in self.record(a["port"])["leases"].values()], ["suite"])
        h.kill()
        h.wait(5)
        r = agent.run(["engine-sweep"], home=self.home)
        self.assertIn(a["port"], r.get("stopped") or [], r)
        self.assertFalse(agent.pid_alive(a["pid"]))

    def test_host_stop_with_owner_lease_keeps_engine(self):
        h, own = self.suite()
        s, a = self.call(self.A, "engine-start", "--device", "cpu")
        self.app.stop("test")
        self.assertTrue(agent.pid_alive(a["pid"]), "the owner's window carries on")
        self.assertEqual([x["by"] for x in self.record(a["port"])["leases"].values()], ["suite"])
        r = agent.run(["engine-release", "--lease", own["lease"]], home=self.home)
        self.assertIn(a["port"], r["stopped"], r)

    def test_host_stop_without_owner_stops_engine(self):
        s, a = self.call(self.A, "engine-start", "--device", "cpu")
        self.app.stop("test")
        self.assertFalse(agent.pid_alive(a["pid"]))
        self.assertIsNone(self.record(a["port"]))

    def test_exit_sweep_still_stops_everything(self):
        h, own = self.suite()
        s, a = self.call(self.A, "engine-start", "--device", "cpu")
        r = agent.run(["engine-stop", "--all", "--kind", "comfy"], home=self.home)
        self.assertIn(a["port"], r.get("stopped") or [], r)
        self.assertFalse(agent.pid_alive(a["pid"]))

    def test_guest_job_through_proxy_on_real_agent_engine(self):
        s, a = self.call(self.A, "engine-start", "--device", "cpu")
        body = {"prompt": {"1": {"class_type": "FakeWait", "inputs": {"seconds": 0.1}}}}
        s, r, _, h = req(a["proxy_port"], "POST", "/prompt", token=self.A, body=body)
        self.assertEqual(s, 200, r)
        self.assertGreaterEqual(r["number"], host.GUEST_NUMBER)
        q = wait_for(lambda: (req(a["port"], "GET", f"/history/{r['prompt_id']}")[1] or {}).get(r["prompt_id"]), 10)
        self.assertEqual(q["prompt"][3]["aihost_person"], self.st.find_client(self.A)["id"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
