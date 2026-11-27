#!/usr/bin/env python3
"""AI Suite first-time setup - the same file on Windows, macOS and Linux.

    python setup.py            (Windows; or double-click "AI Suite.bat", which runs it the first time)
    python3 setup.py           (macOS / Linux; or "AI Suite.command" / ./ai-suite.sh)

What it does, in order (nothing outside this folder unless you say yes):
  1. checks this Python (3.9 or newer is needed)
  2. makes the app's own Python folder, .venv, here
  3. installs what the app needs into it (from requirements.txt; on Linux the window toolkit too)
  4. says whether ComfyUI (pictures) and Ollama (chat) are on this computer, and where to get them
  5. says what the network needs (the firewall question Windows / macOS ask; ports on Linux)
  6. offers a shortcut (Windows desktop, Linux app menu), then opens AI Suite

Options:
  --yes          answer yes to every question (no prompts)
  --no-launch    don't open AI Suite at the end
  --no-shortcut  don't offer a shortcut
  --host-only    this computer only shares its cards: nothing to install (the host server is plain
                 Python); just checks and says how to start it ("Start host")
  --system-gtk   Linux: use the system's GTK window toolkit (python3-gi) instead of installing Qt

Standard library only; safe to run again (it skips what is already done).
"""
from __future__ import annotations

import os
import platform
import shutil
import subprocess
import sys

APP_DIR = os.path.dirname(os.path.abspath(__file__))
VENV = os.path.join(APP_DIR, ".venv")
# A ready-to-run copy (offline.py) brings its own Python and libraries in .venv, marked by this file;
# .venv/first-run says setup hasn't run with it yet (the launchers look for it).
RUNTIME_MARKER = os.path.join(VENV, "ai-suite-runtime.json")
FIRST_RUN = os.path.join(VENV, "first-run")
IS_WIN = os.name == "nt"
IS_MAC = sys.platform == "darwin"
IS_LINUX = sys.platform.startswith("linux")
MIN_PY = (3, 9)
HOST_PORT, DISCOVERY_PORT, ENGINE_PORT, DOOR_OFFSET = 47800, 47801, 8188, 1000

try:                                    # (a Windows console that can't show a character never stops setup)
    sys.stdout.reconfigure(errors="replace")
    sys.stderr.reconfigure(errors="replace")
except Exception:  # noqa: BLE001
    pass


def say(text: str = "") -> None:
    print(text, flush=True)


def step(text: str) -> None:
    say()
    say("== " + text)


def ask(question: str, default: bool, assume_yes: bool) -> bool:
    if assume_yes or not sys.stdin or not sys.stdin.isatty():
        return default if not assume_yes else True
    hint = "[Y/n]" if default else "[y/N]"
    try:
        ans = input(f"{question} {hint} ").strip().lower()
    except EOFError:
        return default
    return default if not ans else ans in ("y", "yes")


def venv_python(windowed: bool = False) -> str:
    if IS_WIN:
        return os.path.join(VENV, "Scripts", "pythonw.exe" if windowed else "python.exe")
    return os.path.join(VENV, "bin", "python")


def bundled() -> dict | None:
    """What came with a ready-to-run copy ({"target", "python", "packages"}), or None."""
    try:
        import json
        with open(RUNTIME_MARKER, encoding="utf-8") as f:
            m = json.load(f)
        return m if isinstance(m, dict) else None
    except (OSError, ValueError):
        return None


def this_system() -> str:
    m = platform.machine().lower()
    arm = m in ("arm64", "aarch64")
    if IS_WIN:
        return "windows-arm64" if arm else "windows-x64"
    if IS_MAC:
        return "mac-arm64" if arm else "mac-x64"
    return "linux-arm64" if arm else "linux-x64"


SYSTEM_WORDS = {"windows-x64": "Windows", "mac-arm64": "a Mac with an Apple chip", "mac-x64": "a Mac with an Intel chip",
                "linux-x64": "Linux on a 64-bit PC"}


