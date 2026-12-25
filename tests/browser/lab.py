"""Test bench: a throwaway Chromium with the extension in it, and the little shop in site/.

The panel is opened as a tab of its own (panel.html?tab=<id>), working on another tab: a real side
panel can't be opened by a script. Uses a copy of prefs.json, so nobody's settings change."""
import functools, http.server, json, os, sys, tempfile, threading, time
from playwright.sync_api import sync_playwright
HERE = os.path.dirname(os.path.abspath(__file__))
APP = os.path.dirname(os.path.dirname(HERE))
sys.path.insert(0, APP)
import browser_setup  # noqa: E402
ID = browser_setup.extension_id()


class Quiet(http.server.SimpleHTTPRequestHandler):
    def do_GET(self):
        if "slow" in self.path:
            time.sleep(1.5)
        super().do_GET()

    def log_message(self, *a):
        pass


def serve():
    s = http.server.ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(Quiet, directory=os.path.join(HERE, "site")))
    threading.Thread(target=s.serve_forever, daemon=True).start()
    return f"http://localhost:{s.server_port}"


class Lab:
    def __init__(self, headless=True, node="mac", model=None, effort="low"):
        """node="" : no helper and no model; the panel talks to a stand-in (window.HOST in the panel:
        .got = what the panel sent, .say(message) = what the helper would send)."""
        prefs = os.path.join(tempfile.mkdtemp(), "prefs.json")
        try:
            base = json.load(open(os.path.join(APP, "prefs.json"), encoding="utf-8"))
        except OSError:
            base = {}
        base.update(browser_host=node, browser_effort=effort, browser_model={node: model} if model else {})
        json.dump(base, open(prefs, "w"))
        self.site = serve()
        self.pw = sync_playwright().start()
        self.ctx = self.pw.chromium.launch_persistent_context(
            tempfile.mkdtemp(), headless=headless, channel=(os.environ.get("LAB_BROWSER") or "chromium"), viewport={"width": 1100, "height": 800},
            args=[f"--disable-extensions-except={APP}/browser_ext", f"--load-extension={APP}/browser_ext"],
            env={**os.environ, "PREFS_FILE": prefs, "TUNNEL_LOCAL_PORT": ""})
        self.errors = []
        if not node:
            self.ctx.add_init_script("""if (location.protocol === 'chrome-extension:' && location.pathname === '/panel.html') {
              const on = [], got = [];
              window.HOST = { got, say: (m) => on.forEach((f) => f(m)) };
              chrome.runtime.connectNative = () => ({ onMessage: { addListener: (f) => on.push(f) }, onDisconnect: { addListener() {} }, disconnect() {},
                postMessage: (m) => { got.push(m); if (m.type === 'hello') setTimeout(() => HOST.say({ type: 'state', error: '', host: 'x', host_label: 'Test host', hosts: [], models: [], effort: 'low', using: { tag: 't', name: 'Stand-in', loaded: true, vision: true, tools: true } }), 20); } });
            }""")

    def open(self, url="/"):
        page = self.ctx.new_page()
        page.goto(self.site + url if url.startswith("/") else url)
        sw = self.ctx.service_workers[0] if self.ctx.service_workers else self.ctx.wait_for_event("serviceworker")
        page.bring_to_front()
        tab = sw.evaluate("async()=>(await chrome.tabs.query({active:true,currentWindow:true}))[0].id")
        return page, tab

    def panel(self, tab):
        p = self.ctx.new_page()
        p.on("console", lambda m: self.errors.append(m.text) if m.type == "error" else None)
        p.on("pageerror", lambda e: self.errors.append(str(e)))
        p.set_viewport_size({"width": 400, "height": 800})
        p.goto(f"chrome-extension://{ID}/panel.html?tab={tab}")
        return p

    def close(self):
        self.ctx.close()
        self.pw.stop()
