"""Phase-1 admin page check in a real headless Edge (GPU off, a throwaway profile, killed after; no
window): the Engines tab shows who uses each engine ("Used by: you (AI Suite), Sam, Sara") and the
owner's Stop asks before stopping it for everyone; another computer's Stop only lets go ("Stop using
it?"). The page is a COPY of admin.html with a test driver appended, served by an in-process host with
the FAKE agent. Results come back through the host's store (prefs).

  D:\\ComfyUI_windows_portable\\python_embeded\\python.exe node\\tests\\test_phase1_admin_edge.py"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

from helpers import NODE, Env, host  # noqa: E402

EDGE = r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"
ERRS = ("<script>window.__errs=[];addEventListener('error',e=>__errs.push(String(e.message)));"
        "addEventListener('unhandledrejection',e=>__errs.push(String(e.reason)));</script>")
DRIVER = r"""
<script>
(async () => {
  const R = [], TOK = '%TOK%', OWNER = %OWNER%;
  const sleep = ms => new Promise(r => setTimeout(r, ms));
  const waitFor = async (fn, ms) => { const end = Date.now() + ms; while (Date.now() < end) { try { const v = fn(); if (v) return v; } catch (e) {} await sleep(100); } return null; };
  const ok = (name, cond, detail) => R.push({name, ok: !!cond, detail: String(detail == null ? '' : detail)});
  try {
    await waitFor(() => !$('#tabs').hidden, 8000);
    view('engines');
    const rows = await waitFor(() => { const r = [...document.querySelectorAll('.row')]; return r.length >= 2 ? r : null; }, 8000);
    const txt = rows ? rows.map(r => r.innerText).join(' || ') : main.innerText;
    const img = rows && rows.find(r => /port %PORT%/.test(r.innerText));
    if (OWNER) {
      ok('owner: the image engine says who uses it', img && /Used by: you \(AI Suite\), Sara, Sam/.test(img.innerText), txt);
      const chat = rows && rows.find(r => /Chat \(Ollama\)/.test(r.innerText));
      ok("owner: the host's chat engine says what holds it", chat && /Used by: you \(Bootleg Claude\)/.test(chat.innerText), txt);
      const b = img && img.querySelector('button[data-act="engine-stop"]');
      if (b) b.click();
      await sleep(100);
      // (A Stop here ends the owner's own programs' work too: the AI Suite's window, Bootleg Claude's chat.)
      ok('owner: Stop asks first, naming the others', b && b.textContent === 'Sara, Sam and the AI Suite are using it — stop it for everyone?', b && b.textContent);
      const cb = chat && chat.querySelector('button[data-act="engine-stop"]');
      if (cb) cb.click();
      await sleep(100);
      ok('owner: Stop on the chat engine names Bootleg Claude', cb && cb.textContent === 'Bootleg Claude is using it — stop it for everyone?', cb && cb.textContent);
    } else {
      ok('guest: sees the owner, itself, and the other computer without its name',
         img && /Used by: the host’s owner \(AI Suite\), you, another computer/.test(img.innerText) && !/Sam/.test(img.innerText),
         img && img.innerText);
      const b = img && img.querySelector('button[data-act="engine-stop"]');
      if (b) b.click();
      await sleep(100);
      ok('guest: Stop only lets go of its own use', b && b.textContent === 'Stop using it?', b && b.textContent);
      if (b) b.click();
      const t = await waitFor(() => /Done/.test($('#toast').textContent) ? $('#toast').textContent : null, 5000);
      ok('guest: the toast says it keeps running for the others (Sam still uses it)',
         t === 'Done — it keeps running for the others using it.', t);
    }
  } catch (e) { ok('driver crashed', false, e && e.stack); }
  ok('no page errors / unhandled rejections', !window.__errs.length, window.__errs.join(' | '));
  await fetch('/v1/store/prefs', {method: 'PUT', headers: {Authorization: 'Bearer %OWN%'}, body: JSON.stringify(R)});
})();
</script>
"""


@unittest.skipUnless(os.path.isfile(EDGE), "Microsoft Edge isn't installed here")
class AdminEngines(unittest.TestCase):
    def setUp(self):
        self.env = Env(KEEP_WARM_S=30)
        self.ui = tempfile.mkdtemp(prefix="aihost_ui_")
        self.saved_ui = host.UI_DIR
        self.A = self.env.pair("Sara", "10.0.0.31")
        self.B = self.env.pair("Sam", "10.0.0.32")
        self.env.fake.live.add(990001)
        self.env.fake(["engine-start", "--device", "gpu0", "--lease-pid", "990001", "--lease-role", "owner",
                       "--lease-by", "suite"])
        for tok in (self.A, self.B):
            s, j = self.env.agent(tok, "engine-start", "--device", "gpu0")
            self.assertTrue(j.get("ok"), j)
            self.port = j["port"]
        s, j = self.env.agent(self.env.own, "engine-start", "--kind", "ollama")
        self.assertTrue(j.get("ok"), j)
        self.env.fake.live.add(990002)                    # Bootleg Claude uses the same chat engine
        self.env.fake(["engine-start", "--kind", "ollama", "--device", j["device"], "--lease-pid", "990002",
                       "--lease-role", "owner", "--lease-by", "bootleg", "--lease-label", "Bootleg Claude"])

    def tearDown(self):
        host.UI_DIR = self.saved_ui
        self.env.close()
        shutil.rmtree(self.ui, ignore_errors=True)

    def run_page(self, tok: str, owner: bool) -> list:
        with open(os.path.join(NODE, "host_ui", "admin.html"), encoding="utf-8") as f:
            page = f.read()
        drv = (DRIVER.replace("%TOK%", tok).replace("%OWNER%", "true" if owner else "false")
               .replace("%OWN%", self.env.own).replace("%PORT%", str(self.port)))
        page = page.replace("<head>", "<head>" + ERRS, 1).replace("</body>", drv + "</body>", 1)
        with open(os.path.join(self.ui, "admin.html"), "w", encoding="utf-8") as f:
            f.write(page)
        host.UI_DIR = self.ui
        res = os.path.join(self.env.st.store_dir, "prefs.txt")
        if os.path.isfile(res):
            os.remove(res)
        profile = tempfile.mkdtemp(prefix="aihost_edge_")
        edge = subprocess.Popen([EDGE, "--headless", "--disable-gpu", "--no-first-run", "--no-default-browser-check",
                                 "--disable-extensions", "--disable-sync", "--disable-background-networking",
                                 "--disable-component-update", "--mute-audio", f"--user-data-dir={profile}",
                                 f"http://127.0.0.1:{self.env.port}/admin?token={tok}"],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            end = time.time() + 60
            while time.time() < end and not os.path.isfile(res):
                time.sleep(0.1)
            time.sleep(0.3)
            self.assertTrue(os.path.isfile(res), "the page's driver finished")
            with open(res, encoding="utf-8") as f:
                return json.load(f)
        finally:
            subprocess.run(["taskkill", "/PID", str(edge.pid), "/T", "/F"], capture_output=True)   # (only the Edge started here)
            try:
                edge.wait(5)
            except subprocess.TimeoutExpired:
                pass
            time.sleep(0.5)
            shutil.rmtree(profile, ignore_errors=True)

    def test_owner_and_guest_views(self):
        for tok, owner in ((self.env.own, True), (self.A, False)):
            for r in self.run_page(tok, owner):
                with self.subTest(r["name"]):
                    self.assertTrue(r["ok"], r["detail"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
