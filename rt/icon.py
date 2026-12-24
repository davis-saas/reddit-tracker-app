"""Reddit Tracker's own icon, so people open it like any other app, without a terminal window.

The start files run make(): it copies this app to the data folder (so the download can be deleted) and makes the
icon that opens the copy: an app on a Mac, shortcuts on Windows, a menu entry on Linux. If anything about it
fails, the start file starts Reddit Tracker in its own window instead. The icon runs reddit_tracker.py --app,
which is run() here: no window, and a problem is shown in a box.
"""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import plistlib
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

from . import VERSION, paths, server

NAME = "Reddit Tracker"
COPY = "app"  # in the data folder
LEFTOVER = ".reddit-tracker-"  # while copying
FILES = ("reddit_tracker.py", "google_app.json", "LICENSE")
SERVICE = Path("/etc/systemd/system/reddit-tracker.service")  # install-raspberry-pi.sh: a Pi that serves every device
REPORT = "icon-start.txt"  # in the data folder, only while make() waits to hear from the icon it opened
OPEN = "open"
ICONS = Path(__file__).with_name("icons")
MAC_ID = "io.github.davis-saas.reddit-tracker-app"
# make()'s answers. FAILED: the start file starts it in its own window. WAIT: it said what has to be done first
DONE, FAILED, WAIT = 0, 1, 3
AGAIN = "Open the start file in the Reddit Tracker folder once more (download it again if it's gone)."


class NoIcon(Exception):
    """The icon can't be made on this computer. The text says why."""


class NotStarted(Exception):
    """The icon works, but Reddit Tracker itself had a problem (the text)."""


# -------------------------------------------------------------------- the icon was clicked

class LastWords(io.TextIOBase):
    """Stands in for the window: keeps the end of what would have been printed there."""

    def __init__(self):
        self.text = ""

    def writable(self) -> bool:
        return True

    def write(self, text: str) -> int:
        self.text = (self.text + text)[-3000:]
        return len(text)


def run(args) -> int:
    """Start Reddit Tracker from its icon. There's no window: what it would print is shown in a box if it can't start."""
    words, started = LastWords(), []
    sys.stdout = sys.stderr = words

    def ready(_) -> None:
        started.append(True)
        _ready()
        _report(args, OPEN)
    try:
        for _ in range(30 if SERVICE.is_file() else 0):  # after a restart it needs a moment, and it needs the port
            if server.ping(server.DEFAULT_PORT):
                break
            time.sleep(1)
        code = server.main(args, on_ready=ready)
        problem = words.text.strip() if code else ""
    except Exception as e:
        code, problem = 1, f"Reddit Tracker didn't start: {server.plain(e)}."
    # once it has started, a start file that's waiting is waiting for the next one, not for this one
    if not started and _report(args, problem or OPEN):
        return code  # the start file's window says it
    if problem:
        show(problem)
    return code


def _report(args, text: str) -> bool:
    """Tell the start file how it went. False: it isn't waiting, this is an ordinary click."""
    try:
        data = paths.data_dir(args.data)
        with contextlib.suppress(OSError), _one_at_a_time(data, wait=False):
            return False  # no start file is at work. If the report is there, its window was closed half way
        with open(data / REPORT, "r+", encoding="utf-8") as f:  # r+: only if it's there
            f.write(text)
        return True
    except OSError:
        return False


def _ready() -> None:
    """Let go of the output the icon waits for (open-mac.sh): the page can be opened now."""
    try:
        nowhere = os.open(os.devnull, os.O_RDWR)
        for fd in (1, 2):
            os.dup2(nowhere, fd)
        os.close(nowhere)
    except OSError:
        pass


