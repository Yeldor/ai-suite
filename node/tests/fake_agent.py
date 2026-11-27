"""A FAKE agent.run with the lease rules of docs/gpu-sharing.md 5.1, for host.py tests.

Engines are in-process fakes (fake_comfy.FakeComfy for kind comfy, fake_ollama.FakeOllama for kind
ollama) on random loopback ports; their "pids" are made-up numbers (from 900000 up) that no real
process has, and nothing real is ever started, stopped or killed. A proc lease is live while its pid
is this test process or is in .live (add / remove a pid there to open / close a fake Suite or
Bootleg Claude). Commands: engine-start (--kind --device --port --owner-pid --lease-pid --lease-name
--lease-ttl --lease-role --lease-by --lease-label), engine-release (--lease | --lease-name --all,
--keep-warm), engine-sweep, engine-stop (--port | --device | --all, --kind), engines, config, gpus,
info. Every call is recorded in .calls (argv lists).

engine-release answers the way agent.py's Host.engine_release does: an unknown lease is ok with
released false, count 0 and a note (never an error); every answer carries count, stopped,
still_used_by, warm_until and engines[] (one per engine touched: port, kind, device, stopped,
still_used_by, warm_until, and kept for an adopted engine / kept_lease when its stop failed); --lease
answers also carry port and kind (and kept: [port]); a failed stop puts the lease back, takes it off
count and adds a message. Test knobs: .fail_stop (ports whose stop fails), .release_errors (the next N
engine-release calls answer {"error"} - the agent couldn't run), record["adopted"] (an adopted chat
engine - the Mac's Ollama app - is never stopped by a release or sweep; an adopted ComfyUI is stopped
like any other, as the real agent does)."""
from __future__ import annotations

import os
import random
import secrets
import threading
import time

from fake_comfy import FakeComfy
from fake_ollama import FakeOllama

FLAGS = ("--all", "--refresh", "--if-missing")


def parse(args):
    opts, pos, i = {}, [], 0
    while i < len(args):
        a = args[i]
        if a in FLAGS:
            opts[a] = True
        elif a.startswith("--"):
            k, eq, v = a.partition("=")
            if not eq:
                i += 1
                v = args[i] if i < len(args) else ""
            opts[k] = v
        else:
            pos.append(a)
        i += 1
    return opts, pos


