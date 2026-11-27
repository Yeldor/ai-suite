"""Which compute devices this host has, and which of them its ComfyUI can actually drive.

Part of the host agent (node/agent.py). Standard library only, Python 3.9+, Windows / macOS / Linux.

Devices are found with the operating system's own tools (no torch needed in this process):
  Windows  nvidia-smi + Win32_VideoController (PowerShell, one call) + the registry (VRAM, PCI slot)
  macOS    system_profiler SPDisplaysDataType + sysctl hw.memsize (unified memory)
  Linux    nvidia-smi + rocm-smi when present
then ONE small torch probe run with ComfyUI's own Python tells which backends work
(cached in <home>/torch_probe.json until that Python's torch changes, the NVIDIA driver changes,
or nvidia-smi lists a working card the cached probe doesn't account for). The whole answer is
cached in <home>/gpus.json for 10 minutes, or 1 minute when a card is lost, disabled, missing or
unaccounted for (so a card that comes back is noticed soon). Nothing here polls: every check is
one-shot, run only when someone asks.

Device record:
  {id, name, vendor, backend, vram_bytes, shared, usable, why, state, memory_used_bytes,
   bind: {env: {...}, args: [...]}}
ids: nvidia:GPU-<uuid> | amd:<n> | intel:<n> | mps | cpu
`usable`/`why`/`bind` are about ComfyUI (its PyTorch). Chat runs on Ollama, which has its own
runtimes: llm_support() says whether Ollama can use a device and how to bind it there.
"""
from __future__ import annotations

import glob
import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import threading
import time

CACHE_SECONDS = 600                 # gpus.json is reused this long unless --refresh
DEGRADED_SECONDS = 60               # ...but only this long when a card is lost/disabled/missing
PROBE_RECHECK = 60                  # a torch probe that misses a card nvidia-smi sees is redone after this
PROBE_TIMEOUT = 120                 # seconds for the torch probe (first torch import can be slow)
MISSING_DAYS = 30                   # a known GPU not seen for this long is forgotten
NO_WINDOW = 0x08000000 if os.name == "nt" else 0      # CREATE_NO_WINDOW: never flash a console
_MIB = 1024 * 1024

# Runs inside ComfyUI's Python; prints one marked JSON line (torch may print warnings first).
_PROBE = r'''
import json, sys
r = {"python": sys.version.split()[0]}
try:
    import torch
except Exception as e:
    r["error"] = "PyTorch is not installed in ComfyUI's Python (%s)" % (str(e)[:200],)
    print("@@PROBE@@" + json.dumps(r)); sys.exit(0)
r["version"] = str(torch.__version__)
r["cuda_build"] = getattr(torch.version, "cuda", None)
r["hip"] = getattr(torch.version, "hip", None)
r["cuda"] = False
r["arch_list"] = []
r["cuda_devices"] = []
try:
    r["cuda"] = bool(torch.cuda.is_available())
except Exception as e:
    r["cuda_error"] = str(e)[:300]
if r["cuda"]:
    try:
        r["arch_list"] = list(torch.cuda.get_arch_list())
    except Exception:
        pass
    for i in range(torch.cuda.device_count()):
        try:
            p = torch.cuda.get_device_properties(i)
            d = {"index": i, "name": p.name, "capability": [p.major, p.minor],
                 "total_memory": int(p.total_memory)}
            u = getattr(p, "uuid", None)
            if u is not None:
                d["uuid"] = str(u)
            for k in ("pci_bus_id", "pci_device_id", "pci_domain_id"):
                v = getattr(p, k, None)
                if v is not None:
                    d[k] = int(v)
            r["cuda_devices"].append(d)
        except Exception as e:
            r["cuda_devices"].append({"index": i, "error": str(e)[:200]})
try:
    r["mps"] = bool(getattr(torch.backends, "mps", None) and torch.backends.mps.is_available())
except Exception:
    r["mps"] = False
r["xpu"] = []
try:
    if hasattr(torch, "xpu") and torch.xpu.is_available():
        r["xpu"] = [torch.xpu.get_device_name(i) for i in range(torch.xpu.device_count())]
except Exception:
    pass
r["directml"] = None
try:
    import torch_directml
    r["directml"] = [torch_directml.device_name(i) for i in range(torch_directml.device_count())]
except Exception:
    pass
print("@@PROBE@@" + json.dumps(r))
'''


# ------------------------------------------------------------------------------- helpers
def run_cmd(cmd: list, timeout: float = 30, env: dict | None = None, cwd: str | None = None) -> tuple:
    """Run a command without a console window. Returns (code, stdout, stderr); never raises."""
    try:
        p = subprocess.run(cmd, capture_output=True, timeout=timeout, env=env, cwd=cwd,
                           stdin=subprocess.DEVNULL, creationflags=NO_WINDOW)
        return p.returncode, p.stdout.decode("utf-8", "replace"), p.stderr.decode("utf-8", "replace")
    except FileNotFoundError:
        return 127, "", "not found"
    except subprocess.TimeoutExpired:
        return 124, "", "timed out"
    except OSError as e:
        return 126, "", str(e)


def _load(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def _save(path, obj) -> None:
    tmp = f"{path}.{os.getpid()}-{threading.get_ident()}.tmp"     # unique per process and thread
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f)
    os.replace(tmp, path)