def show(text: str) -> None:
    """A problem, in a box on the screen."""
    try:
        if sys.platform == "darwin":
            subprocess.run(["/usr/bin/osascript", "-e", "on run argv", "-e", "activate", "-e",
                            f'display alert "{NAME}" message (item 1 of argv) as critical', "-e", "end run", text],
                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
        elif os.name == "nt":
            import ctypes
            ctypes.windll.user32.MessageBoxW(None, text, NAME, 0x10 | 0x10000 | 0x40000)  # an error, in front, and it stays there
        else:
            for box in (["zenity", "--error", "--no-markup", f"--title={NAME}", f"--text={text}"],
                        ["kdialog", "--title", NAME, "--error", text], ["xmessage", "-center", text],
                        ["notify-send", NAME, text]):
                if shutil.which(box[0]) and subprocess.run(box, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                                           stderr=subprocess.DEVNULL, check=False).returncode in (0, 1):
                    return
    except Exception:
        pass


# -------------------------------------------------------------------- the start file was opened

def make(args) -> int:
    """Copy the app, make its icon and open it. Answers DONE, FAILED or WAIT."""
    try:
        data = paths.data_dir(args.data)
        maker = MAKERS.get(sys.platform)
        if not maker:
            raise NoIcon(f"no icon on {sys.platform}")
        newer = _newer(data)
        if newer:
            return _hand_over(newer, args, "--make-icon")
        with _one_at_a_time(data):
            problem = close_running(data)
            if problem:
                server.say(problem)
                return WAIT
            opened = maker(copy_app(data))
    except NotStarted as e:  # its own window would only say the same
        server.say(str(e))
        return WAIT
    except Exception as e:  # whatever it is, Reddit Tracker must still start
        server.say(f"(The icon couldn't be made: {str(e) or type(e).__name__})")
        return FAILED
    server.say(opened)
    return DONE


def window(args) -> int:
    """Start Reddit Tracker in this window, without the icon."""
    newer = None if args.network or args.show_link else _newer(paths.data_dir(args.data))
    return _hand_over(newer, args) if newer else server.main(args)


def _newer(data: Path) -> Path | None:
    """The app that the icon opens, if it's newer than this one: an old download was opened. It must not take the newer
    one's place, or work on its numbers."""
    app = data / COPY
    return app if _version(app) > _version(paths.app_dir()) and (app / "reddit_tracker.py").is_file() else None


def _hand_over(app: Path, args, *options: str) -> int:
    """Run that one instead, in this window."""
    server.say("A newer Reddit Tracker is already on this computer, so that one is opened.")
    command = [sys.executable, "-B", str(app / "reddit_tracker.py"), *options, "--data", str(paths.data_dir(args.data))]
    command += ["--port", str(args.port)] if args.port else []
    command += ["--no-browser"] if args.no_browser else []
    with subprocess.Popen(command) as other:
        while True:
            with contextlib.suppress(KeyboardInterrupt):  # Ctrl+C reaches the other one too, and it closes up first
                return other.wait()


def close_running(data: Path) -> str:
    """Ask a Reddit Tracker that's open to close, so the new copy takes over. "": nothing is in the way now. Or else
    what the person has to do: an older version can't be asked, and isn't given the key. One that serves the whole
    network (a Raspberry Pi) or belongs to another account on this computer stays."""
    for port in range(server.DEFAULT_PORT, server.DEFAULT_PORT + 11):
        answer = None if server.is_free(port) else server.look(port, data)
        if answer and answer["mine"] is None:
            return server.too_old(answer)
        if not answer or not answer["mine"] or answer.get("network"):
            continue
        still = ("Reddit Tracker is already open, and it didn't close. Quit it (Settings → Quit Reddit Tracker, or close "
                 "its window), then open this again.")
        request = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/quit", data=b"{}", method="POST",
            headers={"Content-Type": "application/json", "X-RT": "1",
                     "Cookie": f"{server.local_cookie(port)}={server.saved_key(data)}"})
        try:
            with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(request, timeout=10):
                pass
        except urllib.error.HTTPError:
            return still
        except OSError:
            pass  # it closed while it answered
        for _ in range(150):  # an import that's running is finished first
            if not server.ping(port):
                break
            time.sleep(0.2)
        else:
            return still
    return ""


