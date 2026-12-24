"""What a person does on a computer that never had Reddit Tracker: download it, open the start file, click the icon,
update it, quit it. With screenshots.

    python tests/real_start.py SCREENSHOTS         Windows, Linux (with a desktop) or a Mac
    python tests/real_start.py SCREENSHOTS --pi    the always-on setup for a Raspberry Pi

Only for GitHub's throwaway test computers (.github/workflows/test.yml): it uses the real data folder, the real app
menu and the usual port, and it stops programs. So it refuses to run anywhere else.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from rt import VERSION, icon, paths, server  # noqa: E402

WINDOWS, MAC = os.name == "nt", sys.platform == "darwin"
LINUX = not (WINDOWS or MAC)
OLD = "f37e52c"  # version 1.1.0, which has no icon
NEXT = "1.99.0"
PORT = server.DEFAULT_PORT
DATA = paths.default_data_dir()
SHOTS = Path(sys.argv[1] if len(sys.argv) > 1 else "screenshots").resolve()
wrong: list[str] = []
_shell = None
if WINDOWS:  # GitHub's own PowerShell is another version, and Windows' one would load that one's parts
    os.environ.pop("PSModulePath", None)


# -------------------------------------------------------------------- small tools

def say(text: str) -> None:
    text = re.sub(r"key=[\w-]+", "key=…", text)
    print(text.encode("ascii", "replace").decode("ascii"), flush=True)


def check(words: str, right: bool, detail: object = "") -> bool:
    say(f"  {'ok  ' if right else 'FAIL'} {words}" + (f"\n       {detail}" if detail and not right else ""))
    if not right:
        wrong.append(words)
        shot(f"wrong-{len(wrong)}")
    return right


def step(words: str) -> None:
    say(f"\n== {words}")


def until(test, seconds: float = 60):
    """What test() answers as soon as it's something, or its last answer."""
    end = time.monotonic() + seconds
    while True:
        answer = test()
        if answer or time.monotonic() > end:
            return answer
        time.sleep(0.25)