def total_ram() -> int:
    """Physical memory in bytes (0 if unknown)."""
    try:
        if os.name == "nt":
            import ctypes

            class MEMORYSTATUSEX(ctypes.Structure):
                _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                            ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                            ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                            ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                            ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]
            st = MEMORYSTATUSEX()
            st.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(st)):
                return int(st.ullTotalPhys)
            return 0
        if sys.platform == "darwin":
            code, out, _ = run_cmd(["sysctl", "-n", "hw.memsize"], 10)
            return int(out.strip()) if code == 0 and out.strip().isdigit() else 0
        return os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES")
    except Exception:  # noqa: BLE001 - unknown is fine
        return 0


def _cpu_name() -> str:
    try:
        if os.name == "nt":
            import winreg
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                                r"HARDWARE\DESCRIPTION\System\CentralProcessor\0") as k:
                return str(winreg.QueryValueEx(k, "ProcessorNameString")[0]).strip()
        if sys.platform == "darwin":
            code, out, _ = run_cmd(["sysctl", "-n", "machdep.cpu.brand_string"], 10)
            if code == 0 and out.strip():
                return out.strip()
        else:
            with open("/proc/cpuinfo", encoding="utf-8", errors="replace") as f:
                for line in f:
                    if line.lower().startswith("model name"):
                        return line.split(":", 1)[1].strip()
    except Exception:  # noqa: BLE001
        pass
    return platform.processor() or "CPU"


def _gb(n) -> str:
    return f"{(n or 0) / 1e9:.0f} GB"


# --------------------------------------------------------------------------- torch probe
def _site_dirs(python: str) -> list:
    """site-packages folders that belong to that Python (embedded, venv or system layout)."""
    d = os.path.dirname(os.path.abspath(python))
    pats = [os.path.join(d, "Lib", "site-packages"),                      # Windows embedded / base
            os.path.join(d, "..", "Lib", "site-packages"),                # Windows venv (Scripts\)
            os.path.join(d, "..", "lib", "python3*", "site-packages"),    # POSIX venv / prefix
            os.path.join(d, "..", "lib64", "python3*", "site-packages")]
    dirs = []
    for p in pats:
        dirs.extend(glob.glob(p))
    if os.path.normcase(os.path.abspath(python)) == os.path.normcase(os.path.abspath(sys.executable)):
        try:
            import importlib.util
            spec = importlib.util.find_spec("torch")          # finds it without importing it
            if spec and spec.origin:
                dirs.append(os.path.dirname(os.path.dirname(spec.origin)))
        except Exception:  # noqa: BLE001
            pass
    return list(dict.fromkeys(os.path.normpath(x) for x in dirs))


def _torch_stamp(python: str):
    """mtime of the torch dist-info (changes when torch is reinstalled), or None."""
    best = None
    for d in _site_dirs(python):
        for di in glob.glob(os.path.join(d, "torch-*.dist-info")):
            try:
                m = os.path.getmtime(di)
                best = m if best is None else max(best, m)
            except OSError:
                pass
    return best


def _good_uuids(rows) -> list:
    """Sorted uuids of the NVIDIA cards nvidia-smi reports as working."""
    return sorted(str(r["uuid"]).lower() for r in rows or [] if r.get("ok", True) and r.get("uuid"))


def probe_torch(home: str, python: str, max_age: float | None = None, nvidia: list | None = None) -> dict:
    """What ComfyUI's Python can drive. Cached until that Python or its torch changes, or (when
    max_age is given, i.e. on a refresh) once the answer is older than max_age seconds.

    `nvidia` = this moment's nvidia-smi rows (None where there is no nvidia-smi check). With it,
    the cached probe is also redone when the NVIDIA driver version changed, when the set of
    working cards changed since the probe, or (after PROBE_RECHECK seconds) when the probe
    doesn't account for a working card - so a probe made while a card was off, disabled,
    unplugged or still waking up doesn't stick."""
    path = os.path.join(home, "torch_probe.json")
    if not python or not os.path.isfile(python):
        return {"error": f"ComfyUI's Python wasn't found ({python or 'not set'})."}
    key = {"python": os.path.abspath(python), "torch": _torch_stamp(python)}
    try:
        key["python_mtime"] = os.path.getmtime(python)
    except OSError:
        pass
    good = _good_uuids(nvidia) if nvidia is not None else None
    driver = next((r.get("driver") for r in nvidia or [] if r.get("driver")), None)
    cached = _load(path, None)
    if not isinstance(cached, dict) or not isinstance(cached.get("result"), dict):
        cached = None
    age = time.time() - (cached or {}).get("at", 0)
    if (cached and cached.get("key") == key and (max_age is None or 0 <= age < max_age)
            and (key["torch"] is not None or age < 86400)
            and not (driver and cached.get("driver") and cached["driver"] != driver)):
        res = cached["result"]
        if nvidia is None or _probe_covers(res, nvidia):
            return res
        # It misses a working card. Re-probe now if the cards changed since it was made; if the
        # same cards were already there and torch still missed one, re-check only once in a while.
        if cached.get("nvidia") is not None and cached.get("nvidia") == good and 0 <= age < PROBE_RECHECK:
            return res
    env = dict(os.environ)
    for k in ("CUDA_VISIBLE_DEVICES", "HIP_VISIBLE_DEVICES", "ROCR_VISIBLE_DEVICES", "ONEAPI_DEVICE_SELECTOR"):
        env.pop(k, None)                 # the probe must see every device
    env.update({"CUDA_DEVICE_ORDER": "PCI_BUS_ID", "PYTHONIOENCODING": "utf-8"})
    # cwd = home: "-c" puts the current folder on sys.path, so never run it from a random folder.
    code, out, err = run_cmd([python, "-s", "-c", _PROBE], PROBE_TIMEOUT, env=env, cwd=home)
    line = next((ln for ln in reversed(out.splitlines()) if ln.startswith("@@PROBE@@")), None)
    if line is None:
        why = "it took too long" if code == 124 else (err.strip().splitlines() or ["no answer"])[-1][:200]
        return {"error": f"Couldn't check what ComfyUI's PyTorch supports ({why}).", "probe_failed": True}
    try:
        result = json.loads(line[len("@@PROBE@@"):])
    except ValueError:
        return {"error": "Couldn't read the PyTorch check's answer.", "probe_failed": True}
    entry = {"key": key, "at": time.time(), "result": result}
    if good is not None:
        entry["nvidia"] = good           # the working cards nvidia-smi listed when this probe ran
    if driver:
        entry["driver"] = driver
    try:
        _save(path, entry)
    except OSError:
        pass
    return result