@contextlib.contextmanager
def _one_at_a_time(data: Path, wait: bool = True):
    """The start file opened twice: the second one waits until the first is done (or, without wait, OSError)."""
    with open(data / "icon.lock", "ab") as f:  # closing it lets go, also when the program is ended
        if os.name == "nt":
            import msvcrt
            for left in range(120 if wait else 0, -1, -1):
                try:
                    f.seek(0)
                    msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    if not left:
                        raise
                    time.sleep(1)
        else:
            import fcntl
            fcntl.flock(f, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
        yield


def _version(app: Path) -> tuple:
    """The version of the Reddit Tracker in this folder, for comparing. (): there's none."""
    try:
        found = re.search(r'^VERSION = "([\d.]+)"', (app / "rt" / "__init__.py").read_text(encoding="utf-8"), re.M)
        return tuple(int(n) for n in found[1].split(".")) if found else ()
    except (OSError, ValueError):
        return ()


def copy_app(data: Path) -> Path:
    """Copy this app into the data folder, in place of an earlier copy, all at once."""
    here, home = paths.app_dir(), data / COPY
    if home.exists() and home.resolve() == here:
        return home
    if home.exists() and not _version(home):  # with --data, it could be anybody's
        raise NoIcon(f"there's another folder called {COPY} in {data}")
    for leftover in data.glob(f"{LEFTOVER}*"):  # of a copy that was cut off
        _remove(leftover)
    mark = uuid.uuid4().hex[:8]  # a leftover that can't be removed is never in the way
    new, old = data / f"{LEFTOVER}new-{mark}", data / f"{LEFTOVER}old-{mark}"
    shutil.copytree(here / "rt", new / "rt", copy_function=_copy,
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".*"))
    for name in FILES:
        if (here / name).is_file():
            _copy(here / name, new / name)
    (new / "python.txt").write_text(sys.executable + "\n", encoding="utf-8")
    _writable(new)
    patient = 400  # about 20 seconds: a virus scanner reads all the new files first
    if home.exists():
        paths.replace(home, old, patient)
    try:
        paths.replace(new, home, patient)
    except OSError:
        if old.exists():
            paths.replace(old, home, patient)
        raise
    _remove(old)
    return home


def _copy(src, dst) -> None:
    """Only what's in the file. shutil's ways take a Mac's "downloaded from the internet" mark along."""
    Path(dst).write_bytes(Path(src).read_bytes())


def _writable(folder: Path) -> None:
    """copytree also copies "read-only" from folders, which OneDrive's are on Windows: they couldn't be replaced later."""
    for path in (folder, *folder.rglob("*")):
        with contextlib.suppress(OSError):
            path.chmod(0o700 if path.is_dir() else 0o600)


def _remove(folder: Path) -> None:
    _writable(folder)
    shutil.rmtree(folder, ignore_errors=True)


def try_icon(data: Path, click, remove, seconds: float = 60) -> None:
    """Open the icon the way a click does, and wait until the Reddit Tracker it starts says that it's open (another
    one that's running can't be mistaken for it). An icon that doesn't work is removed again."""
    report = data / REPORT
    try:
        report.write_text("", encoding="utf-8")
        click()
        until, said = time.monotonic() + seconds, ""  # a slow computer's virus scanner reads every file first
        while not said:
            if time.monotonic() > until:
                raise NoIcon("Reddit Tracker didn't open from it")
            time.sleep(0.1)
            with contextlib.suppress(OSError):  # it's being written
                said = report.read_text(encoding="utf-8")
    except (OSError, subprocess.SubprocessError, NoIcon):
        remove()
        raise
    finally:
        with contextlib.suppress(OSError):
            report.unlink()
    if said != OPEN:
        raise NotStarted(said)


def _picture(home: Path, name: str) -> Path:
    """The icon's picture under a name made from what's in it: a desktop keeps showing the old one for a name it knows."""
    drawn = (ICONS / name).read_bytes()
    picture = home / f"icon-{hashlib.sha256(drawn).hexdigest()[:8]}{Path(name).suffix}"
    picture.write_bytes(drawn)
    return picture


def _run(*command, **options) -> None:
    done = subprocess.run([str(c) for c in command], stdin=options.pop("stdin", subprocess.DEVNULL),
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=60, check=False, **options)
    if done.returncode:
        raise NoIcon(f"{Path(str(command[0])).name}: {done.stdout.decode('utf-8', 'replace').strip()[-300:]}")


# -------------------------------------------------------------------- Mac

MAC_SCRIPT = """\
-- Reddit Tracker's icon. Made by rt/icon.py; the app itself is in the folder named here.
property opener : {opener}
global tracker

on tell_opener(what)
	return do shell script "[ -f " & quoted form of opener & " ] || {{ echo " & quoted form of {gone} & " >&2; exit 1; }}; exec /bin/bash " & quoted form of opener & " " & what
end tell_opener

on run
	set tracker to ""
	try
		set tracker to tell_opener("start")
	on error problem
		activate
		display alert "Reddit Tracker can't open" message problem as critical
		quit
	end try
end run

on reopen
	try
		tell_opener("again")
	end try
end reopen

on quit
	try
		if tracker is not "" then tell_opener("stop " & tracker)
	end try
	continue quit
end quit
"""