def unblock_folder() -> None:
    """A ready-to-run copy that was downloaded carries the system's "from the internet" mark on every file,
    which can stop its own Python from starting. Take it off - this folder only."""
    try:
        if IS_WIN:
            for d, _, files in os.walk(APP_DIR):
                for f in files:
                    try:
                        os.remove(os.path.join(d, f) + ":Zone.Identifier")
                    except OSError:
                        pass
        elif IS_MAC:
            subprocess.call(["xattr", "-dr", "com.apple.quarantine", APP_DIR],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception:  # noqa: BLE001 - never stops setup
        pass


def run(cmd: list, check: bool = True) -> int:
    say("   $ " + " ".join(f'"{c}"' if " " in c else c for c in cmd))
    code = subprocess.call(cmd, cwd=APP_DIR)
    if check and code != 0:
        raise SystemExit(f"\nThat step failed (exit code {code}). Read the lines above, fix what they "
                         "say, then run setup again - it carries on from where it stopped.")
    return code


# ----------------------------------------------------------------------------- 1. Python
def check_python() -> None:
    step("1. Python")
    v = sys.version_info
    say(f"   This is Python {v.major}.{v.minor}.{v.micro} at {sys.executable}")
    if (v.major, v.minor) < MIN_PY:
        raise SystemExit(f"\nAI Suite needs Python {MIN_PY[0]}.{MIN_PY[1]} or newer. Get it from "
                         "https://www.python.org/downloads/ (Windows: tick \"Add python.exe to PATH\"), "
                         "then run setup again.")
    try:
        import venv  # noqa: F401
        import ensurepip  # noqa: F401
    except ImportError:
        hint = ("sudo apt install python3-venv" if shutil.which("apt") else
                "sudo dnf install python3-virtualenv" if shutil.which("dnf") else
                "install your system's python3-venv package")
        raise SystemExit(f"\nThis Python can't make the app's own Python folder (no venv / ensurepip). "
                         f"On this system: {hint}, then run setup again.")


# ----------------------------------------------------------------------------- 2-3. .venv + packages
def requirements() -> list:
    """requirements.txt without the build-only tools; Linux: the window toolkit (Qt) too."""
    reqs = []
    with open(os.path.join(APP_DIR, "requirements.txt"), encoding="utf-8") as f:
        for line in f:
            line = line.split("#", 1)[0].strip()
            if not line or line.lower().startswith("pyinstaller"):
                continue
            reqs.append(line)
    return reqs


def make_venv(system_gtk: bool) -> None:
    step("2. The app's own Python folder (.venv)")
    py = venv_python()
    b = bundled()
    if b and os.path.isfile(py):
        say(f"   It came with this copy (Python {b.get('python', '')}) - nothing to make.")
        return
    if os.path.isfile(py):
        say("   Already there - kept.")
        return
    cmd = [sys.executable, "-m", "venv"] + (["--system-site-packages"] if system_gtk else []) + [VENV]
    run(cmd)


def install_packages(system_gtk: bool) -> None:
    step("3. What the app needs (this can take a few minutes the first time)")
    b = bundled()
    if b and b.get("packages") and os.path.isfile(venv_python()):
        say("   Everything the app needs came with this copy - nothing to download.")
        return
    py = venv_python()
    run([py, "-m", "pip", "install", "--upgrade", "pip"], check=False)
    reqs = requirements()
    if IS_LINUX and not system_gtk:
        # pywebview draws its window with GTK or Qt on Linux. Qt comes from pip (no sudo);
        # the system's GTK needs --system-gtk (and the python3-gi packages).
        reqs = [("pywebview[qt]" + r[len("pywebview"):]) if r.lower().startswith("pywebview") else r
                for r in reqs]
    code = run([py, "-m", "pip", "install"] + reqs, check=False)
    if code != 0 and IS_LINUX and not system_gtk:
        say("\n   Qt couldn't be installed from pip on this computer (common on ARM boards).")
        say("   Use the system's GTK instead:")
        say("     sudo apt install python3-gi gir1.2-webkit2-4.1     (Debian / Ubuntu / Raspberry Pi OS)")
        say("     sudo dnf install python3-gobject webkit2gtk4.1     (Fedora)")
        say("   then delete the .venv folder here and run:  python3 setup.py --system-gtk")
        raise SystemExit(1)
    if code != 0:
        raise SystemExit("\nInstalling the app's packages failed - read the lines above (often no internet, "
                         "or a proxy), then run setup again.")
    if IS_LINUX and system_gtk:
        ok = subprocess.call([py, "-c", "import gi; gi.require_version('WebKit2', '4.1')"],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) == 0 or \
            subprocess.call([py, "-c", "import gi; gi.require_version('WebKit2', '4.0')"],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) == 0
        if not ok:
            say("   GTK's web view isn't installed yet:  sudo apt install python3-gi gir1.2-webkit2-4.1")


# ----------------------------------------------------------------------------- 4. ComfyUI / Ollama
def comfy_candidates() -> list:
    home = os.path.expanduser("~")
    out = []
    if IS_WIN:
        for base in (r"C:\ComfyUI_windows_portable", r"D:\ComfyUI_windows_portable", r"E:\ComfyUI_windows_portable",
                     os.path.join(home, "ComfyUI_windows_portable"),
                     os.path.join(home, "Desktop", "ComfyUI_windows_portable")):
            out.append((os.path.join(base, "ComfyUI"), os.path.join(base, "python_embeded", "python.exe")))
        for base in (r"C:\ComfyUI", r"D:\ComfyUI", os.path.join(home, "ComfyUI"), os.path.join(home, "Documents", "ComfyUI")):
            out += [(base, os.path.join(base, v, "Scripts", "python.exe")) for v in (".venv", "venv")]
    else:
        for base in (os.path.join(home, "ComfyUI"), os.path.join(home, "comfy", "ComfyUI"),
                     os.path.join(home, "Documents", "ComfyUI"), os.path.join(home, "Desktop", "ComfyUI")):
            out += [(base, os.path.join(base, v, "bin", "python")) for v in (".venv", "venv")]
    return out


def find_comfy():
    for root, py in comfy_candidates():
        if os.path.isfile(os.path.join(root, "main.py")) and os.path.isfile(py):
            return root, py
    return None


def find_ollama():
    names = ["ollama.exe"] if IS_WIN else ["ollama"]
    cands = []
    if IS_WIN:
        la = os.environ.get("LOCALAPPDATA") or os.path.join(os.path.expanduser("~"), "AppData", "Local")
        cands += [os.path.join(la, "Programs", "Ollama", "ollama.exe"),
                  os.path.join(os.environ.get("ProgramFiles") or r"C:\Program Files", "Ollama", "ollama.exe")]
    else:
        cands += ["/usr/local/bin/ollama", "/opt/homebrew/bin/ollama", "/usr/bin/ollama",
                  "/Applications/Ollama.app/Contents/Resources/ollama"]
    for c in cands:
        if os.path.isfile(c):
            return c
    for n in names:
        w = shutil.which(n)
        if w:
            return w
    return None


def report_engines() -> None:
    step("4. Pictures and chat on THIS computer (optional - not needed to use another computer's cards)")
    c = find_comfy()
    if c:
        say(f"   ComfyUI (pictures): found at {c[0]}")
    else:
        say("   ComfyUI (pictures): not found. Only needed to make pictures on this computer or share its card.")
        # (AI Suite runs ComfyUI itself, one per card: it needs ComfyUI's own folder and Python - the
        # portable build on Windows, a plain install elsewhere; the ComfyUI desktop app isn't one of those)
        if IS_WIN:
            say("     NVIDIA card: the portable build - https://github.com/comfyanonymous/ComfyUI/releases"
                " (unzip it to C:\\ComfyUI_windows_portable)")
        else:
            say("     git clone https://github.com/comfyanonymous/ComfyUI ~/ComfyUI, then in that folder:")
            say("       python3 -m venv .venv && .venv/bin/pip install torch torchvision torchaudio "
                "-r requirements.txt")
            if not IS_MAC:
                say("     (AMD cards: torch's ROCm build - see https://pytorch.org/get-started/locally/)")
        say("     Somewhere else? AI Suite's Host settings can point at it later.")
    o = find_ollama()
    say(f"   Ollama (chat): {'found at ' + o if o else 'not found. Only needed to chat on this computer or share chat - https://ollama.com/download'}")


# ----------------------------------------------------------------------------- 5. network
def report_network() -> None:
    step("5. Your network")
    say(f"   Computers find each other on the local network (UDP {DISCOVERY_PORT}) and talk on TCP {HOST_PORT};")
    say(f"   a shared ComfyUI is reached on its own port too ({ENGINE_PORT + DOOR_OFFSET} and up).")
    if IS_WIN:
        say("   The first time this computer shares its cards, Windows asks whether Python may use the network:")
        say("   allow it on Private networks. (If your Wi-Fi is set to Public, set it to Private first:")
        say("   Settings > Network & internet > your network > Private network.)")
    elif IS_MAC:
        say("   The first time this computer shares its cards, macOS asks whether Python may accept incoming")
        say("   connections: click Allow.")
    else:
        lines = []
        if shutil.which("ufw"):
            lines = [f"sudo ufw allow {HOST_PORT}/tcp", f"sudo ufw allow {DISCOVERY_PORT}/udp",
                     f"sudo ufw allow {ENGINE_PORT + DOOR_OFFSET}:{ENGINE_PORT + DOOR_OFFSET + 15}/tcp"]
        elif shutil.which("firewall-cmd"):
            lines = [f"sudo firewall-cmd --permanent --add-port={HOST_PORT}/tcp",
                     f"sudo firewall-cmd --permanent --add-port={DISCOVERY_PORT}/udp",
                     f"sudo firewall-cmd --permanent --add-port={ENGINE_PORT + DOOR_OFFSET}-"
                     f"{ENGINE_PORT + DOOR_OFFSET + 15}/tcp",
                     "sudo firewall-cmd --reload"]
        if lines:
            say("   Linux doesn't ask. If this computer will SHARE its cards and its firewall is on, run once:")
            for ln in lines:
                say("     " + ln)
        else:
            say("   No firewall tool found (ufw / firewalld): nothing to open.")


# ----------------------------------------------------------------------------- 6. shortcut + launch
def make_shortcut() -> None:
    if IS_WIN:
        desk = os.path.join(os.path.expanduser("~"), "Desktop")
        lnk = os.path.join(desk, "AI Suite.lnk")
        ps = ("$s=(New-Object -ComObject WScript.Shell).CreateShortcut($env:AIS_LNK);"
              "$s.TargetPath=$env:AIS_PY;$s.Arguments='\"'+$env:AIS_MAIN+'\"';"
              "$s.WorkingDirectory=$env:AIS_DIR;$s.Description='AI Suite';$s.Save()")
        env = dict(os.environ, AIS_LNK=lnk, AIS_PY=venv_python(windowed=True),
                   AIS_MAIN=os.path.join(APP_DIR, "suite.py"), AIS_DIR=APP_DIR)
        code = subprocess.call(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps], env=env)
        say(f"   {'Made' if code == 0 else 'Could not make'} the desktop shortcut {lnk}")
    elif IS_LINUX:
        apps = os.path.join(os.environ.get("XDG_DATA_HOME") or os.path.join(os.path.expanduser("~"), ".local", "share"),
                            "applications")
        os.makedirs(apps, exist_ok=True)
        path = os.path.join(apps, "ai-suite.desktop")
        sh = os.path.join(APP_DIR, "ai-suite.sh")
        with open(path, "w", encoding="utf-8") as f:
            f.write("[Desktop Entry]\nType=Application\nName=AI Suite\nComment=Pictures and chat on your own "
                    f"cards and your network's\nExec=\"{sh}\"\nPath={APP_DIR}\nTerminal=false\n"
                    "Categories=Graphics;Utility;\n")
        os.chmod(path, 0o755)
        say(f"   Added AI Suite to your app menu ({path}).")
    else:
        say("   macOS: open AI Suite with \"AI Suite.command\" in this folder (drag it to the Dock to keep it there).")