def _torch_summary(t: dict) -> dict:
    keys = ("version", "cuda_build", "hip", "cuda", "arch_list", "mps", "xpu", "directml", "error", "python")
    return {k: t.get(k) for k in keys if k in t}


def _build_name(t: dict) -> str:
    """Plain words for which PyTorch build ComfyUI has."""
    if t.get("error"):
        return "no working PyTorch"
    if t.get("hip"):
        return "AMD (ROCm) build"
    if t.get("cuda_build"):
        return "NVIDIA (CUDA) build"
    if t.get("mps"):
        return "Apple build"
    return "CPU-only build"


def _arch_ok(t: dict, cap) -> bool:
    """Can torch's compiled kernels run on a card of compute capability cap = [major, minor]?

    CUDA kernels built for sm_XY run on any card of the same major version with minor >= Y
    (an RTX 4050, sm_89, runs sm_86 kernels); PTX (compute_XY) is JIT-compiled for any newer
    card. Arch-specific builds (sm_90a, sm_100f) only run on exactly that chip.
    """
    if not cap:
        return False
    major, minor = int(cap[0]), int(cap[1])
    for a in t.get("arch_list") or []:
        m = re.match(r"(sm|compute)_(\d+)(\d)([a-z]?)$", a)
        if not m:
            continue
        a_major, a_minor, special = int(m.group(2)), int(m.group(3)), m.group(4)
        if m.group(1) == "compute" and (a_major, a_minor) <= (major, minor):
            return True
        if m.group(1) == "sm":
            if special and (a_major, a_minor) == (major, minor):
                return True
            if not special and a_major == major and a_minor <= minor:
                return True
    return False


# ------------------------------------------------------------------------- OS detection
def _nvidia_smi() -> tuple:
    """(rows, problem). rows: [{index, uuid, name, total, used, bus}] from one nvidia-smi call."""
    exe = shutil.which("nvidia-smi")
    if not exe and os.name == "nt":
        for c in (os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "nvidia-smi.exe"),
                  r"C:\Program Files\NVIDIA Corporation\NVSMI\nvidia-smi.exe"):
            if os.path.isfile(c):
                exe = c
                break
    if not exe:
        return [], None
    code, out, err = run_cmd([exe, "--query-gpu=" + _SMI_FIELDS, "--format=csv,noheader,nounits"], 20)
    if code == 124:
        return [], "nvidia-smi took too long"
    # When one card is lost (eGPU unplugged, fallen off the bus) nvidia-smi exits non-zero but
    # still prints the healthy cards' rows: keep those, and keep what it said about the rest.
    rows, notes = [], []
    for line in out.splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 6 or not parts[0].isdigit():
            if line.strip():
                notes.append(line.strip())
            continue

        def mib(s):
            return int(float(s)) * _MIB if re.fullmatch(r"\d+(?:\.\d+)?", s) else None

        bus = None
        m = re.match(r"(?:[0-9A-Fa-f]+:)?([0-9A-Fa-f]+):([0-9A-Fa-f]+)\.([0-9A-Fa-f]+)", parts[5])
        if m:
            bus = (int(m.group(1), 16), int(m.group(2), 16), int(m.group(3), 16))
        # "[Unknown Error]", "[GPU requires reset]", "[GPU is lost]": the driver can't really use it.
        marks = [p for p in parts[1:6] if p.startswith("[") and p.lower() not in _SMI_FINE]
        uuid = parts[1] if _UUID_RE.fullmatch(parts[1]) else None
        rows.append({"index": int(parts[0]), "uuid": uuid, "name": parts[2], "total": mib(parts[3]),
                     "used": mib(parts[4]), "bus": bus, "driver": parts[6] if len(parts) > 6 and
                     re.fullmatch(r"[\d.]+", parts[6]) else None,
                     "ok": not marks and uuid is not None,
                     "problem": _smi_words(marks[0].strip("[]")) if marks else
                     (None if uuid else "it didn't report its id")})
    if code == 0:
        return rows, None
    notes += [ln.strip() for ln in err.splitlines() if ln.strip()]
    return rows, ("\n".join(notes)[:1000] or f"nvidia-smi failed (code {code})")