def _applescript(text: str) -> str:
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


def mac_folder() -> Path:
    """Where the icon goes: Applications, or this person's own Applications folder when only an administrator may
    change the shared one. RT_ICON_DIR is for tests."""
    chosen = os.environ.get("RT_ICON_DIR")
    if chosen:
        return Path(chosen)
    shared, own = Path("/Applications"), Path.home() / "Applications"
    there = shared / f"{NAME}.app"
    # one that another account here made opens that account's Reddit Tracker, so it stays
    if os.access(shared, os.W_OK) and (not there.exists() or _is_ours(there) and there.stat().st_uid == os.getuid()):
        return shared
    own.mkdir(exist_ok=True)
    return own


def _plist(app: Path) -> dict:
    try:
        with open(app / "Contents" / "Info.plist", "rb") as f:
            return plistlib.load(f)
    except (OSError, ValueError, plistlib.InvalidFileException):
        return {}


def _is_ours(app: Path) -> bool:
    return _plist(app).get("CFBundleIdentifier") == MAC_ID


def mac(home: Path) -> str:
    """An app made with the Mac's own script tool: it has a Dock icon and quits like any other app. Made here, so the
    Mac trusts it without asking."""
    folder = mac_folder()
    app = folder / f"{NAME}.app"
    if app.exists() and not _is_ours(app):
        raise NoIcon(f"another app is called {app.name}")
    script = MAC_SCRIPT.format(opener=_applescript(str(home / "rt" / "open-mac.sh")), gone=_applescript(
        "Reddit Tracker's files aren't where they were. " + AGAIN))
    picture = (ICONS / "icon.icns").read_bytes()
    made_from = hashlib.sha256(script.encode("utf-8") + picture).hexdigest()
    opener, now = str(home / "rt" / "open-mac.sh"), _plist(app)
    if now.get("RTMadeFrom") != made_from:  # an icon that's still right is left alone
        try:
            _build_mac(app, script, picture, {"RTMadeFrom": made_from, "RTOpens": opener})
        except (OSError, NoIcon):
            if now.get("RTOpens") != opener:
                raise
            # the Mac didn't allow changing it: the older icon still opens this copy

    def click() -> None:
        for _ in range(50):  # the icon that was open is still closing: it would get this click
            if not _open_icons(app):
                break
            time.sleep(0.1)
        _run("/usr/bin/open", app)
    try_icon(home.parent, click, lambda: shutil.rmtree(app, ignore_errors=True))
    place = "Applications" if folder == Path("/Applications") else f"“{folder}”"
    return (f"\nReddit Tracker {VERSION} is in your {place} folder now, with its own icon, and it's opening.\n"
            "From now on, open it from there. (To keep it in the Dock: right-click its icon there, then Options, "
            "Keep in Dock.)\n\nYou can close this window and delete the folder you downloaded.\n")


def _open_icons(app: Path) -> int:
    running = subprocess.run(["/bin/ps", "-axo", "command="], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                             stderr=subprocess.DEVNULL, check=False).stdout.decode("utf-8", "replace")
    return running.count(str(app / "Contents" / "MacOS") + "/")


def _build_mac(app: Path, script: str, picture: bytes, marks: dict) -> None:
    with tempfile.TemporaryDirectory(prefix=".reddit-tracker-", dir=app.parent) as tmp:  # same disk: moved in one step
        new = Path(tmp) / app.name
        text = Path(tmp) / "icon.applescript"
        text.write_text(script, encoding="utf-8")
        _run("/usr/bin/osacompile", "-s", "-o", new, text)
        about, inside = _plist(new), new / "Contents" / "Resources"
        for key in [k for k in about if k.startswith("NS") and k.endswith("UsageDescription")] + ["CFBundleIconName"]:
            about.pop(key, None)
        about.update(CFBundleIdentifier=MAC_ID, CFBundleName=NAME, CFBundleDisplayName=NAME,
                     LSApplicationCategoryType="public.app-category.business", **marks)
        with open(new / "Contents" / "Info.plist", "wb") as f:
            plistlib.dump(about, f)
        (inside / f"{about['CFBundleIconFile']}.icns").write_bytes(picture)
        (inside / "Assets.car").unlink(missing_ok=True)  # the standard script icon, which would win
        for path in (new, *new.rglob("*")):  # other accounts may see the icon (it tells them what to do)
            path.chmod(0o755 if path.is_dir() or path.parent.name == "MacOS" else 0o644)
        _run("/usr/bin/codesign", "--force", "--sign", "-", new)
        before = Path(tmp) / "before.app"
        if app.exists():
            os.replace(app, before)
        try:
            os.replace(new, app)
        except OSError:
            if before.exists():
                os.replace(before, app)
            raise