def powershell(command: str) -> str:
    """One PowerShell that stays open: on a slow computer each new one takes half a minute."""
    global _shell
    if not _shell:
        _shell = subprocess.Popen(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", "-"],
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        powershell("[Console]::OutputEncoding=[Text.Encoding]::UTF8; $ProgressPreference='SilentlyContinue'")
    _shell.stdin.write(f"{command}\n'--said--'\n".encode("ascii"))  # one line: it answers line by line
    _shell.stdin.flush()
    said = []
    for line in iter(_shell.stdout.readline, b""):
        text = line.decode("utf-8", "replace").strip("\ufeff\r\n")
        if text == "--said--":
            return "\n".join(said).strip()
        said.append(text)
    raise RuntimeError("PowerShell closed: " + "\n".join(said)[-500:])


def shot(name: str) -> None:
    """A picture of the whole screen."""
    SHOTS.mkdir(parents=True, exist_ok=True)
    out = SHOTS / f"{name}.png"
    try:
        if WINDOWS:
            powershell("Add-Type -AssemblyName System.Windows.Forms,System.Drawing; "
                       "$b=[Windows.Forms.SystemInformation]::VirtualScreen; "
                       "$i=New-Object Drawing.Bitmap $b.Width,$b.Height; "
                       "[Drawing.Graphics]::FromImage($i).CopyFromScreen($b.Location,[Drawing.Point]::Empty,$b.Size); "
                       f"$i.Save('{out}')")
        else:
            subprocess.run(["screencapture", "-x", str(out)] if MAC else ["import", "-window", "root", str(out)],
                           stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30, check=False)
    except Exception as e:
        say(f"  (no screenshot: {type(e).__name__})")


def programs() -> list[tuple[int, str]]:
    """Every program: (its number, its command)."""
    if WINDOWS:
        rows = json.loads(powershell("Get-CimInstance Win32_Process | Select-Object ProcessId,Name,CommandLine | "
                                     "ConvertTo-Json -Compress"))
        return [(r["ProcessId"], f"{r['Name']} {r['CommandLine'] or ''}") for r in rows]
    listed = subprocess.run(["ps", "-axo", "pid=,command="], stdout=subprocess.PIPE, check=True).stdout
    return [(int(line.split(None, 1)[0]), line.split(None, 1)[1]) for line in listed.decode("utf-8", "replace")
            .splitlines() if len(line.split(None, 1)) == 2]


def trackers() -> list[tuple[int, str]]:
    return [(n, c) for n, c in programs() if re.match(r"(\S*/)?python", c, re.I) and "reddit_tracker.py" in c
            or "Python.app" in c and "reddit_tracker.py" in c]


def running(version: str | None = None) -> dict | None:
    """This account's Reddit Tracker (of this version), if it's open."""
    answer = server.look(PORT, DATA)
    return answer if answer and answer["mine"] and version in (None, answer["version"]) else None


def opened() -> int:
    """How often a browser has opened the page with the key."""
    log = DATA / "log.txt"
    return log.read_text(encoding="utf-8").count("GET / 302") if log.exists() else 0


def page(path: str = "/") -> int:
    """What the browser gets with this computer's key."""
    request = urllib.request.Request(f"http://127.0.0.1:{PORT}{path}", headers={
        "Cookie": f"{server.local_cookie(PORT)}={server.saved_key(DATA)}"})
    with urllib.request.urlopen(request, timeout=10) as r:
        return r.status


def quit_it() -> None:
    problem = icon.close_running(DATA)
    check("quits when asked", not problem and not until(lambda: not trackers(), 20) is False, problem)
    check("no program is left running", not trackers(), trackers())
    if MAC:  # the icon in the Dock closes too
        inside = str(icons()[0] / "Contents")
        check("its Dock icon is closed", until(lambda: not [c for _, c in programs() if c.startswith(inside)], 20))


def download(what: str, folder: Path) -> Path:
    """The zip that GitHub gives people, unzipped like they do."""
    shutil.rmtree(folder, ignore_errors=True)
    folder.mkdir(parents=True)
    packed = folder / "download.zip"
    subprocess.run(["curl", "-sSfL", "--retry", "3", "-o", str(packed),
                    f"https://github.com/{os.environ['GITHUB_REPOSITORY']}/archive/{what}.zip"], check=True, timeout=120)
    if WINDOWS:
        subprocess.run(["powershell", "-NoProfile", "-Command", "$ProgressPreference='SilentlyContinue'; Expand-Archive "
                        "-LiteralPath $env:RT_ZIP -DestinationPath $env:RT_TO"], check=True,
                       env={**os.environ, "RT_ZIP": str(packed), "RT_TO": str(folder)})
    else:
        subprocess.run(["unzip", "-q", str(packed), "-d", str(folder)], check=True)
    packed.unlink()
    app, = folder.iterdir()
    if WINDOWS:  # Explorer marks what it unzips as downloaded (the start file itself would only ask "are you sure")
        for file in app.rglob("*"):
            if file.is_file() and file.suffix != ".bat":
                with open(f"{file}:Zone.Identifier", "w", encoding="ascii") as f:
                    f.write("[ZoneTransfer]\r\nZoneId=3\r\n")
    return app


def start_file(app: Path) -> tuple[int, str]:
    """Open the start file in a window, and press Enter when it waits."""
    if WINDOWS:
        command = f'cmd /s /c ""{app / "start-windows.bat"}""'
    elif MAC:
        command = [str(app / "start-mac.command")]
    else:
        command = ["script", "-qec", "bash start-linux.sh", "/dev/null"]
    done = subprocess.run(command, cwd=app, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                          timeout=400, check=False)
    text = done.stdout.decode("utf-8", "replace").replace("\r", "").strip()
    say("  | " + text.replace("\n", "\n  | "))
    return done.returncode, text


def icons() -> list[Path]:
    if WINDOWS:
        return [Path(icon.known_folder(which)) / f"{icon.NAME}.lnk" for which in (icon.START_MENU, icon.DESKTOP)]
    if MAC:
        return [icon.mac_folder() / f"{icon.NAME}.app"]
    return [DATA.parent / "applications" / "reddit-tracker.desktop"]


def click(which: int = 0) -> None:
    link = icons()[which]
    if WINDOWS:
        os.startfile(link)
    else:
        subprocess.run(["open", str(link)] if MAC else ["gtk-launch", link.name], stdin=subprocess.DEVNULL,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60, check=False)


def on_screen() -> list[int]:
    """The programs that have a window on a Mac's screen, the front one first."""
    tool = Path(tempfile.gettempdir()) / "windows"
    if not tool.exists():
        subprocess.run(["swiftc", "-o", str(tool), "-"], check=True, input=b"""import CoreGraphics
for window in CGWindowListCopyWindowInfo([.optionOnScreenOnly], kCGNullWindowID) as! [[String: Any]] {
    let box = window["kCGWindowBounds"] as! [String: Any]
    if (box["Height"] as! Double) > 60 { print(window["kCGWindowOwnerPID"]!) }
}
""")
    return [int(n) for n in subprocess.run([str(tool)], stdout=subprocess.PIPE, check=True).stdout.split()]


def box() -> int:
    """The box that Reddit Tracker shows when there's a problem: its number, or 0."""
    if WINDOWS:
        import ctypes
        find = ctypes.windll.user32.FindWindowW
        find.argtypes, find.restype = [ctypes.c_wchar_p] * 2, ctypes.c_void_p
        return find("#32770", icon.NAME) or 0
    if MAC:  # really on the screen, in front of the browser, not only its program
        listed, shown = programs(), on_screen()
        browser = {n for n, c in listed if "/Safari.app/" in c}
        front = shown[:next((i for i, n in enumerate(shown) if n in browser), len(shown))]
        return next((n for n, c in listed if "osascript" in c and "display alert" in c and n in front), 0)
    return next((n for n, c in programs() if re.match(r"(\S*/)?(zenity|kdialog|xmessage)\b", c)), 0)


def close_box() -> None:
    found = box()
    if WINDOWS and found:
        import ctypes
        ctypes.windll.user32.PostMessageW(ctypes.c_void_p(found), 0x10, 0, 0)  # WM_CLOSE
    elif found:
        os.kill(found, 15)
    until(lambda: not box(), 15)


def new_version(app: Path, version: str) -> None:
    file = app / "rt" / "__init__.py"
    file.write_text(re.sub(r'VERSION = "[^"]+"', f'VERSION = "{version}"', file.read_text(encoding="utf-8")),
                    encoding="utf-8")


# -------------------------------------------------------------------- a computer with a screen

def first_start(app: Path) -> None:
    step("The start file is double-clicked")
    began = time.monotonic()
    if WINDOWS:
        os.startfile(app / "start-windows.bat")
        opening = None
    elif MAC:
        opening = subprocess.Popen([str(app / "start-mac.command")], cwd=app, stdin=subprocess.DEVNULL)
    else:  # some file managers open no window for it: what it says is shown in a box
        opening = subprocess.Popen(["bash", "start-linux.sh"], cwd=app, stdin=subprocess.DEVNULL,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    there = bool(until(lambda: running(VERSION), 400))
    took, limit = time.monotonic() - began, 300 if shutil.which("pymanager") else 30  # which first gets Python itself
    check("Reddit Tracker opens", there, there or programs())
    check(f"soon enough ({took:.0f} s)", took < limit)
    check("the start file heard about it", until(lambda: not (DATA / icon.REPORT).exists(), 30))
    check("the browser opens its page", bool(until(opened, 60)))
    for n in range(1, 4):
        time.sleep(5)
        shot(f"1-first-start-{n}")
    check("the page works", page() == 200 and page("/api/status") == 200)
    if MAC:  # a page that can't go wrong, to compare the pictures with
        control = Path(tempfile.gettempdir()) / "control.html"
        control.write_text("<h1 style='font-size:200px'>Control</h1>", encoding="utf-8")
        subprocess.run(["open", "-a", "Safari", str(control)], check=False)
        time.sleep(8)
        shot("1-control")
    if WINDOWS:
        windows = [n for n, command in programs() if "start-windows.bat" in command]
        check("the start file's window waits until it's closed", bool(windows))
        for number in windows:  # the person closes it
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(number)], stdout=subprocess.DEVNULL, check=False)
    else:
        if LINUX:
            check("what the start file says is in a box", bool(until(box, 20)))
            close_box()
        check("the start file ends well", opening.wait(60) == 0, opening.returncode)
    time.sleep(1)
    check("it stays open when the start file's window is closed", bool(running(VERSION)))