_SMI_FIELDS = "index,uuid,name,memory.total,memory.used,pci.bus_id,driver_version"
_SMI_FINE = ("[n/a]", "[not supported]", "[insufficient permissions]")      # not a fault
_UUID_RE = re.compile(r"(?:GPU-)?[0-9A-Fa-f]{8}(?:-[0-9A-Fa-f]{4}){3}-[0-9A-Fa-f]{12}")
_PCI_RE = re.compile(r"(?:[0-9A-Fa-f]{4,8}:)?([0-9A-Fa-f]{2}):([0-9A-Fa-f]{2})\.([0-9A-Fa-f])")


def _smi_words(text: str) -> str:
    """Plain words for what nvidia-smi said about a card."""
    low = text.lower()
    if "is lost" in low or "fallen off the bus" in low:
        return "it stopped responding; re-plug it or restart the computer"
    if "requires reset" in low:
        return "it needs a reset; restarting the computer fixes this"
    if "couldn't communicate with the nvidia driver" in low:
        return "nvidia-smi couldn't talk to the NVIDIA driver; updating or reinstalling the driver usually fixes this"
    if "unknown error" in low:
        return "it reported an unknown error; restarting the computer usually fixes this"
    return text.strip()[:200]


def _smi_problem_for(problem, bus) -> str | None:
    """The part of nvidia-smi's complaint that is about the card at this PCI slot, in plain words."""
    if not problem:
        return None
    lines = [ln for ln in str(problem).splitlines() if ln.strip()]
    about = [(ln, int(m.group(1), 16)) for ln in lines for m in [_PCI_RE.search(ln)] if m]
    if bus:
        for ln, b in about:
            if b == bus[0]:
                return _smi_words(ln)
    general = [ln for ln in lines if not _PCI_RE.search(ln)]
    return _smi_words(general[0]) if general else None


def _win_adapters() -> list:
    """Real PCI display adapters from Win32_VideoController + registry (VRAM, PCI slot)."""
    ps = ("[Console]::OutputEncoding=[Text.Encoding]::UTF8; "
          "Get-CimInstance Win32_VideoController | "
          "Select-Object Name,PNPDeviceID,ConfigManagerErrorCode | ConvertTo-Json -Compress")
    code, out, _ = run_cmd(["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                            "-Command", ps], 30)
    if code != 0 or not out.strip():
        return []
    try:
        data = json.loads(out.strip())
    except ValueError:
        return []
    if isinstance(data, dict):
        data = [data]
    res = []
    for a in data:
        pnp = str(a.get("PNPDeviceID") or "")
        if not pnp.upper().startswith("PCI\\"):
            continue                     # ROOT\ (Parsec and other virtual displays), USB, SWD: not GPUs
        ven = re.search(r"VEN_([0-9A-Fa-f]{4})", pnp)
        vendor = {"10DE": "nvidia", "1002": "amd", "1022": "amd", "8086": "intel"}.get(
            ven.group(1).upper() if ven else "", None)
        if not vendor:
            continue
        info = {"name": str(a.get("Name") or "Graphics card").strip(), "pnp": pnp, "vendor": vendor,
                "code": int(a.get("ConfigManagerErrorCode") or 0), "bus": None, "vram": None}
        info.update(_win_registry(pnp))
        res.append(info)
    return res


def _win_registry(pnp: str) -> dict:
    """PCI (bus, device, function) and dedicated VRAM for one adapter, from the registry."""
    res = {}
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, "SYSTEM\\CurrentControlSet\\Enum\\" + pnp) as k:
            try:
                loc = str(winreg.QueryValueEx(k, "LocationInformation")[0])
                m = (re.search(r"\((\d+),(\d+),(\d+)\)\s*$", loc)
                     or re.search(r"bus (\d+), device (\d+), function (\d+)", loc))
                if m:
                    res["bus"] = (int(m.group(1)), int(m.group(2)), int(m.group(3)))
            except OSError:
                pass
            driver = str(winreg.QueryValueEx(k, "Driver")[0])
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                            "SYSTEM\\CurrentControlSet\\Control\\Class\\" + driver) as c:
            for name in ("HardwareInformation.qwMemorySize", "HardwareInformation.MemorySize"):
                try:
                    v = winreg.QueryValueEx(c, name)[0]
                    if isinstance(v, bytes):
                        v = int.from_bytes(v[:8], "little")
                    if int(v) > 0:
                        res["vram"] = int(v)
                        break
                except OSError:
                    continue
    except Exception:  # noqa: BLE001 - registry details are a bonus
        pass
    return res


def _integrated(vendor: str, name: str, vram) -> bool:
    """AMD/Intel graphics built into the processor (they borrow system memory)."""
    n = name.lower()
    if vendor == "amd":
        return not re.search(r"\brx\s?\d|radeon pro|firepro|instinct|\bw\d{4}\b", n)
    if vendor == "intel":
        return not re.search(r"\barc\b.*\b[ab]\d{3}\b|data center|\bmax\b", n)
    return False


def _state_from_code(code: int) -> tuple:
    if code == 0:
        return "ok", ""
    if code == 22:
        return "disabled", "Turned off in Windows Device Manager."
    if code == 45:
        return "missing", "Not connected right now."
    return "error", f"Windows reports a problem with this card (Device Manager code {code})."