class FakeAgent:
    def __init__(self, job_seconds: float = 0.3):
        self.lock = threading.RLock()
        self.engines: dict = {}            # port -> record
        self.ports: dict = {}              # "kind|device" -> port (stable, like engines.json "ports")
        self.calls: list = []
        self.live: set = set()             # fake pids that count as running programs
        self.next_pid = 900000
        self.start_sleep = 0.0             # an engine-start takes this long (after recording the engine)
        self.job_seconds = job_seconds
        self.now = time.time
        self.on_start = None               # optional hook(argv) run first in every engine-start
        self.fail_stop: set = set()        # ports whose stop fails (release / sweep: the lease is kept)
        self.release_errors = 0            # the next N engine-release calls fail outright ({"error"})

    # ------------------------------------------------------------------ helpers
    def _pid(self) -> int:
        self.next_pid += 1
        return self.next_pid

    def lease_live(self, lease: dict) -> bool:
        h = lease.get("holder")
        if h == "proc":
            return lease.get("pid") == os.getpid() or lease.get("pid") in self.live
        if h in ("named", "warm"):
            return float(lease.get("expires") or 0) > self.now()
        return h == "unknown"

    def _users(self, rec, with_live=False):
        out = []
        for lease in sorted(rec["leases"].values(), key=lambda x: x.get("since", 0)):
            if lease.get("holder") == "warm":
                continue
            u = {"role": lease.get("role"), "by": lease.get("by"), "label": lease.get("label")}
            if with_live:
                u["live"] = self.lease_live(lease)
            if with_live or self.lease_live(lease):
                out.append(u)
        return out

    def _warm_until(self, rec):
        ends = [x["expires"] for x in rec["leases"].values() if x.get("holder") == "warm" and self.lease_live(x)]
        return max(ends) if ends else None

    def _stop(self, port) -> bool:
        rec = self.engines.pop(port, None)
        if rec is None:
            return False
        if rec["alive"]:
            try:
                rec["server"].close()
            except Exception:  # noqa: BLE001
                pass
        return True

    def kill(self, port) -> None:
        """The engine dies (crash): its server stops answering, its record says dead."""
        with self.lock:
            rec = self.engines.get(port)
            if rec and rec["alive"]:
                rec["alive"] = False
                rec["server"].close()

    def server(self, port):
        with self.lock:
            rec = self.engines.get(port)
            return rec["server"] if rec else None

    def running(self, kind="comfy"):
        with self.lock:
            return sorted(p for p, r in self.engines.items() if r["alive"] and r["kind"] == kind)

    def leases(self, port) -> dict:
        with self.lock:
            rec = self.engines.get(port)
            return dict(rec["leases"]) if rec else {}

    def count(self, cmd) -> int:
        return sum(1 for c in list(self.calls) if c and c[0] == cmd)

    def close_all(self) -> None:
        with self.lock:
            for p in list(self.engines):
                self._stop(p)

    # ------------------------------------------------------------------ run
    def __call__(self, argv, home=None):
        argv = [str(a) for a in argv]
        with self.lock:
            self.calls.append(argv)
        cmd, (opts, pos) = argv[0], parse(argv[1:])
        if cmd == "engine-start":
            return self._start(argv, opts)
        with self.lock:
            if cmd == "engine-release":
                return self._release(opts)
            if cmd == "engine-sweep":
                stopped, in_use = [], []
                for p, r in list(self.engines.items()):
                    if r.get("adopted") and r.get("kind") == "ollama":
                        continue                   # (only the Ollama app is never ours to stop)
                    for k in [k for k, x in r["leases"].items() if not self.lease_live(x)]:
                        del r["leases"][k]
                    if r["leases"] == {} and r.get("had_leases") and p not in self.fail_stop:
                        self._stop(p)
                        stopped.append(p)
                    elif r["leases"]:
                        in_use.append(p)
                return {"ok": True, "stopped": sorted(stopped), "in_use": sorted(in_use)}
            if cmd == "engine-stop":
                kind = opts.get("--kind") or "comfy"
                stopped = []
                for p, r in list(self.engines.items()):
                    if "--all" in opts:
                        hit = kind == "all" or r["kind"] == kind
                    elif "--port" in opts:
                        hit = p == int(opts["--port"])
                    else:
                        hit = r["device"] == opts.get("--device") and (kind == "all" or r["kind"] == kind)
                    if hit and self._stop(p):
                        stopped.append(p)
                return {"ok": True, "stopped": stopped}
            if cmd == "engines":
                rows = []
                for p, r in sorted(self.engines.items()):
                    rows.append({"port": p, "pid": r["pid"], "kind": r["kind"], "device": r["device"],
                                 "name": r["device"], "alive": r["alive"], "answering": r["alive"],
                                 "started": r["started"], "users": self._users(r, True),
                                 "warm_until": self._warm_until(r), "adopted": bool(r.get("adopted")),
                                 "leased": bool(r.get("had_leases")), "stopping": False})
                return {"engines": rows, "ports": dict(self.ports)}
            if cmd == "config":
                return {"listen": "127.0.0.1", "name": "fake", "assign": {"image": ["gpu0", "gpu1"], "llm": ["gpu1"]}}
            if cmd == "gpus":
                return {"gpus": [], "assign": {"image": ["gpu0", "gpu1"], "llm": ["gpu1"]}}
            if cmd == "config-set":
                return {"ok": True, "name": pos[1] if len(pos) > 1 else "fake"}
            return {"ok": True}

    def _lease_req(self, opts):
        role = opts.get("--lease-role") or "owner"
        label = opts.get("--lease-label")
        if opts.get("--lease-name"):
            ttl = float(opts.get("--lease-ttl") or 43200)
            return {"holder": "named", "name": opts["--lease-name"], "expires": self.now() + ttl, "role": role,
                    "by": opts.get("--lease-by") or "named", "label": label}
        pid = opts.get("--lease-pid") or opts.get("--owner-pid")
        if pid:
            return {"holder": "proc", "pid": int(pid), "role": role, "by": opts.get("--lease-by") or "app",
                    "label": label}
        return None

    def _add_lease(self, rec, req):
        for k in [k for k, x in rec["leases"].items() if x.get("holder") == "warm"]:
            del rec["leases"][k]
        if req is None:
            if not any(x.get("holder") == "unknown" for x in rec["leases"].values()):
                rec["leases"]["L-" + secrets.token_hex(4)] = {"holder": "unknown", "role": "owner", "by": "unknown",
                                                               "label": None, "since": self.now()}
            return None
        rec["had_leases"] = True
        for k, x in rec["leases"].items():
            same = (x.get("holder") == req["holder"] == "proc" and x.get("pid") == req["pid"]
                    and x.get("role") == req["role"] and x.get("by") == req["by"]) or \
                   (x.get("holder") == req["holder"] == "named" and x.get("name") == req["name"])
            if same:
                x.update({k2: v for k2, v in req.items() if v is not None})
                return k
        lid = "L-" + secrets.token_hex(4)
        rec["leases"][lid] = dict(req, since=self.now())
        return lid

    def _start(self, argv, opts):
        if self.on_start:
            r = self.on_start(argv)
            if r is not None:
                return r
        kind = opts.get("--kind") or "comfy"
        device = opts.get("--device") or ("gpu1" if kind == "ollama" else "gpu0")
        req = self._lease_req(opts)
        key = f"{kind}|{device}"
        with self.lock:
            for p, r in list(self.engines.items()):
                if not r["alive"]:
                    del self.engines[p]           # died since: forgotten (its leases with it)
            run = next(((p, r) for p, r in self.engines.items() if r["kind"] == kind and r["device"] == device), None)
            if run:
                p, rec = run
                lid = self._add_lease(rec, req)
                already = True
            else:
                p = int(opts["--port"]) if opts.get("--port") else self.ports.get(key, 0)
                srv = None
                for want in [p] * bool(p) + [random.randrange(30000, 39000) for _ in range(50)]:
                    try:   # (well below 65535 - proxy_offset; never a real engine's 8188+ / 11434 / 115xx)
                        srv = FakeComfy(want, job_seconds=self.job_seconds) if kind == "comfy" else FakeOllama(want)
                        break
                    except OSError:
                        continue
                p = srv.port
                self.ports[key] = p
                rec = {"pid": self._pid(), "kind": kind, "device": device, "alive": True, "server": srv,
                       "started": self.now(), "leases": {}, "had_leases": False}
                lid = self._add_lease(rec, req)
                self.engines[p] = rec
                already = False
            pid = rec["pid"]
            users = self._users(rec)
        if self.start_sleep and not already:
            time.sleep(self.start_sleep)
        ans = {"ok": True, "kind": kind, "port": p, "pid": pid, "device": device, "name": device,
               "device_name": device, "already": already, "users": users, "lease": lid or None}
        if kind == "ollama":
            ans.update(url=f"http://127.0.0.1:{p}", adopted=False)
        return ans

    def _release(self, opts):
        """agent.py Host.engine_release's rules and answer shape (see the module docstring)."""
        lid, name = opts.get("--lease"), opts.get("--lease-name")
        if lid is not None and name is not None:
            return {"error": "Give --lease or --lease-name, not both."}
        if lid is None and name is None:
            return {"error": "Say which lease to let go of: --lease ID (or --lease-name NAME --all)."}
        if lid is not None and "--all" in opts:
            return {"error": "--all goes with --lease-name, not with --lease."}
        if name is not None and "--all" not in opts:
            return {"error": "--lease-name goes with --all (it lets go of that name on every engine)."}
        if self.release_errors > 0:
            self.release_errors -= 1
            return {"error": "Couldn't lock engines.json (another program has it)."}
        warm = float(opts.get("--keep-warm") or 0)
        count, infos, notes, back = 0, [], [], False
        for p, r in sorted(self.engines.items()):
            if lid is not None:
                mine = [lid] if lid in r["leases"] else []
            else:
                mine = [k for k, x in r["leases"].items() if x.get("holder") == "named" and x.get("name") == name]
            if not mine:
                continue
            taken = {k: r["leases"].pop(k) for k in mine}
            count += len(taken)
            for k in [k for k, x in r["leases"].items() if not self.lease_live(x)]:
                del r["leases"][k]
            info = {"port": p, "kind": r["kind"], "device": r["device"], "stopped": False,
                    "still_used_by": self._users(r), "warm_until": None}
            if any(self.lease_live(x) for x in r["leases"].values() if x.get("holder") != "warm"):
                info["warm_until"] = self._warm_until(r)            # still in use
            elif r.get("adopted") and r.get("kind") == "ollama":
                info["kept"] = True                                  # the Ollama app: not ours to stop
            elif warm > 0:
                for k in [k for k, x in r["leases"].items() if x.get("holder") == "warm"]:
                    del r["leases"][k]
                first = next(iter(taken.values()))
                r["leases"]["L-" + secrets.token_hex(4)] = {"holder": "warm", "expires": self.now() + warm,
                                                            "role": first.get("role") or "owner",
                                                            "by": first.get("by") or "unknown", "since": self.now()}
                info["warm_until"] = self.now() + warm
            elif self._warm_until(r):
                info["warm_until"] = self._warm_until(r)
            elif p in self.fail_stop:
                r["leases"].update(taken)                            # couldn't be stopped: held again
                count -= len(taken)
                info["kept_lease"] = back = True
                notes.append(f"ComfyUI on port {p} couldn't be stopped just now.")
            else:
                self._stop(p)
                info.update(stopped=True, still_used_by=[], warm_until=None)
            infos.append(info)
        res = {"ok": True, "released": bool(count), "count": count,
               "stopped": sorted(i["port"] for i in infos if i["stopped"])}
        users, warms = [], [i["warm_until"] for i in infos if i["warm_until"]]
        for i in infos:
            users += [u for u in i["still_used_by"] if u not in users]
        res.update(still_used_by=users, warm_until=max(warms) if warms else None, engines=infos)
        if lid is not None and infos:
            res.update(port=infos[0]["port"], kind=infos[0]["kind"])
            if infos[0].get("kept"):
                res["kept"] = [infos[0]["port"]]
        if not count and not back:
            res["note"] = ("That lease isn't held any more (it was let go of already, or its engine stopped)."
                           if lid is not None else "No engine here had a lease by that name.")
        if notes:
            res["message"] = " ".join(notes)
        return res