def the_icon() -> None:
    step("The icon")
    for link in icons():
        check(f"it's there: {link}", link.exists())
    copy = DATA / icon.COPY
    if WINDOWS:
        for link in icons():
            what = json.loads(powershell(f"$l=(New-Object -ComObject WScript.Shell).CreateShortcut('{link}'); "
                                         "@{to=$l.TargetPath; with=$l.Arguments; icon=$l.IconLocation; "
                                         "in=$l.WorkingDirectory} | ConvertTo-Json -Compress"))
            say(f"       {what}")
            check("it opens the copy without a window", what["to"].lower().endswith("pythonw.exe")
                  and str(copy / "reddit_tracker.py") in what["with"], what)
            check("it has its picture", Path(what["icon"].rsplit(",", 1)[0]).is_file(), what)
        marked = [f for f in copy.rglob("*") if f.is_file() and os.path.exists(f"{f}:Zone.Identifier")]
        check("the copy isn't marked as downloaded", not marked, marked)
    elif LINUX:
        done = subprocess.run(["desktop-file-validate", str(icons()[0])], stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, check=False)
        check("the menu entry follows the rules", done.returncode == 0 and not done.stdout, done.stdout.decode())
        say("       " + icons()[0].read_text(encoding="utf-8").replace("\n", "\n       ").rstrip())
    check("one program, without a window", len(trackers()) == 1 and (not WINDOWS or "pythonw" in trackers()[0][1]),
          trackers())


