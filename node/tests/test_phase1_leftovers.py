"""Regression tests for the phase 0-1 leftovers fixed in the phase-2 round (share01_fix_reports.md):

  RETEST 1 N1  a fractional keep_alive (0.5, 0.9 - Ollama reads a JSON number as whole seconds, so 0)
               no longer gets past the unload shield, and a guest's tiny keep_alive is lifted while
               someone else uses the model
  RETEST 1 N2  an engine that honours max_items but ignores offset doesn't make the guest's history
               clear loop on the same page
  RETEST 1 N3  a guest alone on an engine, with its own ComfyUI tab open, is told nobody else uses it
  RETEST 3 M2  the fake agent stops an adopted ComfyUI like any other; only the Ollama app is kept

  D:\\ComfyUI_windows_portable\\python_embeded\\python.exe node\\tests\\test_phase1_leftovers.py [-v]

In-process host servers on throwaway homes with the FAKE agent and fake engines; nothing real runs."""
from __future__ import annotations

import os
import sys
import threading
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

from helpers import WSClient, host, prompt, req, wait_for  # noqa: E402
from fake_agent import FakeAgent  # noqa: E402
import test_phase1_host as p1  # noqa: E402  (its Base only; its tests aren't collected here)


class N1FractionalKeepAlive(p1.Base):
    def setUp(self):
        super().setUp()
        s, _, _, _ = req(self.P, "GET", "/ollama/api/tags", token=self.OWN)
        self.assertEqual(s, 200)
        self.oll = self.fake.server(self.app._ollama_port)

    def chat(self, tok, model, msg="hi", **kw):
        body = {"model": model, "messages": [{"role": "user", "content": msg}] if msg else []}
        body.update(kw)
        return req(self.P, "POST", "/ollama/api/chat", token=tok, body=body, timeout=30)

    def test_numbers_cut_to_whole_seconds_like_ollama(self):
        for v, want in ((0.5, 0.0), (0.9, 0.0), (1.7, 1.0), ("0.9", 0.0), (-0.5, -0.5), (2, 2.0), (float("nan"), None),
                        (True, None)):
            self.assertEqual(host._dur_seconds(v), want, v)

    def test_fractional_unload_shielded_and_tiny_keep_alive_lifted(self):
        self.oll.answer_seconds = 1.0
        t = threading.Thread(target=lambda: self.chat(self.A, "qwen3:8b"), daemon=True)
        t.start()
        self.assertTrue(wait_for(lambda: self.app.chat_others("qwen3:8b", "x"), 5))
        n0 = len(self.oll.posts("/api/chat"))
        for ka in (0.5, 0.9):
            s, j, _, _ = self.chat(self.B, "qwen3:8b", msg=None, keep_alive=ka)
            self.assertEqual((s, j.get("done_reason")), (200, "unload"), (ka, j))
        self.assertEqual(len(self.oll.posts("/api/chat")), n0, "no unload reached Ollama")
        # a real answer asked with keep_alive 0.9 (0 to Ollama: unload when idle) keeps the model a while
        s, _, _, _ = self.chat(self.B, "qwen3:8b", keep_alive=0.9)
        self.assertEqual(s, 200)
        self.assertEqual(self.oll.posts("/api/chat")[-1].get("keep_alive"), host._dur_text(host.CHAT_RECENT))
        s, _, _, _ = self.chat(self.B, "qwen3:8b", keep_alive="1ms")
        self.assertEqual(self.oll.posts("/api/chat")[-1].get("keep_alive"), host._dur_text(host.CHAT_RECENT))
        t.join(10)


class N2HistoryWithoutOffset(p1.Base):
    TUN = {"KEEP_WARM_S": 30}

    def test_history_clear_ends_when_pages_repeat(self):
        j = self.start(self.A)
        port, door = j["port"], j["proxy_port"]
        eng = self.fake.server(port)
        eng.flags["ignore_offset"] = True          # (an older ComfyUI: max_items honoured, offset not)
        big = {"prompt": prompt(0.01), "extra_data": {"extra_pnginfo": {"workflow": "x" * 2500}}}
        owner = [req(port, "POST", "/prompt", body=big)[1]["prompt_id"] for _ in range(4)]
        for _ in range(3):
            req(door, "POST", "/api/prompt", token=self.A, body={"prompt": prompt(0.01)})
        b = req(door, "POST", "/api/prompt", token=self.B, body={"prompt": prompt(0.01)})[1]["prompt_id"]
        self.assertTrue(eng.wait_idle(10))
        host.ENGINE_READ_MAX = 6000                 # (the whole history is more than this)
        n0 = len(eng.seen("GET", "/history"))
        t0 = time.time()
        s, _, _, _ = req(door, "POST", "/history", token=self.A, body={"clear": True}, timeout=20)
        self.assertEqual(s, 200)
        self.assertLess(time.time() - t0, 5)
        got = eng.seen("GET", "/history")[n0:]
        self.assertTrue(any("max_items=" in r[1] and "offset=" in r[1] for r in got), "read in pages")
        self.assertLess(len(got), 30, "no loop on the same page")
        for pid in owner + [b]:
            self.assertIn(pid, eng.history, "nobody else's finished pictures are touched")


class N3OthersUsing(p1.Base):
    TUN = {"KEEP_WARM_S": 30, "REF_TTL": 300}

    def test_own_open_tab_isnt_someone_else(self):
        j = self.start(self.A)
        port, door = j["port"], j["proxy_port"]
        w = WSClient(door, "/ws?clientId=a1", self.A)
        try:
            self.assertEqual(w.status, 101)
            s, ans = self.env.agent(self.A, "engine-stop", "--port", port)
            self.assertEqual(s, 200, ans)
            self.assertEqual((ans["still_running"], ans["others_using"]), (True, False), ans)
        finally:
            w.close()
        # another computer's open tab does count
        self.start(self.A)
        w = WSClient(door, "/ws?clientId=b1", self.B)
        try:
            self.assertEqual(w.status, 101)
            s, ans = self.env.agent(self.A, "engine-stop", "--port", port)
            self.assertEqual(ans["others_using"], True, ans)
        finally:
            w.close()


class M2FakeAgentAdopted(unittest.TestCase):
    def setUp(self):
        self.fa = FakeAgent()
        self.fa.live.add(990101)

    def tearDown(self):
        self.fa.close_all()

    def _adopted(self, kind, device):
        a = self.fa(["engine-start", "--kind", kind, "--device", device, "--lease-pid", "990101",
                     "--lease-role", "owner", "--lease-by", "suite"])
        self.fa.engines[a["port"]]["adopted"] = True
        return a

    def test_adopted_comfy_stopped_ollama_app_kept(self):
        c = self._adopted("comfy", "gpu0")
        o = self._adopted("ollama", "gpu1")
        r = self.fa(["engine-release", "--lease", c["lease"]])
        self.assertEqual((r["stopped"], r.get("kept")), ([c["port"]], None), r)
        r = self.fa(["engine-release", "--lease", o["lease"]])
        self.assertEqual((r["stopped"], r.get("kept")), ([], [o["port"]]), r)
        self.assertIn(o["port"], self.fa.running("ollama"))
        # the sweep: an adopted ComfyUI whose holder is gone is stopped; the Ollama app never
        c2 = self._adopted("comfy", "gpu0")
        self.fa.live.discard(990101)
        r = self.fa(["engine-sweep"])
        self.assertEqual(r["stopped"], [c2["port"]], r)
        self.assertIn(o["port"], self.fa.running("ollama"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