# -------------------------------------------------------------------- Windows

DESKTOP = "B4BFCC3A-DB2C-424C-B029-7FE99A87C641"  # the known folders' names, wherever OneDrive moved them
START_MENU = "A77F5D77-2E2B-44C3-A6A2-ABA601054A51"


def windows(home: Path) -> str:
    """Shortcuts in the Start menu and on the desktop. They run pythonw.exe, the Python without a window, of the
    Python that runs this: another one could have another data folder (the Microsoft Store's has)."""
    folder, exe = os.path.split(sys.executable)
    if not exe.lower().startswith("python"):
        raise NoIcon(f"{exe} isn't a usual Python")
    python = sys.executable if exe.lower().startswith("pythonw") else os.path.join(folder, "pythonw" + exe[6:])
    if not os.path.lexists(python):  # lexists: the Microsoft Store's is a special file
        raise NoIcon("this Python has no pythonw.exe")
    command = [python, "-B", str(home / "reddit_tracker.py"), "--app", "--data", str(home.parent)]
    picture = _picture(home, "icon.ico")
    made, problem = {}, None
    for place, which in (("in the Start menu", START_MENU), ("on your desktop", DESKTOP)):
        try:
            link = Path(known_folder(which)) / f"{NAME}.lnk"
            # the Microsoft Store's Python writes AppData to a private copy; realpath is where Explorer finds it
            shortcut(link, command, os.path.realpath(picture))
            if "\\packages\\" in os.path.realpath(link).lower().replace("/", "\\"):
                link.unlink()  # in that private copy, where the Start menu doesn't look
            else:
                made[place] = link
        except OSError as e:
            problem = e
    if not made:
        raise problem or NoIcon("no shortcut could be made")

    def remove() -> None:
        for link in made.values():
            link.unlink()
    try_icon(home.parent, lambda: os.startfile(next(iter(made.values()))), remove)
    return (f"\nReddit Tracker {VERSION} is {' and '.join(made)} now, with its own icon, and it's opening.\n"
            "From now on, open it from there.\n\nYou can close this window and delete the folder you downloaded.\n")


def _guid(text: str):
    import ctypes
    return (ctypes.c_ubyte * 16)(*uuid.UUID(text).bytes_le)


def known_folder(which: str) -> str:
    import ctypes
    found = ctypes.c_wchar_p()
    # made if it isn't there, and the real place, not the one a Microsoft Store app is shown
    ctypes.OleDLL("shell32").SHGetKnownFolderPath(_guid(which), 0x8000 | 0x10000, None, ctypes.byref(found))
    try:
        return found.value
    finally:
        ctypes.windll.ole32.CoTaskMemFree(found)