def show_menu() -> None:
    """How it looks where people look for it."""
    step("Where people look for it")
    if WINDOWS:
        for name in ("msedge.exe", "wsl.exe"):  # their welcome pages are in the way
            subprocess.run(["taskkill", "/F", "/T", "/IM", name], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           check=False)
        powershell("Add-Type -AssemblyName System.Windows.Forms; [Windows.Forms.SendKeys]::SendWait('{ESC}'); "
                   "(New-Object -ComObject Shell.Application).MinimizeAll()")
        time.sleep(3)
        shot("2-desktop")
        powershell("[Windows.Forms.SendKeys]::SendWait('^{ESC}'); "
                   "Start-Sleep 3; [Windows.Forms.SendKeys]::SendWait('reddit'); Start-Sleep 5")
        shot("3-start-menu")
        powershell("[Windows.Forms.SendKeys]::SendWait('{ENTER}')")  # opens it like a person does
        check("it opens from the Start menu", bool(until(lambda: running(VERSION), 90)), programs())
    elif LINUX and shutil.which("xfce4-appfinder"):
        subprocess.Popen(["xfce4-appfinder"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL)
        time.sleep(4)
        subprocess.run(["xdotool", "type", "--delay", "80", "reddit"], check=False)
        time.sleep(2)
        shot("3-app-menu")
        subprocess.run(["xdotool", "key", "Return"], check=False)  # opens it like a person does
        check("it opens from the app menu", bool(until(lambda: running(VERSION), 60)), programs())
        time.sleep(4)
        shot("4-from-the-app-menu")


def a_problem() -> None:
    step("Its file with the numbers can't be used: the icon says why")
    good = DATA / "good"
    good.mkdir()
    for file in DATA.glob("reddit.db*"):
        file.rename(good / file.name)
    other = sqlite3.connect(DATA / "reddit.db")
    other.execute("CREATE TABLE other(x)")
    other.execute("PRAGMA application_id=77")
    other.commit()
    other.close()
    click()
    check("a box says so", bool(until(box, 60)), programs())
    time.sleep(2)
    shot("5-problem")
    close_box()
    check("and nothing keeps running", until(lambda: not trackers(), 20), trackers())
    for file in DATA.glob("reddit.db*"):
        file.unlink()
    for file in good.iterdir():
        file.rename(DATA / file.name)
    good.rmdir()


def older_version(old: Path, new: Path) -> None:
    step("Version 1.1.0 is open in its own window")
    window = subprocess.Popen([sys.executable, "reddit_tracker.py", "--no-browser"], cwd=old, stdin=subprocess.DEVNULL,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        check("1.1.0 is open", (until(lambda: server.ping(PORT), 60) or {}).get("version") == "1.1.0")
        _, said = start_file(new)
        check("the start file asks to close it first", "An older Reddit Tracker is already open" in said)
        click()
        check("the icon does too", bool(until(box, 60)))
        time.sleep(2)
        shot("6-older-version")
        close_box()
        check("1.1.0 stays as it is", (server.ping(PORT) or {}).get("version") == "1.1.0")
    finally:
        window.kill()
        window.wait(20)


def desktop() -> None:
    if WINDOWS:  # a new Windows 11 first shows its questions about privacy, over everything
        for name in ("WWAHost.exe", "UserOOBEBroker.exe"):
            subprocess.run(["taskkill", "/F", "/IM", name], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           check=False)
    here = Path.home() / "Downloads" / "Reddit Tracker (1)"
    app = download(os.environ["GITHUB_SHA"], here)
    say(f"{sys.platform}, Python {sys.version.split()[0]}, {app}")
    first_start(app)
    the_icon()

    step("The download is deleted, Reddit Tracker is quit, the icon is clicked")
    shutil.rmtree(here)
    check("the download can be deleted", not here.exists())
    quit_it()
    show_menu()
    if running():
        quit_it()
    for which in range(len(icons())):
        before = opened()
        click(which)
        check(f"it opens from icon {which + 1}", bool(until(lambda: running(VERSION), 90)), programs())
        until(lambda: opened() > before, 30)
        before = opened()
        click(which)
        check("clicked again while it's open: the page opens again", bool(until(lambda: opened() > before, 30)))
        check("and there's still one", len(trackers()) == 1 and bool(running()), trackers())
        quit_it()

    step("An update while it's open")
    click()
    check("it's open", bool(until(lambda: running(VERSION), 90)))
    newer = download(os.environ["GITHUB_SHA"], here)
    new_version(newer, NEXT)
    code, said = start_file(newer)
    check("the start file ends well", code == 0 and "with its own icon" in said, code)
    check("the new version is open", bool(until(lambda: running(NEXT), 60)), server.ping(PORT))
    check("only the new one", len(trackers()) == 1, trackers())
    left = [p.name for p in DATA.iterdir() if p.name.startswith(icon.LEFTOVER) or p.name == icon.REPORT]
    check("nothing is left behind", not left, left)

    step("An old download is opened again")
    older = download(os.environ["GITHUB_SHA"], here.with_name("B\u0113rzs & Co 100% (2)"))
    if WINDOWS:  # as from a folder on the company's network
        older = Path(f"\\\\localhost\\{older.drive[0]}$", *older.parts[1:])
    code, said = start_file(older)
    check("the newer one stays", code == 0 and "A newer Reddit Tracker is already on this computer" in said
          and bool(until(lambda: running(NEXT), 60)), (code, server.ping(PORT)))
    quit_it()
    a_problem()
    older_version(download(OLD, here.with_name("Reddit Tracker (3)")), newer)

    step("And it still works")
    click()
    check("it opens from its icon", bool(until(lambda: running(NEXT), 90)), programs())
    check("the page works", page() == 200)
    quit_it()
    no_icon(newer)
    if WINDOWS:
        start_file_alone(newer)


def no_icon(app: Path) -> None:
    step("The icon can't be made: it runs in the start file's window")
    shutil.rmtree(DATA / icon.COPY)
    (DATA / icon.COPY).mkdir()  # somebody else's folder with that name
    said: list[str] = []
    window = threading.Thread(target=lambda: said.append(start_file(app)[1]))
    window.start()
    check("it opens", bool(until(lambda: running(NEXT), 120)), programs())
    check("the page works", page() == 200)
    check("quits when asked", not icon.close_running(DATA))
    window.join(60)
    check("the window says why", bool(said) and "The icon couldn't be made" in said[0])


def start_file_alone(app: Path) -> None:
    step("The start file without the rest, and without Python")
    alone = Path(tempfile.mkdtemp())
    shutil.copy(app / "start-windows.bat", alone)
    check("it says to unzip everything", "Unzip the whole folder first" in start_file(alone)[1])
    keep = {name: os.environ[name] for name in ("PATH", "LOCALAPPDATA")}
    os.environ.update(PATH=str(Path(os.environ["SystemRoot"]) / "System32"), LOCALAPPDATA=str(alone))
    try:
        check("it says to get Python", "Reddit Tracker needs Python 3.9 or newer" in start_file(app)[1])
    finally:
        os.environ.update(keep)


# -------------------------------------------------------------------- always on, for every device

def service(what: str) -> str:
    return subprocess.run(["systemctl", "show", "-p", what, "--value", "reddit-tracker"], stdout=subprocess.PIPE,
                          check=False).stdout.decode().strip()


def install(app: Path, *options: str) -> tuple[int, str]:
    done = subprocess.run(["bash", str(app / "install-raspberry-pi.sh"), *options], cwd=Path.home(),
                          stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=200,
                          check=False)
    text = done.stdout.decode("utf-8", "replace").strip()
    say("  | " + text.replace("\n", "\n  | "))
    return done.returncode, text


def pi() -> None:
    here, app = Path.home() / "Downloads" / "new", Path.home() / "reddit-tracker-app"
    opened = Path.home() / "opened.txt"  # stands in for the browser
    (Path.home() / "bin").mkdir(exist_ok=True)
    browser = Path.home() / "bin" / "xdg-open"
    browser.write_text(f'#!/bin/sh\necho "$1" >> "{opened}"\n', encoding="utf-8")
    browser.chmod(0o755)
    os.environ["PATH"] = f"{browser.parent}:{os.environ['PATH']}"

    def last_page() -> str:
        return opened.read_text(encoding="utf-8").splitlines()[-1] if opened.exists() else ""

    def unpack(what: str) -> None:  # as the README's line does
        app.mkdir(exist_ok=True)
        subprocess.run(["cp", "-R", f"{download(what, here)}/.", f"{app}/"], check=True)

    step("Version 1.1.0 is set up as the always-on Reddit Tracker")
    unpack(OLD)
    code, said = install(app)
    check("it's set up", code == 0 and "?key=" in said, code)
    first = re.findall(r"http://[\d.]+:\d+/\?key=\S+", said)
    check("1.1.0 answers other devices", (server.ping(PORT) or {}).get("network") is True, server.ping(PORT))

    step("The new start file next to the old service")
    fresh = download(os.environ["GITHUB_SHA"], here)
    code, said = start_file(fresh)
    check("it says what to do", code == 3 and "paste that line again first" in said, code)
    check("no page that can't work is opened", not last_page(), last_page())

    step("The README's line again: the service is updated")
    unpack(os.environ["GITHUB_SHA"])
    code, said = install(app)
    check("it's updated", code == 0 and (server.ping(PORT) or {}).get("version") == VERSION, server.ping(PORT))
    check("the links for other devices are the same", re.findall(r"http://[\d.]+:\d+/\?key=\S+", said) == first)
    with urllib.request.build_opener(urllib.request.HTTPCookieProcessor()).open(first[0], timeout=10) as r:
        check("the link opens the page", r.status == 200 and b"Reddit Tracker" in r.read())
    check("the service is running", service("ActiveState") == "active", service("ActiveState"))

    step("The start file next to the new service")
    code, said = start_file(app)
    check("the icon is made", code == 0 and icons()[0].is_file(), code)
    check("it says to keep the folder", "Keep the folder this file is in" in said)
    check("the service's page is opened, with the key", f":{PORT}/?key=" in last_page(), last_page())
    check("only the service is running", len(trackers()) == 1 and "--network" in trackers()[0][1], trackers())

    step("The icon is clicked before the service is up (just after a restart)")
    subprocess.run(["sudo", "systemctl", "stop", "reddit-tracker"], check=True)
    opened.unlink()
    click()
    time.sleep(4)
    check("the icon waits", not last_page() and not server.ping(PORT))
    subprocess.run(["sudo", "systemctl", "start", "reddit-tracker"], check=True)
    check("then the service's page is opened", bool(until(last_page, 30)))
    check("the service has it", (server.ping(PORT) or {}).get("network") is True)
    until(lambda: len(trackers()) == 1, 15)
    check("only the service is running", len(trackers()) == 1, trackers())

    step("The service is stopped, and Reddit Tracker is opened from its icon")
    subprocess.run(["sudo", "systemctl", "stop", "reddit-tracker"], check=True)
    click()
    check("it opens for this computer", bool(until(lambda: running(VERSION), 60)))
    subprocess.run(["sudo", "systemctl", "start", "reddit-tracker"], check=True)
    time.sleep(4)
    check("the service waits its turn", (server.ping(PORT) or {}).get("network") is False)
    code, said = install(app)
    check("the installer says why", code == 1 and "already open on this Raspberry Pi" in said, code)
    check("it quits when asked", not icon.close_running(DATA))
    check("the service takes over by itself", bool(until(lambda: (server.ping(PORT) or {}).get("network"), 40)),
          service("ActiveState"))

    step("Removing the service")
    code, _ = install(app, "--uninstall")
    check("it's gone", code == 0 and until(lambda: not server.ping(PORT), 20) and not trackers(), trackers())


def main() -> int:
    if os.environ.get("GITHUB_ACTIONS") != "true":
        sys.exit("Only for GitHub's throwaway test computers: it would use and change your own Reddit Tracker.")
    try:
        pi() if "--pi" in sys.argv else desktop()
    except Exception:
        say(traceback.format_exc())
        check("the test got to its end", False)
    log = DATA / "log.txt"
    say("\n== Reddit Tracker's own log\n" + (log.read_text(encoding="utf-8", errors="replace")[-3000:] if log.exists()
                                             else "(none)"))
    say(f"\n{len(wrong)} wrong" + "".join(f"\n  - {w}" for w in wrong))
    return 1 if wrong else 0


if __name__ == "__main__":
    sys.exit(main())