def launch() -> None:
    py = venv_python(windowed=True)
    kw = {}
    if IS_WIN:
        kw["creationflags"] = 0x00000008 | 0x00000200          # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
    else:
        kw["start_new_session"] = True
    subprocess.Popen([py, os.path.join(APP_DIR, "suite.py")], cwd=APP_DIR, stdin=subprocess.DEVNULL,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **kw)
    say("   AI Suite is opening.")


def make_executable() -> None:
    """Launchers unzipped on macOS / Linux lose their run permission: give it back (this folder only)."""
    if IS_WIN:
        return
    for name in ("AI Suite.command", "Start host.command", "ai-suite.sh", "start-host.sh"):
        p = os.path.join(APP_DIR, name)
        if os.path.isfile(p):
            try:
                os.chmod(p, os.stat(p).st_mode | 0o111)
            except OSError:
                pass


def main(argv: list) -> int:
    opts = set(a for a in argv if a.startswith("--"))
    unknown = opts - {"--yes", "--no-launch", "--no-shortcut", "--host-only", "--system-gtk", "--help", "-h"}
    if "--help" in opts or "-h" in argv or unknown:
        say(__doc__)
        return 2 if unknown else 0
    yes = "--yes" in opts
    say(f"AI Suite setup - {platform.system()} {platform.release()} ({platform.machine()})")
    say(f"Folder: {APP_DIR}")
    check_python()
    make_executable()
    if "--host-only" in opts:
        report_engines()
        report_network()
        step("Done")
        start = ("double-click \"Start host.bat\"" if IS_WIN else "double-click \"Start host.command\"" if IS_MAC
                 else "run ./start-host.sh")
        say(f"   This computer's host server needs nothing installed: {start} to share its cards.")
        return 0
    system_gtk = "--system-gtk" in opts
    b = bundled()
    if b:
        if b.get("target") != this_system():
            raise SystemExit(f"\nThis copy is the ready-to-run one for {SYSTEM_WORDS.get(b.get('target'), b.get('target'))}, "
                             f"and this computer is {SYSTEM_WORDS.get(this_system(), this_system())}. Ask for the file "
                             f"made for this computer (or the small one that works anywhere with Python).")
        unblock_folder()
    make_venv(system_gtk)
    install_packages(system_gtk)
    report_engines()
    report_network()
    step("6. Finish")
    if "--no-shortcut" not in opts and not IS_MAC and ask("Add an AI Suite shortcut?", True, yes):
        make_shortcut()
    elif IS_MAC:
        make_shortcut()
    if b:
        try:
            os.remove(FIRST_RUN)                   # (the launchers now open AI Suite straight away)
        except OSError:
            pass
    if "--no-launch" not in opts:
        launch()
    say()
    say("Setup is done. Next time just open AI Suite (the shortcut, or the launcher in this folder).")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except KeyboardInterrupt:
        say("\nStopped. Run setup again any time; it carries on from where it stopped.")
        sys.exit(1)
