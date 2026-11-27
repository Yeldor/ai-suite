"""Host settings: bring up a host's server (node/host.py) on demand and give the AI Suite
the address of its admin page.

  LocalHostServer  this computer's host server. Started only when the user opens Host
                   settings or ticks "Share this computer on my network", with
                   --parent-pid <the Suite>, so it never outlives the Suite. It listens on
                   127.0.0.1 unless sharing is on (then 0.0.0.0, private networks only —
                   host.py refuses everyone else).
  SshHostServer    an ssh host (the Mac Studio). Its host server may keep running there:
                   if its hello doesn't answer it is started on the host's 127.0.0.1
                   (nohup), reached through an ssh tunnel, and the owner key is read with
                   host.py --print-admin-token over ssh. One still running older code after
                   new files were copied there is stopped (its own /v1/shutdown, from the
                   host's 127.0.0.1, "if idle"; its process must have ended - while it still
                   runs, no new one is started beside it, also after this Suite was restarted:
                   then host.json's pid and its "stopping" line in host.log tell; the message
                   names an update only when this Suite asked it to close for one) and started
                   again - unless a card is
                   in use through it (or that can't be told), it listens on more than
                   127.0.0.1, or it was already restarted once for these files.

admin_url() is http://127.0.0.1:<port>/admin?token=<owner key>; the page keeps the key in
sessionStorage and strips it from the address bar. Nothing here polls: every call is the
user's click. Messages are plain English; details go to compute_nodes' log.
"""
from __future__ import annotations

import os
import re
import subprocess
import tempfile
import threading
import time
import urllib.parse

import compute_nodes as cn

_log = cn._log
_NO_WINDOW = 0x08000000 if os.name == "nt" else 0              # CREATE_NO_WINDOW
_NEW_GROUP = 0x00000200 if os.name == "nt" else 0              # CREATE_NEW_PROCESS_GROUP
START_WAIT = 40.0                   # seconds for a host server to print its ready line
STOP_WAIT = 200.0                   # seconds a host server gets to hand back its engines and end
#                                     (suite.HOST_STOP_WAIT is the same)
CLOSING_GUARD = 600.0               # after "still closing down": how long no new server is started beside the
#                                     old one while its process runs (then one is: a stuck process, or its
#                                     pid now another program's, must not block Host settings for good)

# "Is process p still running?" as the host itself checks it (part of the one-line programs sent
# over ssh; needs os imported). Windows: OpenProcess, never os.kill(pid, 0) - that sends Ctrl+C
# there. Elsewhere os.kill(pid, 0); an exited process its parent hasn't collected yet (a zombie,
# "Z": a server the Mac's own Suite started, say) still answers that, so ps tells (and when ps
# can't, it counts as running).
_ALIVE_PY = ("def alive(p):\n"
             " if os.name=='nt':\n"
             "  import ctypes as c\n"
             "  from ctypes import wintypes as w\n"
             "  k=c.WinDLL('kernel32',use_last_error=True)\n"
             "  k.OpenProcess.restype=w.HANDLE\n"
             "  k.OpenProcess.argtypes=[w.DWORD,w.BOOL,w.DWORD]\n"
             "  k.GetExitCodeProcess.argtypes=[w.HANDLE,c.POINTER(w.DWORD)]\n"
             "  k.CloseHandle.argtypes=[w.HANDLE]\n"
             "  x=k.OpenProcess(0x1000,False,p)\n"
             "  if not x:\n"
             "   return c.get_last_error()==5\n"
             "  try:\n"
             "   e=w.DWORD()\n"
             "   return bool(k.GetExitCodeProcess(x,c.byref(e))) and e.value==259\n"
             "  finally:\n"
             "   k.CloseHandle(x)\n"
             " try:\n"
             "  os.kill(p,0)\n"
             " except PermissionError:\n"
             "  return True\n"
             " except OSError:\n"
             "  return False\n"
             " try:\n"
             "  import subprocess as sp\n"
             "  s=sp.run(['ps','-o','stat=','-p',str(p)],stdin=sp.DEVNULL,capture_output=True,timeout=10)\n"
             "  return not (s.returncode==0 and s.stdout.decode('utf-8','replace').strip().startswith('Z'))\n"
             " except Exception:\n"
             "  return True\n")


def _hello(url: str, timeout: float = 2.5) -> dict | None:
    """GET <url>/v1/hello -> the answer, or None when nothing (or not a host server) answers."""
    r = cn.HttpTransport(url, None, label="the host").hello(timeout=timeout)
    if r.get("error") or r.get("app") != "ai-host":
        return None
    return r


def _post_shutdown(url: str, token: str) -> bool:
    """Ask a host server to stop (owner key; host.py only takes this from its own computer)."""
    r = cn.HttpTransport(url, token, label="the host").call("POST", "/v1/shutdown", {}, timeout=10)
    return bool(r.get("ok"))


def _clean_env() -> dict:
    env = dict(os.environ, PYTHONIOENCODING="utf-8")
    for k in ("PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV", "__PYVENV_LAUNCHER__"):
        env.pop(k, None)                # the Suite's own venv must not leak into ComfyUI's Python
    return env