# ---------------------------------------------------------------------- device records
def _record(**kw) -> dict:
    rec = {"id": "", "name": "", "vendor": "", "backend": "", "vram_bytes": None, "shared": False,
           "usable": False, "why": "", "state": "ok", "memory_used_bytes": None,
           "bind": {"env": {}, "args": []}}
    rec.update(kw)
    return rec


def _torch_device(row: dict, t: dict):
    """This nvidia-smi card among the devices the torch probe saw: by uuid, else PCI bus, else
    (an old torch that reports neither) nvidia-smi order. None if torch didn't see it."""
    devs = t.get("cuda_devices") or []
    tdev = None
    short = str(row.get("uuid") or "").lower().replace("gpu-", "")
    if short:
        for d in devs:
            if str(d.get("uuid", "")).lower().replace("gpu-", "") == short:
                tdev = d
    if tdev is None and row.get("bus"):
        tdev = next((d for d in devs if d.get("pci_bus_id") == row["bus"][0]), None)
    if tdev is None and not any("uuid" in d or "pci_bus_id" in d for d in devs):
        tdev = next((d for d in devs if d.get("index") == row["index"]), None)
    return tdev


def _probe_covers(t: dict, rows: list) -> bool:
    """Does this torch probe account for every card nvidia-smi reports as working? A probe made
    while a card was off, disabled, unplugged or still waking up doesn't."""
    good = [r for r in rows or [] if r.get("ok", True)]
    if not good or t.get("error") or t.get("hip") or not t.get("cuda_build"):
        return True                      # nothing to account for, or this PyTorch can't drive NVIDIA
    if not t.get("cuda"):
        return False
    for r in good:
        d = _torch_device(r, t)
        if d is None or d.get("error"):
            return False
    devs = t.get("cuda_devices") or []
    if not any("uuid" in d or "pci_bus_id" in d for d in devs):
        return len(devs) == len(good)    # matched by position only: the counts must agree too
    return True


def _nvidia_record(row: dict, t: dict) -> dict:
    """Device record for one GPU nvidia-smi sees, judged against the torch probe."""
    uuid = row.get("uuid")
    if uuid and not uuid.upper().startswith("GPU-"):
        uuid = "GPU-" + uuid
    rec = _record(id="nvidia:" + uuid if uuid else "", name=row["name"], vendor="nvidia", backend="cuda",
                  vram_bytes=row["total"], memory_used_bytes=row["used"],
                  bind={"env": {"CUDA_DEVICE_ORDER": "PCI_BUS_ID", "CUDA_VISIBLE_DEVICES": uuid}, "args": []}
                  if uuid else {"env": {}, "args": []})
    if uuid:
        rec["uuid"] = uuid
    if row.get("bus"):
        rec["pci"] = "%02x:%02x.%x" % row["bus"]
    if not row.get("ok", True):
        # nvidia-smi lists it but can't really talk to it (lost, needs a reset, unknown error).
        rec.update(state="error", why="The NVIDIA driver reports a problem with this card: "
                   + (row.get("problem") or "it isn't responding") + ".")
        return rec
    tdev = _torch_device(row, t)
    if tdev and tdev.get("capability"):
        rec["capability"] = "%d.%d" % tuple(tdev["capability"])
    if t.get("error"):
        rec["why"] = t["error"]
    elif t.get("hip") or not t.get("cuda_build"):
        rec["why"] = f"This ComfyUI has the {_build_name(t)} of PyTorch, which can't use NVIDIA cards."
    elif not t.get("cuda"):
        rec["why"] = (f"PyTorch (CUDA {t.get('cuda_build')}) can't reach the NVIDIA driver; "
                      "updating the NVIDIA driver usually fixes this.")
    elif tdev is None or tdev.get("error"):
        rec["why"] = "PyTorch can't see this card."
    elif not _arch_ok(t, tdev.get("capability")):
        rec["why"] = (f"This ComfyUI's PyTorch {t.get('version', '')} doesn't support this card "
                      f"(sm_{tdev['capability'][0]}{tdev['capability'][1]}); it needs a newer PyTorch.")
    else:
        rec["usable"] = True
    return rec