def shortcut(link: Path, command: list[str], picture: str) -> None:
    """Make a .lnk with Windows' own IShellLinkW, which takes every character a folder's name can have."""
    import ctypes
    from ctypes import c_int, c_void_p, c_wchar_p

    def method(thing, number, *kinds):  # COM: the object's table of functions, in the order of shobjidl_core.h
        table = ctypes.cast(thing, ctypes.POINTER(ctypes.POINTER(c_void_p))).contents
        call = ctypes.WINFUNCTYPE(ctypes.HRESULT, c_void_p, *kinds)(table[number])
        return lambda *values: call(thing, *values)
    ole32 = ctypes.OleDLL("ole32")
    ole32.CoInitialize(None)
    try:
        shell_link, file = c_void_p(), c_void_p()
        ole32.CoCreateInstance(_guid("00021401-0000-0000-C000-000000000046"), None, 1,
                               _guid("000214F9-0000-0000-C000-000000000046"), ctypes.byref(shell_link))
        method(shell_link, 20, c_wchar_p)(command[0])                                 # SetPath
        method(shell_link, 11, c_wchar_p)(subprocess.list2cmdline(command[1:]))       # SetArguments
        method(shell_link, 9, c_wchar_p)(str(Path.home()))  # SetWorkingDirectory: Windows locks it while it runs
        method(shell_link, 7, c_wchar_p)("Reddit Pro numbers into Google Sheets")     # SetDescription
        method(shell_link, 17, c_wchar_p, c_int)(picture, 0)                          # SetIconLocation
        method(shell_link, 0, c_void_p, c_void_p)(_guid("0000010B-0000-0000-C000-000000000046"),
                                                  ctypes.byref(file))                 # QueryInterface: IPersistFile
        for left in range(4, -1, -1):
            try:
                method(file, 6, c_wchar_p, c_int)(str(link), 1)                       # Save
                break
            except OSError:  # a virus scanner or OneDrive can hold it for a moment
                if not left:
                    raise
                time.sleep(0.1)
        for thing in (file, shell_link):
            ctypes.WINFUNCTYPE(ctypes.c_ulong, c_void_p)(ctypes.cast(thing, ctypes.POINTER(ctypes.POINTER(
                c_void_p))).contents[2])(thing)                                       # Release
        ctypes.windll.shell32.SHChangeNotify(0x2000, 0x5, c_wchar_p(str(link)), None)  # show it as it is now
    finally:
        ctypes.windll.ole32.CoUninitialize()


# -------------------------------------------------------------------- Linux

def linux(home: Path) -> str:
    """An entry in the app menu (freedesktop.org's Desktop Entry), which every desktop reads."""
    if not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
        raise NoIcon("this computer has no screen")
    if os.geteuid() == 0:
        raise NoIcon("don't use sudo: the icon has to be yours")
    menu = Path(os.environ.get("RT_ICON_DIR") or paths.default_data_dir().parent / "applications")
    menu.mkdir(parents=True, exist_ok=True)
    command = [_lasting_python(), "-B", str(home / "reddit_tracker.py"), "--app", "--data", str(home.parent)]
    entry = menu / "reddit-tracker.desktop"
    new = menu / ".reddit-tracker.desktop.new"
    new.write_text("\n".join([
        "[Desktop Entry]", "Type=Application", f"Name={NAME}", "Comment=Reddit Pro numbers into Google Sheets",
        "Exec=" + " ".join(map(_exec_word, command)), "Icon=" + _entry_text(str(_picture(home, "icon.png"))),
        # StartupNotify: without it, GNOME doesn't let the browser come to the front
        "Terminal=false", "StartupNotify=true", "Categories=Office;", ""]), encoding="utf-8")
    new.chmod(0o755)
    os.replace(new, entry)
    apart = dict(cwd="/", stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                 start_new_session=True)  # it stays when this terminal is closed

    def click() -> None:  # gio does what a click in the menu does; where there's none, start it the same way without it
        if not shutil.which("gio") or subprocess.run(["gio", "launch", str(entry)], timeout=20, check=False,
                                                     **apart).returncode:
            subprocess.Popen(command, **apart)
    try_icon(home.parent, click, entry.unlink)
    return (f"\nReddit Tracker {VERSION} is in your app menu now, with its own icon, and it's opening in your browser.\n"
            "From now on, open it from there: open the menu (on many computers, press the Windows key), type Reddit and "
            "click the icon.\n\n" + ("Keep the folder this file is in: Reddit Tracker runs from it for your other devices.\n"
                                    if SERVICE.is_file() else
                                    "You can close this window and delete the folder you downloaded.\n"))


def _lasting_python() -> str:
    """The system's own Python if it's new enough: one from conda or pyenv can go, and the entry with it."""
    system = "/usr/bin/python3"
    try:
        if subprocess.run([system, "-c", "import sqlite3, ssl, sys; sys.exit(sys.version_info < (3, 9))"], timeout=20,
                          stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False).returncode == 0:
            return system
    except (OSError, subprocess.SubprocessError):
        pass
    return sys.executable


def _entry_text(text: str) -> str:
    if "\n" in text or "\r" in text:
        raise NoIcon("a folder's name has a line break in it")
    return text.replace("\\", "\\\\")


def _exec_word(word: str) -> str:
    """One word of an Exec line: quoted, with the characters the rules name escaped, and % doubled."""
    for special in '\\"`$':
        word = word.replace(special, "\\" + special)
    return _entry_text('"' + word.replace("%", "%%") + '"')


MAKERS = {"darwin": mac, "win32": windows, "linux": linux}