# ------------------------------------------------------------------------------ this computer
class LocalHostServer:
    """This computer's host server (node/host.py), run with ComfyUI's own Python."""

    def __init__(self, python: str | None, agent_dir: str, home: str | None = None,
                 port: int = cn.HOST_PORT, discovery_port: int | None = None, parent_pid: int | None = None,
                 label: str = "This computer"):
        self.python = python
        self.host_py = os.path.join(agent_dir or cn.NODE_DIR, "host.py")
        self.home = home
        self.port = int(port or cn.HOST_PORT)
        self.discovery_port = discovery_port            # None = host.py's default (47801)
        self.parent_pid = os.getpid() if parent_pid is None else parent_pid
        self.label = label
        self.proc = None                # our Popen (None when a server we didn't start is used)
        self.listen = None              # what it listens on ("127.0.0.1" / "0.0.0.0")
        self.host_id = None
        self.token = None
        self._out = None                # its stdout file (the ready line)
        self._lock = threading.RLock()

    @classmethod
    def for_node(cls, node, **kw) -> "LocalHostServer":
        t = node.transport
        return cls(t.python, t.agent_dir, t.home, label=node.label, **kw)

    @property
    def base(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def ours(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def running(self) -> bool:
        h = _hello(self.base)
        return bool(h) and (not self.host_id or h.get("host_id") == self.host_id)

    def _py(self) -> str:
        """ComfyUI's own Python when this computer has one, else this app's (host.py is standard library
        only: a computer without ComfyUI can still share chat, and its Host settings say pictures need it)."""
        return self.python if self.python and os.path.isfile(self.python) else cn.own_python()

    def _cmd(self, *extra) -> list:
        return ([self._py(), self.host_py] + (["--home", self.home] if self.home else []) + list(extra))

    def _check(self):
        if not os.path.isfile(self.host_py):
            return "This copy of AI Suite is missing its host server (node/host.py)."
        return None

    def admin_token(self):
        """(ok, owner key or plain message). host.py --print-admin-token (makes one on first use)."""
        with self._lock:
            if self.token:
                return True, self.token
            bad = self._check()
            if bad:
                return False, bad
            code, out, err = cn._run_capture(self._cmd("--print-admin-token"), 60,
                                             cwd=os.path.dirname(self.host_py), env=_clean_env())
            ans = cn._last_json(out) or {}
            if not ans.get("token"):
                _log(f"local host --print-admin-token: code={code} {ans} {err[-800:]}")
                return False, ans.get("error") or "Couldn't read this computer's host key."
            self.token, self.host_id = ans["token"], ans.get("host_id") or self.host_id
            return True, self.token

    def ensure(self, share: bool = False, timeout: float = START_WAIT):
        """Make sure the server answers, listening on the network only when share is on.
        A server we started with the other setting is restarted. (ok, message)."""
        want = "0.0.0.0" if share else "127.0.0.1"
        with self._lock:
            bad = self._check()
            if bad:
                return False, bad
            if self.ours() and self.listen == want and self.running():
                return True, "running"
            if self.ours():
                # Other listen setting: start it again - stopped properly first (the server hands
                # back the engines it held for other computers), not ended after a short wait.
                self.stop(timeout=STOP_WAIT)
            ok, tok = self.admin_token()                 # also learns host_id (to recognise it)
            if not ok:
                return False, tok
            h = _hello(self.base)
            if h and h.get("host_id") == self.host_id:
                # Already running on this home, started outside this Suite: use it as it is
                # (never stopped from here), and say so when its network setting isn't `share`.
                self.listen = None
                return True, self._outside_note(share) or "running"
            if h:
                return False, (f"Another host server is using port {self.port} on this computer. "
                               "Close it and try again.")
            return self._start(want, timeout)

    def _shared_now(self):
        """Is the server answering here listening on the network? True / False / None (couldn't
        tell). Asks its settings with the owner key."""
        if not self.token:
            return None
        r = cn.HttpTransport(self.base, self.token, label="this computer's host server").call(
            "GET", "/v1/settings", timeout=5)
        v = r.get("shared_on_network")
        if not isinstance(v, bool):
            _log(f"local host settings: no shared_on_network in {str(r)[:200]}")
            return None
        return v

    def _outside_note(self, share: bool):
        """For a server started outside this Suite: a plain note when its network setting isn't
        `share` (None when it is)."""
        shared = self._shared_now()
        if share and shared is False:
            return ("This computer's host server is already running, started outside AI Suite, and it only "
                    "answers this computer — so it isn't shared on your network. Close that host server, "
                    "then untick Share and tick it again.")
        if share and shared is None:
            return ("This computer's host server was already running (started outside AI Suite); it keeps its "
                    "own network setting until it is closed.")
        if not share and shared:
            return ("This computer's host server was started outside AI Suite and stays shared on your network "
                    "until it is closed.")
        return None

    def outside_note(self, share: bool):
        """A server answering for this home that this Suite didn't start: a plain note when its
        network setting isn't `share`. None when it is, when it's ours, or when nothing answers."""
        with self._lock:
            if self.ours() or self._check():
                return None
            h = _hello(self.base)
            if not h:
                return None
            ok, _tok = self.admin_token()
            if not ok or h.get("host_id") != self.host_id:
                return None
            return self._outside_note(share)

    def _start(self, listen: str, timeout: float):
        fd, path = tempfile.mkstemp(prefix="aihost-", suffix=".out")
        args = ["--listen", listen, "--port", str(self.port), "--parent-pid", str(self.parent_pid)]
        if self.discovery_port is not None:
            args += ["--discovery-port", str(self.discovery_port)]
        try:
            with os.fdopen(fd, "wb") as out:
                self.proc = subprocess.Popen(self._cmd(*args), stdout=out, stderr=subprocess.STDOUT,
                                             stdin=subprocess.DEVNULL, cwd=os.path.dirname(self.host_py),
                                             env=_clean_env(), creationflags=_NO_WINDOW | _NEW_GROUP)
        except OSError as e:
            _log(f"local host start: {e}")
            self._forget_out(path)
            self.proc = None
            return False, f"Couldn't start this computer's host server ({e.strerror or e})."
        self._out = path
        deadline = time.time() + timeout
        ans = None
        while time.time() < deadline:
            try:
                with open(path, encoding="utf-8", errors="replace") as f:
                    ans = cn._last_json(f.read())
            except OSError:
                ans = None
            if ans is not None or self.proc.poll() is not None:
                break
            time.sleep(0.25)
        if ans is None and self.proc.poll() is not None:
            try:
                with open(path, encoding="utf-8", errors="replace") as f:
                    ans = cn._last_json(f.read())
            except OSError:
                ans = None
        if ans and ans.get("ok"):
            self.listen = ans.get("listen") or listen
            self.port = int(ans.get("port") or self.port)
            self.host_id = ans.get("host_id") or self.host_id
            _log(f"local host server started: pid {self.proc.pid} listen {self.listen}:{self.port}")
            return True, "started"
        proc, self.proc = self.proc, None
        if proc.poll() is None:              # never said it was ready: ours, so it is stopped
            _log("local host server didn't report ready; stopping it")
            proc.terminate()
            try:
                proc.wait(10)
            except subprocess.TimeoutExpired:
                proc.kill()
        self._forget_out(path)
        if ans and ans.get("already_running"):
            # Started on this home elsewhere a moment ago: use that one.
            try:
                self.port = int(ans.get("port") or self.port)
            except (TypeError, ValueError):
                pass
            self.listen = None
            return (True, "running") if self.running() else (False, ans.get("error") or "It didn't answer.")
        _log(f"local host server failed to start: {ans}")
        return False, (ans or {}).get("error") or "This computer's host server didn't start."

    def _forget_out(self, path=None) -> None:
        path = path or self._out
        if path == self._out:
            self._out = None
        if path:
            try:
                os.remove(path)
            except OSError:
                pass

    def admin_url(self):
        """(ok, the admin page's address with the owner key, or a plain message)."""
        ok, tok = self.admin_token()
        if not ok:
            return False, tok
        return True, f"{self.base}/admin?" + urllib.parse.urlencode({"token": tok})

    def stop(self, timeout: float = 15.0) -> None:
        """Stop the server if this Suite started it (politely first: it then stops the engines
        other computers started through it). One we didn't start is left alone."""
        with self._lock:
            proc, self.proc = self.proc, None
            if proc is None:
                return
            if proc.poll() is None:
                try:
                    if self.token:
                        _post_shutdown(self.base, self.token)
                except Exception as e:  # noqa: BLE001
                    _log(f"local host shutdown request: {e}")
                try:
                    proc.wait(timeout)
                except subprocess.TimeoutExpired:
                    _log("local host server didn't stop when asked; ending it")
                    proc.terminate()
                    try:
                        proc.wait(5)
                    except subprocess.TimeoutExpired:
                        proc.kill()
            self.listen = None
            self._forget_out()


# ------------------------------------------------------------------------------ ssh hosts
class SshHostServer:
    """The host server on an ssh host (the Mac). It may keep running there; this computer
    reaches it through an ssh tunnel to the host's 127.0.0.1:<port>."""

    def __init__(self, node, local_port: int | None = None, remote_port: int = cn.HOST_PORT):
        self.node = node
        self.t = node.transport
        self.remote_port = int(remote_port)
        self.local_port = int(local_port or node.cfg.get("host_tunnel_port") or 47810)
        self.home = node.cfg.get("home") or "~/ai-host"
        self.token = None
        self.host_id = None
        self.tunnel = None
        self.started_here = False
        self.remote_home = None         # the host server's folder there, as host.py names it (--print-admin-token)
        self._code_for = None           # this install's helper files (digest) the server there was checked against
        self._restarted_for = None      # the code stamp it was last restarted for (never twice for the same one)
        self._closing_pid = None        # the old server's pid after "still closing down" (until it has ended,
        #                                 or a server answers hello: ensure)
        self._closing_at = 0.0          # when that was said
        self._closing_update = False    # this Suite asked it to close, to load an update (the message says so)
        self._lock = threading.RLock()

    @property
    def base(self) -> str:
        return f"http://127.0.0.1:{self.local_port}"

    def _local_digest(self):
        """The digest of this install's helper files (what ensure_agent copies), or None."""
        try:
            return self.t._local_hash(cn.agent_files())[0]
        except Exception as e:  # noqa: BLE001
            _log(f"helper files digest: {type(e).__name__}: {e}")
            return None

    def _remote_code(self):
        """What hello's "code" is for the files deployed on the host: the deployed host.py's own
        code_stamp() (so it stays right when its CODE_FILES grow). None when it can't be read."""
        # (The folder goes on sys.path by hand: an embedded Python's ._pth file leaves it out.)
        cmd = (f"cd {cn._shq_path(self.t.agent_dir)} && "
               + self._py("import os,sys;sys.path.insert(0,os.getcwd());import host;"
                          "print('AIHOST-CODE '+str(host.code_stamp()))"))
        c, out, err = self.t.exec(cmd, timeout=60)
        found = re.findall(r"AIHOST-CODE ([0-9a-f]{6,64})", out or "")
        if not found:
            _log(f"ssh host code stamp on {self.node.id}: code={c} {(out or '')[-300:]} {(err or '')[-800:]}")
            return None
        return found[-1]

    def _stop_remote(self, wait: float = STOP_WAIT):
        """Ask the host server there to stop (owner key, sent from the host's own 127.0.0.1 - the
        key goes over ssh's standard input, never on a command line) and wait until its hello
        stops answering and its process (host.json's pid) has ended - it hands its engines back
        and writes host.json on the way out, so a new one must not start before - at most `wait` s.
        Not when:
          - it listens on anything but 127.0.0.1 (started with its own network setting outside
            this Suite, which only ever starts it on 127.0.0.1 - a restart from here would take
            it off the network): "kept";
          - another computer is using one of its cards, or an engine start is under way through
            it, right now (a lease, or host.py's "starts_under_way" count for a start that hasn't
            reached the agent's lease yet: that use would end with it), or that can't be told (no
            engines list, an error, a slow answer): "busy". It is checked again on the next open.
            The shutdown itself says {"if_idle": true}: a server that knows it refuses (409) when
            such a use began after that check - "busy" too (older servers ignore it).
        "stopped" / "kept" / "busy" / "failed", or "closing": it took the shutdown but its
        process (host.json's pid; a zombie counts as ended) is still running after the wait - that
        pid is kept (_closing_pid), so no new server starts beside it (_still_closing)."""
        home = self.remote_home if isinstance(self.remote_home, str) and self.remote_home else None
        # (The folder goes in as hex: no quote or backslash for any shell on the way to mangle.)
        home_expr = f"bytes.fromhex('{home.encode('utf-8').hex()}').decode('utf-8')" if home else "None"
        code = ("import json,os,sys,time,urllib.request as u,urllib.error as ue\n"
                "tok=sys.stdin.read().strip()\n"
                "o=u.build_opener(u.ProxyHandler({}))\n"
                f"b='http://127.0.0.1:{self.remote_port}'\n"
                "h={'Authorization':'Bearer '+tok,'Content-Type':'application/json'}\n"
                f"H={home_expr}\n"
                "def up():\n"
                " try:\n"
                "  o.open(b+'/v1/hello',timeout=3).read()\n"
                "  return True\n"
                " except Exception:\n"
                "  return False\n"
                + _ALIVE_PY +
                "d={}\n"
                "if H:\n"
                " try:\n"
                "  with open(os.path.join(H,'host.json'),encoding='utf-8') as f:\n"
                "   d=json.load(f)\n"
                " except Exception:\n"
                "  d={}\n"
                "if not isinstance(d,dict):\n"
                " d={}\n"
                # its listen setting: what it answers itself, else what it wrote in host.json
                "lis=None\n"
                "try:\n"
                " s=json.loads(o.open(u.Request(b+'/v1/settings',headers=h),timeout=20).read().decode())\n"
                " lis=s.get('listen') if isinstance(s,dict) else None\n"
                "except Exception:\n"
                " pass\n"
                "if not isinstance(lis,str):\n"
                " lis=d.get('listen') if isinstance(d.get('listen'),str) else None\n"
                "if lis is not None and lis!='127.0.0.1':\n"
                " print(json.dumps({'kept':'listen','listen':lis[:100]}))\n"
                " sys.exit(0)\n"
                # in use? (unknown counts as in use)
                "try:\n"
                " r=o.open(u.Request(b+'/v1/agent',data=json.dumps({'args':['engines']}).encode(),method='POST',headers=h),timeout=60)\n"
                " a=json.loads(r.read().decode())\n"
                " rows=a.get('engines') if isinstance(a,dict) else None\n"
                " if not isinstance(rows,list): raise ValueError('no engines list')\n"
                " used=[x.get('port') for x in rows if isinstance(x,dict) and x.get('alive',True) and ([g for g in x.get('guests') or [] if isinstance(g,dict)] or x.get('host_holds') or ('guests' not in x and x.get('proxy_port')) or [v for v in x.get('users') or [] if isinstance(v,dict) and v.get('by')=='host' and v.get('live') is not False])]\n"
                # an engine start under way through it that hasn't reached the agent's lease yet
                # (host.py's count; older servers don't send it)
                " s=a.get('starts_under_way')\n"
                " if (type(s) in (int,bool) and s>0) or (type(s) in (list,dict) and s): used.append('start')\n"
                "except Exception as e:\n"
                " print(json.dumps({'busy':'unknown','why':str(e)[:200]}))\n"
                " sys.exit(0)\n"
                "if used:\n"
                " print(json.dumps({'busy':used}))\n"
                " sys.exit(0)\n"
                "pid=d.get('pid')\n"
                "pid=pid if type(pid) is int and pid>0 and pid!=os.getpid() and alive(pid) else None\n"
                # if_idle: a server that knows it refuses (409) while a card is held or an engine
                # start is under way - closing the moment between the check above and this; older
                # servers ignore it (the check above still stands for them)
                "try:\n"
                " st=o.open(u.Request(b+'/v1/shutdown',data=json.dumps({'if_idle':True}).encode(),method='POST',headers=h),timeout=20).status\n"
                "except ue.HTTPError as e:\n"
                " st=e.code\n"
                " if st==409:\n"
                "  try:\n"
                "   w=e.read(4000).decode('utf-8','replace')\n"
                "  except Exception:\n"
                "   w=''\n"
                "  print(json.dumps({'busy':'refused','why':w[:300]}))\n"
                "  sys.exit(0)\n"
                "except Exception as e:\n"
                " st=str(e)[:200]\n"
                f"end=time.time()+{float(wait)}\n"
                "gone=not up()\n"
                "while st==200 and not gone and time.time()<end:\n"
                " time.sleep(1)\n"
                " gone=not up()\n"
                "while st==200 and gone and pid and alive(pid) and time.time()<end:\n"
                " time.sleep(0.5)\n"
                "left=bool(pid and alive(pid))\n"
                "print(json.dumps({'sent':st,'gone':gone and not left,'pid':pid,'still_running':left}))")
        # (settings 20 s + engines 60 s + shutdown 20 s + the wait, with room to spare)
        c, out, err = self.t.exec(self._py(code), timeout=wait + 120, stdin=(self.token or "").encode())
        ans = cn._last_json(out) or {}
        if ans.get("kept"):
            _log(f"host server on {self.node.id} runs older code; not restarted: it listens on "
                 f"{ans.get('listen')!r}, a setting it was started with outside this Suite")
            return "kept"
        if ans.get("busy"):
            if ans["busy"] == "unknown":
                _log(f"host server on {self.node.id} runs older code; not restarted: couldn't tell whether "
                     f"a card is in use through it ({ans.get('why')})")
            elif ans["busy"] == "refused":
                _log(f"host server on {self.node.id} runs older code; not restarted: it refused to stop because "
                     f"a card is in use or an engine start is under way through it (409: {ans.get('why')})")
            else:
                busy = ans["busy"] if isinstance(ans["busy"], list) else [ans["busy"]]
                ports = [p for p in busy if p != "start"]
                why = ([f"in use on ports {ports}"] if ports else []) + (
                    ["an engine start is under way through it"] if "start" in busy else [])
                _log(f"host server on {self.node.id} runs older code; not restarted: {'; '.join(why) or busy}")
            return "busy"
        if ans.get("gone"):
            _log(f"host server on {self.node.id} stopped to load the new code (asked: {ans.get('sent')}; "
                 f"pid {ans.get('pid')} ended)")
            self._closing_pid = None
            return "stopped"
        if ans.get("sent") == 200 and ans.get("still_running"):
            # It took the shutdown (its hello may already be gone) but its process outlived the
            # wait: neither it nor a new one can be used until it has ended (ensure checks that
            # process before it starts one: _still_closing).
            _log(f"host server on {self.node.id} is still closing down to load the new code: pid "
                 f"{ans.get('pid')} still running after {wait:.0f} s")
            pid = ans.get("pid")
            self._closing_pid = pid if type(pid) is int and pid > 0 else None
            self._closing_at = time.time()
            self._closing_update = True      # (asked here, for an update: _closing_msg says so)
            return "closing"
        _log(f"host server on {self.node.id} didn't stop to load the new code: code={c} {ans} {(err or '')[-500:]}")
        return "failed"

    def _fresh_code(self, h: dict, timeout: float):
        """A host server already running there keeps the code it started with, also after new
        files are copied: when its hello's "code" isn't the one the deployed files give, stop it
        and start it again. (ok, message, current): ok with the old server when it can't be
        restarted now; current False then (ensure checks again next time). Never restarted twice
        for the same stamp: one that still reports another code after a restart for it (a server
        started from another folder, say) is used as it is."""
        want = self._remote_code()
        have = h.get("code") if isinstance(h, dict) else None
        if not want or have == want:
            return True, "running", True     # (can't tell: logged, not asked again for these files)
        if want == self._restarted_for:
            _log(f"host server on {self.node.id} still runs code {have} after it was restarted for {want}; "
                 "not restarted again")
            return True, "running", True
        _log(f"host server on {self.node.id} runs code {have}, the files there are {want}: restarting it")
        ok, msg = self._remote_token()
        if not ok:
            return False, msg, False
        how = self._stop_remote()
        if how == "closing":
            self.close()                     # (its tunnel led to the server that is going away)
            return False, self._closing_msg(), False
        if how != "stopped":
            return True, "running", False    # (keeps running the older code for now)
        self.close()                         # (its tunnel led to the old server)
        ok, msg = self._remote_start(timeout)
        if ok:
            self._restarted_for = want       # (whatever code the new one reports, not again for these files)
        return ok, msg, ok

    def _closing_msg(self) -> str:
        """The "still closing down" message. It names an update only when this Suite asked that server
        to close to load one (_stop_remote). One found closing through host.json (_closing_from_host_json:
        this Suite was restarted, or another computer asked) may be closing for any reason - the Mac's
        own Suite closing, its owner's shutdown, Ctrl+C."""
        if self._closing_update:
            return (f"The host server on {self.node.label} is still closing down to load an update. "
                    "Open Host settings again in a minute.")
        return (f"The host server on {self.node.label} is still closing down. "
                "Open Host settings again in a minute.")

    def _still_closing(self) -> bool:
        """After "still closing down" (_stop_remote): is that old server's process still running on
        the host? Its hello may be gone while it still hands its engines back, and a new server must
        not start beside it then. Asked once per open (one ssh round trip), never polled; at most
        CLOSING_GUARD seconds after that answer. When it has ended, or that can't be told, it is
        forgotten (ensure then looks at host.json once - _closing_from_host_json - before it starts one)."""
        pid = self._closing_pid
        if not pid:
            return False
        if time.time() - self._closing_at > CLOSING_GUARD:
            _log(f"host server on {self.node.id}: pid {pid} was still closing down "
                 f"{CLOSING_GUARD / 60:.0f} minutes ago; not waiting for it any longer")
            self._closing_pid = None
            return False
        code = "import json,os\n" + _ALIVE_PY + f"print(json.dumps({{'alive':alive({int(pid)})}}))"
        c, out, err = self.t.exec(self._py(code), timeout=30)
        ans = cn._last_json(out) or {}
        if ans.get("alive") is True:
            _log(f"host server on {self.node.id}: pid {pid} is still closing down; no new one started yet")
            return True
        if ans.get("alive") is not False:
            _log(f"host server on {self.node.id}: couldn't tell whether pid {pid} still runs: code={c} "
                 f"{(out or '')[-200:]} {(err or '')[-300:]}")
        self._closing_pid = None
        return False

    def _closing_from_host_json(self) -> bool:
        """No hello, and no "still closing down" known here (this Suite was restarted since it was
        said, or another computer opened Host settings meanwhile), or the pid known here has ended or
        its guard ran out (_still_closing False: another server may have started and begun closing
        since, unseen here): is the server host.json names
        still on its way out? One ssh round trip, at this open only (never polled): host.json's
        pid when that process still runs (alive() as _still_closing asks it), and how long ago it
        began closing - the time of its own "stopping" line in host.log (after its own "started
        on ... (pid N)" line: a server that ran for days has an old host.json) or, only when the
        log has no such "started on" line for that pid (its start pushed out of the part read, a
        log host.py trimmed, a log that can't be read), host.json's age when that is more recent -
        counted from its "started" field (host.py writes it at the start only), else (an older
        host.py, a value that can't be a start time) from the file's mtime: host.json is also written
        on every settings save, so its mtime says nothing about closing, and with the start line
        there only the "stopping" line counts. A live pid that began closing less than
        CLOSING_GUARD ago: kept as _closing_pid (from when it began), and True - "still closing
        down" (not "to load an update": this Suite didn't ask), nothing started; later opens ask
        _still_closing. Otherwise False and the start goes ahead, as before: a crash leaves a pid
        that has ended (or that another program got later: it stops counting once that line - or
        host.json, when it counts - is CLOSING_GUARD old), a server that stopped writes pid null,
        a live server that isn't closing has its start line and no "stopping" after it, and an
        answer that can't be read blocks nothing."""
        home = self.remote_home if isinstance(self.remote_home, str) and self.remote_home else self.home
        # (The folder goes in as hex, as for _stop_remote: no quote or backslash for a shell to mangle.)
        home_expr = f"bytes.fromhex('{str(home).encode('utf-8').hex()}').decode('utf-8')"
        code = ("import json,os,time\n"
                + _ALIVE_PY +
                f"H=os.path.expanduser({home_expr})\n"
                "p=os.path.join(H,'host.json')\n"
                "try:\n"
                " with open(p,encoding='utf-8') as f:\n"
                "  d=json.load(f)\n"
                # its age from its "started" (written at the start only: a settings save leaves it alone), else
                # - an older host.py, a value that can't be a start time - from the file's mtime
                " s0=d.get('started') if isinstance(d,dict) else None\n"
                " if not (type(s0) in (int,float) and 0<s0<=time.time()+60):\n"
                "  s0=os.path.getmtime(p)\n"
                " age=time.time()-s0\n"
                "except Exception:\n"
                " d={}\n"
                " age=None\n"
                "pid=d.get('pid') if isinstance(d,dict) else None\n"
                "pid=pid if type(pid) is int and pid>0 and pid!=os.getpid() and alive(pid) else None\n"
                "st=None\n"
                "seen=False\n"
                "if pid:\n"
                " try:\n"
                "  with open(os.path.join(H,'host.log'),'rb') as f:\n"
                "   f.seek(0,2)\n"
                "   f.seek(max(0,f.tell()-262144))\n"
                "   t=f.read().decode('utf-8','replace')\n"
                "  mine=True\n"
                "  for l in t.splitlines():\n"
                "   w=l[20:].rstrip()\n"
                "   if len(l)<21 or l[4:5]!='-' or l[19:20]!=' ':\n"
                "    continue\n"
                "   if w.startswith('started on '):\n"
                "    mine=w.endswith('(pid %d)'%pid)\n"
                "    seen=mine\n"
                "    st=None\n"
                "   elif mine and w.startswith('stopping'):\n"
                "    try:\n"
                "     st=time.time()-time.mktime(time.strptime(l[:19],'%Y-%m-%d %H:%M:%S'))\n"
                "    except Exception:\n"
                "     pass\n"
                " except Exception:\n"
                "  st=None\n"
                "  seen=False\n"
                "print(json.dumps({'hostjson':1,'pid':pid,'age':age,'stopping':st,'seen':seen}))")
        c, out, err = self.t.exec(self._py(code), timeout=30)
        ans = cn._last_json(out) or {}
        if ans.get("hostjson") != 1:
            _log(f"host server on {self.node.id}: couldn't tell whether the server host.json names is still "
                 f"closing down: code={c} {(out or '')[-200:]} {(err or '')[-300:]}")
            return False
        pid = ans.get("pid")
        if type(pid) is not int or pid <= 0:
            return False                     # (nothing named, it has ended, or it stopped: pid null)

        def secs(v):
            ok = type(v) in (int, float) and v == v and abs(v) < 1e12
            return max(0.0, float(v)) if ok else None
        stop_s, age_s = secs(ans.get("stopping")), secs(ans.get("age"))
        # (host.json's age only when the log has no "started on" line for that pid: a settings save
        # writes host.json too, so with that line there only its own "stopping" line tells. That age
        # is counted from host.json's "started" - the server's start, which a settings save leaves
        # alone - and from the file's mtime only when there is no such field: a server that ran long
        # enough for its start line to leave the log isn't "closing" because a setting was saved.)
        since = stop_s if ans.get("seen") is True else min(
            [s for s in (stop_s, age_s) if s is not None], default=None)
        if since is None or since >= CLOSING_GUARD:
            _log(f"host server on {self.node.id}: host.json's pid {pid} still runs but doesn't answer, and hasn't "
                 f"begun closing down in the last {CLOSING_GUARD / 60:.0f} minutes ({ans.get('stopping')}, "
                 f"{ans.get('age')}, its start line {'found' if ans.get('seen') is True else 'not found'}); "
                 "starting a new one")
            return False
        self._closing_pid = pid
        self._closing_at = time.time() - since
        self._closing_update = False         # (not asked here: closing for whatever reason - _closing_msg)
        _log(f"host server on {self.node.id}: host.json's pid {pid} is still closing down (began {since:.0f} s "
             "ago); no new one started yet")
        return True

    def _py(self, code: str) -> str:
        """A one-line Python program for the host, as a shell command."""
        return f"{cn._shq_path(self.t.python)} -c {cn._shq(code)}"

    def _remote_hello(self):
        """hello as the host itself sees it (one ssh round trip): dict, None (nothing answers)
        or a plain message string when the host couldn't be reached."""
        code = ("import json,urllib.request as u\n"
                "try:\n"
                f" r=u.build_opener(u.ProxyHandler({{}})).open('http://127.0.0.1:{self.remote_port}/v1/hello',timeout=3)\n"
                " print(r.read().decode())\n"
                "except Exception as e:\n"
                " print(json.dumps({'none':str(e)[:200]}))")
        c, out, err = self.t.exec(self._py(code), timeout=30)
        ans = cn._last_json(out)
        if ans is None:
            _log(f"ssh host hello on {self.node.id}: code={c} {err[-500:]}")
            return cn._plain_failure(c, out, err, self.node.label, self.t.python)
        if ans.get("app") == "ai-host":
            return ans
        return None

    def _remote_start(self, timeout: float):
        """Start host.py on the host (it keeps running there after we leave). (ok, message)."""
        py, host_py = cn._shq_path(self.t.python), cn._shq_path(self.t.agent_dir + "/host.py")
        home = cn._shq_path(self.home)
        out = cn._shq_path(self.home.rstrip("/") + "/host-start.out")
        home_arg = f" --home {cn._shq_path(self.node.cfg['home'])}" if self.node.cfg.get("home") else ""
        # Only the server goes to the background, with every stream redirected, so this ssh
        # session ends at once and the server keeps running after it (nohup).
        cmd = (f"mkdir -p {home} && cd {cn._shq_path(self.t.agent_dir)} && "
               f"(nohup {py} {host_py}{home_arg} --listen 127.0.0.1 --port {self.remote_port} "
               f"> {out} 2>&1 < /dev/null &)")
        c, o, err = self.t.exec(cmd, timeout=30)
        if c != 0:
            _log(f"ssh host start on {self.node.id}: code={c} {err[-800:]}")
            return False, cn._plain_failure(c, o, err, self.node.label, self.t.python)
        deadline = time.time() + timeout
        while time.time() < deadline:
            time.sleep(1.0)
            c, o, err = self.t.exec(f"cat {out} 2>/dev/null; echo", timeout=20)
            ans = cn._last_json(o)
            if ans is None:
                continue
            if ans.get("ok") or ans.get("already_running"):
                self.started_here = bool(ans.get("ok"))
                _log(f"host server on {self.node.id}: {'started' if ans.get('ok') else 'already running'}")
                return True, "started"
            _log(f"host server on {self.node.id} didn't start: {ans}")
            return False, ans.get("error") or f"The host server didn't start on {self.node.label}."
        return False, f"The host server on {self.node.label} took too long to start."

    def _remote_token(self):
        cmd = " ".join([cn._shq_path(self.t.python), cn._shq_path(self.t.agent_dir + "/host.py")]
                       + (["--home", cn._shq_path(self.node.cfg["home"])] if self.node.cfg.get("home") else [])
                       + ["--print-admin-token"])
        c, out, err = self.t.exec(cmd, timeout=60)
        ans = cn._last_json(out) or {}
        if not ans.get("token"):
            _log(f"ssh host --print-admin-token on {self.node.id}: code={c} {ans} {err[-800:]}")
            return False, ans.get("error") or f"Couldn't read the host key of {self.node.label}."
        self.token, self.host_id = ans["token"], ans.get("host_id")
        home = ans.get("home")
        self.remote_home = home if isinstance(home, str) and home else None
        return True, self.token

    def ensure(self, timeout: float = START_WAIT):
        """The host server answering on the host and reachable here, running the code this
        install copied there (one started before new files were copied is restarted; none is
        started beside one still closing down). (ok, message)."""
        with self._lock:
            digest = self._local_digest()
            if self.tunnel is not None and self.token and digest and digest == self._code_for \
                    and self._tunnel_ok():
                return True, "running"
            ok, msg = self.t.ensure_agent()               # copies host.py + its page when they changed
            if not ok:
                return False, msg
            h = self._remote_hello()
            if isinstance(h, str):
                return False, h
            if h is None:
                # The old server still on its way out: known here (_still_closing), else - this Suite
                # restarted since, say - host.json's pid as the host tells it (one ssh call). Also when
                # the pid known here has ended or its guard ran out: another server may have started
                # since and be closing down now (the Mac's own Suite started one, then quit) without
                # this Suite ever seeing it answer - one more ssh call, only at such an open.
                prev = (self._closing_pid, self._closing_update)
                closing = self._still_closing() if self._closing_pid else False
                if not closing:
                    closing = self._closing_from_host_json()
                    if closing and self._closing_pid == prev[0]:
                        # (The same server this Suite asked to close for an update, found again through
                        # host.json after its alive check couldn't tell: the message still names the update.)
                        self._closing_update = prev[1]
                if closing:
                    self.close()                           # (a tunnel from before led to the old one)
                    return False, self._closing_msg()     # (starts nothing beside the old one)
                ok, msg = self._remote_start(timeout)
                if not ok:
                    return False, msg
                current = True
            else:
                # A server answers: whatever this Suite saw closing before (its own update close, or one
                # found through host.json) no longer counts - that pid may have ended and another program
                # started this one. Kept, it would make a later "nothing answers" ask only about that old
                # pid and start a second server beside this one while it closes; now that open looks at
                # host.json again. (_fresh_code's own stop sets it again when this one is slow to close.)
                self._closing_pid = None
                self._closing_update = False
                ok, msg, current = self._fresh_code(h, timeout)
                if not ok:
                    return False, msg
            self._code_for = digest if current else None
            ok, msg = self._remote_token()
            if not ok:
                return False, msg
            return self._open_tunnel()

    def _tunnel_ok(self) -> bool:
        h = _hello(self.base)
        return bool(h) and (not self.host_id or h.get("host_id") == self.host_id)

    def _open_tunnel(self):
        if self.tunnel is not None:
            self.tunnel.stop()
            self.tunnel = None
        if _hello(self.base) is not None and not self._tunnel_ok():
            return False, (f"Port {self.local_port} on this computer is already used by another host's "
                           "connection. Close it and try again.")
        if self._tunnel_ok():
            return True, "running"                       # a tunnel from earlier (or by hand) already works
        tun = cn._Tunnel(host=self.t.host, user=self.t.user, key_path=self.t.key_path or None,
                         local_port=self.local_port, remote_host="127.0.0.1", remote_port=self.remote_port,
                         health_path="/v1/hello", ssh_port=self.t.port)
        ok, msg = tun.start(wait=15.0)
        if not ok or not self._tunnel_ok():
            tun.stop()
            _log(f"host tunnel to {self.node.id}: {msg}")
            return False, (f"The host server is running on {self.node.label}, but this computer couldn't "
                           "connect to it. Check the network and try again.")
        self.tunnel = tun
        return True, "running"

    def admin_url(self):
        ok, msg = self.ensure()
        if not ok:
            return False, msg
        return True, f"{self.base}/admin?" + urllib.parse.urlencode({"token": self.token})

    def close(self) -> None:
        """Close this computer's tunnel (the host server keeps running on the host)."""
        with self._lock:
            tun, self.tunnel = self.tunnel, None
        if tun is not None:
            tun.stop()

    def stop_server(self) -> bool:
        """Ask the host server to stop (owner key, through the tunnel: the host sees the request
        coming from its own 127.0.0.1). Not used by the Suite — the Mac's server may keep running."""
        with self._lock:
            if not (self.token and self._tunnel_ok()):
                return False
            ok = _post_shutdown(self.base, self.token)
        self.close()
        return ok