def _other_record(vendor: str, n: int, name: str, vram, shared: bool, t: dict, extra_ram: int,
                  dml_guess: int) -> dict:
    """AMD / Intel adapter: which backend would drive it, and whether this ComfyUI can."""
    rec = _record(id=f"{vendor}:{n}", name=name, vendor=vendor, shared=shared,
                  vram_bytes=((vram or 0) + extra_ram // 2) if shared else vram)
    if shared and vram:
        rec["dedicated_bytes"] = vram
    low = name.lower()
    # ROCm (AMD) and XPU (Intel) builds of torch expose the cards directly; match by name.
    if vendor == "amd" and t.get("hip") and t.get("cuda"):
        idx = next((d["index"] for d in t.get("cuda_devices") or [] if d.get("name", "").lower() in low
                    or low in d.get("name", "").lower()), None)
        rec.update(backend="rocm", bind={"env": {"HIP_VISIBLE_DEVICES": str(idx if idx is not None else n)},
                                         "args": []})
        rec["usable"] = idx is not None
        rec["why"] = "" if idx is not None else "PyTorch (ROCm) can't see this card."
    elif vendor == "intel" and t.get("xpu"):
        names = [x.lower() for x in t["xpu"]]
        idx = next((i for i, x in enumerate(names) if x in low or low in x), None)
        rec.update(backend="xpu", bind={"env": {}, "args": ["--oneapi-device-selector",
                                                             f"level_zero:{idx if idx is not None else n}"]})
        rec["usable"] = idx is not None
        rec["why"] = "" if idx is not None else "PyTorch (Intel XPU) can't see this card."
    elif os.name == "nt":
        dml = t.get("directml")
        idx = None
        if dml:
            idx = next((i for i, x in enumerate(dml) if x.lower() in low or low in x.lower()), None)
        rec.update(backend="directml",
                   bind={"env": {}, "args": ["--directml", str(idx if idx is not None else dml_guess)]})
        if t.get("error"):
            rec["why"] = t["error"]
        elif dml is None:
            rec["why"] = f"This ComfyUI has the {_build_name(t)} of PyTorch; this card would need torch-directml."
        elif idx is None:
            rec["why"] = "torch-directml can't see this card."
        else:
            rec["usable"] = True
    else:
        rec.update(backend="rocm" if vendor == "amd" else "xpu")
        rec["why"] = (f"This ComfyUI has the {_build_name(t)} of PyTorch; this card would need the "
                      + ("ROCm" if vendor == "amd" else "Intel XPU") + " build.")
    if rec["usable"] and shared:
        rec["why"] = "Uses shared system memory (slower than a graphics card's own memory)."
    return rec


def _detect_windows(t: dict, smi: tuple | None = None) -> list:
    rows, smi_problem = smi if smi is not None else _nvidia_smi()
    adapters = _win_adapters()
    ram = total_ram()
    devs = []
    used_rows = set()
    # NVIDIA: pair Windows' adapter list with nvidia-smi rows by PCI slot (else by name).
    for a in [a for a in adapters if a["vendor"] == "nvidia"]:
        row = next((r for r in rows if r["index"] not in used_rows and a["bus"] and r["bus"]
                    and r["bus"][0] == a["bus"][0]), None)
        if row is None and not a["bus"]:
            row = next((r for r in rows if r["index"] not in used_rows and r["name"] == a["name"]), None)
        state, why = _state_from_code(a["code"])
        if row is not None:
            used_rows.add(row["index"])
            rec = _nvidia_record(row, t)
            rec["pnp"] = a["pnp"]
            if state != "ok":
                rec.update(state=state, usable=False, why=why)
        else:
            if state == "ok":
                said = _smi_problem_for(smi_problem, a["bus"])
                state, why = "error", ("The NVIDIA driver can't see this card"
                                       + (f" ({said})." if said else "."))
            rec = _record(id="", name=a["name"], vendor="nvidia", backend="cuda", vram_bytes=a["vram"],
                          state=state, why=why, pnp=a["pnp"])
            if a["bus"]:
                rec["pci"] = "%02x:%02x.%x" % a["bus"]
        devs.append(rec)
    for r in rows:                       # nvidia-smi rows Windows didn't list (rare)
        if r["index"] not in used_rows:
            devs.append(_nvidia_record(r, t))
    # AMD / Intel: numbered per vendor in PCI-slot order so the ids stay put.
    dml_guess = 0
    for vendor in ("amd", "intel"):
        mine = sorted([a for a in adapters if a["vendor"] == vendor], key=lambda a: (a["bus"] or (999,), a["pnp"]))
        for n, a in enumerate(mine):
            shared = _integrated(vendor, a["name"], a["vram"])
            rec = _other_record(vendor, n, a["name"], a["vram"], shared, t, ram, dml_guess)
            dml_guess += 1
            rec["pnp"] = a["pnp"]
            if a["bus"]:
                rec["pci"] = "%02x:%02x.%x" % a["bus"]
            state, why = _state_from_code(a["code"])
            if state != "ok":
                rec.update(state=state, usable=False, why=why)
            devs.append(rec)
    return devs


def _detect_mac(t: dict) -> list:
    code, out, _ = run_cmd(["system_profiler", "SPDisplaysDataType", "-json"], 30)
    gpus = []
    try:
        gpus = json.loads(out).get("SPDisplaysDataType", []) if code == 0 else []
    except ValueError:
        pass
    ram = total_ram()
    # MPS drives one GPU: the Apple chip, or on Intel Macs the discrete AMD card.
    pick = next((g for g in gpus if "apple" in (str(g.get("spdisplays_vendor", "")) + str(g.get("sppci_model", ""))).lower()),
                None) or next((g for g in gpus if "intel" not in str(g.get("sppci_model", "")).lower()), None) \
        or (gpus[0] if gpus else {})
    name = str(pick.get("sppci_model") or "Apple GPU")
    apple = "apple" in (name + str(pick.get("spdisplays_vendor", ""))).lower()
    vram = ram
    if not apple:
        m = re.match(r"([\d.]+)\s*(GB|MB)", str(pick.get("spdisplays_vram") or pick.get("_spdisplays_vram") or ""))
        if m:
            vram = int(float(m.group(1)) * (1e9 if m.group(2) == "GB" else 1e6))
    rec = _record(id="mps", name=name, vendor="apple" if apple else "amd", backend="mps", vram_bytes=vram,
                  shared=apple)
    if pick.get("sppci_cores"):
        rec["cores"] = str(pick["sppci_cores"])
    if t.get("error"):
        rec["why"] = t["error"]
    elif not t.get("mps"):
        rec["why"] = "This ComfyUI's PyTorch can't use the Mac's GPU (MPS)."
    else:
        rec["usable"] = True
        rec["why"] = "Uses the Mac's unified memory (shared with apps)." if apple else ""
    return [rec]


def _detect_linux(t: dict, smi: tuple | None = None) -> list:
    rows, _ = smi if smi is not None else _nvidia_smi()
    devs = [_nvidia_record(r, t) for r in rows]
    if shutil.which("rocm-smi"):
        code, out, _ = run_cmd(["rocm-smi", "--showproductname", "--showmeminfo", "vram", "--json"], 20)
        try:
            data = json.loads(out) if code == 0 else {}
        except ValueError:
            data = {}
        ram = total_ram()
        for card, info in sorted(data.items()):
            m = re.match(r"card(\d+)", card)
            if not m or not isinstance(info, dict):
                continue
            name = str(info.get("Card series") or info.get("Card Series") or info.get("Card model") or "AMD GPU")
            vram = next((int(v) for k, v in info.items() if "VRAM Total Memory" in k and str(v).isdigit()), None)
            devs.append(_other_record("amd", int(m.group(1)), name, vram, False, t, ram, 0))
    return devs


def _cpu_record(t: dict) -> dict:
    rec = _record(id="cpu", name=_cpu_name(), vendor="cpu", backend="cpu", vram_bytes=total_ram() or None,
                  shared=True, bind={"env": {}, "args": ["--cpu"]})
    if t.get("error"):
        rec["why"] = t["error"]
    else:
        rec["usable"] = True
        rec["why"] = "Very slow (minutes per image). Use it only when no graphics card is available."
    return rec


def _remember(home: str, devs: list) -> list:
    """Keep GPUs seen before (by id) so an unplugged one shows as "missing" instead of vanishing,
    and so a disabled NVIDIA card (no uuid from nvidia-smi) keeps its usual id."""
    path = os.path.join(home, "devices_seen.json")
    seen = _load(path, {})
    now = time.time()
    present = set()
    for d in devs:
        if not d["id"]:                  # NVIDIA card nvidia-smi can't see: reuse the id we knew
            known = next((k for k, v in seen.items() if v.get("pnp") and v.get("pnp") == d.get("pnp")), None)
            d["id"] = known or "nvidia:pnp-" + hashlib.sha1(
                (d.get("pnp") or d.get("pci") or d["name"]).encode()).hexdigest()[:12]
        if d["state"] != "ok" and not d.get("vram_bytes") and isinstance(seen.get(d["id"]), dict):
            d["vram_bytes"] = seen[d["id"]].get("vram_bytes")
        present.add(d["id"])
        if d["state"] == "ok" or d["id"] not in seen:
            seen[d["id"]] = {"name": d["name"], "vendor": d["vendor"], "backend": d["backend"],
                             "vram_bytes": d["vram_bytes"], "shared": d["shared"], "pnp": d.get("pnp"),
                             "bind": d["bind"], "last_seen": now}
        else:
            seen[d["id"]]["last_seen"] = now
    for k, v in list(seen.items()):
        if k in present:
            continue
        if now - v.get("last_seen", 0) > MISSING_DAYS * 86400:
            del seen[k]
            continue
        devs.append(_record(id=k, name=v.get("name", k), vendor=v.get("vendor", ""), backend=v.get("backend", ""),
                            vram_bytes=v.get("vram_bytes"), shared=bool(v.get("shared")), state="missing",
                            why="Not connected right now (last seen " +
                                time.strftime("%Y-%m-%d %H:%M", time.localtime(v.get("last_seen", now))) + ").",
                            bind=v.get("bind") or {"env": {}, "args": []}))
    try:
        _save(path, seen)
    except OSError:
        pass
    return devs


# --------------------------------------------------------------------------------- API
def detect(home: str, comfy_python: str, refresh: bool = False) -> dict:
    """{"gpus": [device records], "torch": {...}, "checked": epoch seconds}.

    Cached in <home>/gpus.json for 10 minutes (per ComfyUI Python) unless refresh=True; only
    for 1 minute when a card is lost, disabled, missing or not accounted for by the torch probe.
    """
    os.makedirs(home, exist_ok=True)
    path = os.path.join(home, "gpus.json")
    key = os.path.abspath(comfy_python or "")
    cached = _load(path, None)
    if (not refresh and isinstance(cached, dict) and isinstance(cached.get("answer"), dict)
            and cached.get("python") == key
            and 0 <= time.time() - cached.get("at", 0) < cached.get("ttl", CACHE_SECONDS)):
        return cached["answer"]
    mac = sys.platform == "darwin"
    # nvidia-smi first: the torch probe's cache is checked against the cards present right now.
    smi = ([], None) if mac else _nvidia_smi()
    t = probe_torch(home, comfy_python, max_age=CACHE_SECONDS if refresh else None,
                    nvidia=None if mac else smi[0])
    if os.name == "nt":
        devs = _detect_windows(t, smi)
    elif mac:
        devs = _detect_mac(t)
    else:
        devs = _detect_linux(t, smi)
    devs = _remember(home, devs)
    devs.append(_cpu_record(t))
    answer = {"gpus": devs, "torch": _torch_summary(t), "checked": time.time()}
    # A lost / disabled / unplugged card, or one the probe missed, may come back any moment:
    # check again soon instead of steering work to another card (or the CPU) for 10 minutes.
    degraded = (bool(smi[1]) or not _probe_covers(t, smi[0])
                or any(d["state"] != "ok" for d in devs if d["id"] != "cpu"))
    if not t.get("probe_failed"):        # don't keep an answer from a failed check
        try:
            _save(path, {"python": key, "at": time.time(), "answer": answer,
                         "ttl": DEGRADED_SECONDS if degraded else CACHE_SECONDS})
        except OSError:
            pass
    return answer


def default_image_devices(devs: list) -> list:
    """The default "image" assignment: every usable GPU, biggest dedicated memory first;
    the CPU only when there is no usable GPU at all."""
    gpus = [d for d in devs if d["usable"] and d["id"] != "cpu"]
    gpus.sort(key=lambda d: (bool(d.get("shared")), -(d.get("vram_bytes") or 0)))
    if gpus:
        return [d["id"] for d in gpus]
    return ["cpu"] if any(d["id"] == "cpu" and d["usable"] for d in devs) else []


# ------------------------------------------------------------------- chat (Ollama) devices
# Ollama brings its own CUDA / ROCm / Vulkan / Metal runtimes, so whether it can use a device
# doesn't depend on ComfyUI's PyTorch. A private `ollama serve` is bound to one device by
# hiding every GPU from each of its backends and then showing exactly that one again.
OLLAMA_HIDE_ALL = {"CUDA_VISIBLE_DEVICES": "-1", "HIP_VISIBLE_DEVICES": "-1", "ROCR_VISIBLE_DEVICES": "-1",
                   "GGML_VK_VISIBLE_DEVICES": "-1", "OLLAMA_VULKAN": "0"}
OLLAMA_MIN_CAPABILITY = 5.0         # oldest NVIDIA compute capability Ollama's CUDA runners support


def llm_support(d: dict) -> dict:
    """Can a private `ollama serve` use this device, and the environment that binds it to that
    device alone: {"usable": bool, "why": str, "env": {...}}."""
    did, vendor = d.get("id") or "", d.get("vendor") or ""
    if did == "cpu":
        if sys.platform == "darwin":
            return {"usable": False, "env": {},
                    "why": "On a Mac, Ollama decides between the processor and the GPU itself; use the Mac's GPU entry."}
        return {"usable": True, "env": dict(OLLAMA_HIDE_ALL),
                "why": "Slow: chat runs on the processor. Use it only when no graphics card is free."}
    if d.get("state", "ok") != "ok":
        return {"usable": False, "env": {}, "why": d.get("why") or "This card isn't working right now."}
    if did == "mps":
        if vendor == "apple":
            return {"usable": True, "env": {}, "why": "Uses the Mac's unified memory (shared with apps)."}
        return {"usable": True, "env": {}, "why": "On Intel Macs Ollama runs chat on the processor."}
    if vendor == "nvidia":
        uuid = d.get("uuid") or ((d.get("bind") or {}).get("env") or {}).get("CUDA_VISIBLE_DEVICES")
        if not uuid or not str(uuid).upper().startswith("GPU-"):
            return {"usable": False, "env": {}, "why": d.get("why") or "The NVIDIA driver can't see this card."}
        try:
            cap = float(d.get("capability") or 0)
        except (TypeError, ValueError):
            cap = 0.0
        if cap and cap < OLLAMA_MIN_CAPABILITY:
            return {"usable": False, "env": {}, "why": f"This card (compute {d['capability']}) is too old for Ollama."}
        env = dict(OLLAMA_HIDE_ALL)
        env.update({"CUDA_DEVICE_ORDER": "PCI_BUS_ID", "CUDA_VISIBLE_DEVICES": str(uuid)})
        return {"usable": True, "env": env, "why": ""}
    return {"usable": False, "env": {},
            "why": "Chat (Ollama) on AMD and Intel graphics isn't set up on this host yet; use an NVIDIA card "
                   "or the processor."}


def default_llm_devices(devs: list) -> list:
    """The default "llm" assignment: every device Ollama can use, biggest dedicated memory first;
    the CPU only when there is no such graphics card."""
    ok = [d for d in devs if d.get("id") and d["id"] != "cpu" and llm_support(d)["usable"]]
    ok.sort(key=lambda d: (bool(d.get("shared")), -(d.get("vram_bytes") or 0)))
    if ok:
        return [d["id"] for d in ok]
    return ["cpu"] if any(d.get("id") == "cpu" and llm_support(d)["usable"] for d in devs) else []


def short_name(d: dict) -> str:
    """'RTX 5070 Ti' from 'NVIDIA GeForce RTX 5070 Ti' — for window titles and messages."""
    n = re.sub(r"\((TM|R)\)", "", d.get("name") or "").strip()
    n = re.sub(r"^(NVIDIA\s+GeForce\s+|NVIDIA\s+|AMD\s+|Intel\s+)", "", n)
    return re.sub(r"\s+", " ", n).strip() or d.get("id", "device")


if __name__ == "__main__":       # handy for a quick look: python gpus.py [home]
    h = sys.argv[1] if len(sys.argv) > 1 else os.path.join(os.path.expanduser("~"), "ai-host")
    print(json.dumps(detect(h, sys.executable, refresh=True), indent=1))
