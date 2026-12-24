"""The app's own icon: the copy it opens, taking over from a Reddit Tracker that's open, the Mac app, the Windows
shortcuts and the Linux menu entry, and quitting from the page. Nothing here touches this computer's own
Applications folder, desktop or menus, and nothing is opened."""
from __future__ import annotations

import contextlib
import ctypes
import io
import os
import plistlib
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import uuid
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
for _folder in (HERE.parent, HERE):
    if str(_folder) not in sys.path:
        sys.path.insert(0, str(_folder))

import reddit_tracker  # noqa: E402
import test_server as ts  # noqa: E402
from rt import icon, paths, server  # noqa: E402
from rt.server import App, create  # noqa: E402


class Folders(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name).resolve()
        self.data = self.tmp / "da ta"
        self.data.mkdir()

    def opens(self, said: str = icon.OPEN) -> mock.Mock:
        """try_icon without waiting: the icon is "clicked", and this is what Reddit Tracker says to it."""
        def tried(data, click, remove, seconds=60):
            self.assertEqual(data, self.data)
            click()
            if not said:
                remove()
                raise icon.NoIcon("Reddit Tracker didn't open from it")
        return mock.Mock(side_effect=tried)

    def make(self, maker) -> tuple[int, str]:
        """--make-icon with this maker for this system; close_running has its own tests."""
        out = io.StringIO()
        with mock.patch.dict(icon.MAKERS, {sys.platform: maker}), contextlib.redirect_stdout(out), \
                mock.patch.object(icon, "close_running", return_value=""):
            code = icon.make(reddit_tracker.parse(["--make-icon", "--data", str(self.data)]))
        return code, out.getvalue()


class CopyTests(Folders):
    """The copy in the data folder that the icon opens."""

    def test_the_copy_has_everything_and_runs(self):
        home = icon.copy_app(self.data)
        self.assertEqual(home, self.data / "app")
        here = paths.app_dir()
        for name in ["reddit_tracker.py", "LICENSE", *(f"rt/{p.name}" for p in (here / "rt").glob("*.*"))]:
            self.assertEqual((home / name).read_bytes(), (here / name).read_bytes(), name)
        for name in ("fonts", "icons"):
            self.assertEqual({p.name for p in (home / "rt" / name).iterdir()} - {".DS_Store"},
                             {p.name for p in (here / "rt" / name).iterdir()} - {".DS_Store"})
        self.assertEqual((home / "google_app.json").is_file(), (here / "google_app.json").is_file())
        self.assertFalse(list(home.rglob("*.pyc")) + list(home.rglob("__pycache__")))
        self.assertEqual((home / "python.txt").read_text(encoding="utf-8").strip(), sys.executable)
        run = subprocess.run([sys.executable, "-B", str(home / "reddit_tracker.py"), "--show-link", "--data",
                              str(self.data)], capture_output=True, text=True, timeout=60)
        self.assertEqual((run.returncode, run.stderr), (0, ""))

    @unittest.skipUnless(sys.platform == "darwin", "a Mac's mark")
    def test_the_copy_isnt_marked_as_downloaded(self):
        here = self.tmp / "Downloads"
        shutil.copytree(paths.app_dir() / "rt", here / "rt", ignore=shutil.ignore_patterns("__pycache__"))
        shutil.copyfile(paths.app_dir() / "reddit_tracker.py", here / "reddit_tracker.py")

        def marks(folder: Path) -> str:
            return subprocess.run(["/usr/bin/xattr", "-r", str(folder)], capture_output=True, text=True).stdout
        for path in (here / "reddit_tracker.py", here / "rt" / "open-mac.sh"):
            subprocess.run(["/usr/bin/xattr", "-w", "com.apple.quarantine", "0083;00000000;Safari;", str(path)], check=True)
        self.assertIn("quarantine", marks(here))
        with mock.patch.object(paths, "app_dir", return_value=here):
            self.assertNotIn("quarantine", marks(icon.copy_app(self.data)))

    def test_a_newer_copy_takes_the_place_of_the_old_one(self):
        home = icon.copy_app(self.data)
        (home / "rt" / "gone_in_the_new_version.py").write_text("", encoding="utf-8")
        half = self.data / ".reddit-tracker-new-1" / "half"  # a copy a power cut left half done
        half.mkdir(parents=True)
        half.parent.chmod(0o500)
        icon.copy_app(self.data)
        self.assertFalse((home / "rt" / "gone_in_the_new_version.py").exists() or (home / "half").exists())
        self.assertEqual(sorted(p.name for p in self.data.iterdir()), ["app"])

    def test_a_download_in_read_only_folders(self):
        here = self.tmp / "OneDrive"
        shutil.copytree(paths.app_dir() / "rt", here / "rt", ignore=shutil.ignore_patterns("__pycache__"))
        shutil.copyfile(paths.app_dir() / "reddit_tracker.py", here / "reddit_tracker.py")
        folders = [here, *(p for p in here.rglob("*") if p.is_dir())]
        for folder in folders:
            folder.chmod(0o500)
        try:
            with mock.patch.object(paths, "app_dir", return_value=here):
                for _ in range(3):
                    home = icon.copy_app(self.data)
        finally:
            for folder in folders:
                folder.chmod(0o700)
        self.assertEqual(sorted(p.name for p in self.data.iterdir()), ["app"])
        self.assertTrue(all(p.stat().st_mode & 0o200 for p in home.rglob("*")))

    def test_if_it_cant_be_replaced_the_old_copy_stays(self):
        home = icon.copy_app(self.data)
        (home / "old").write_text("", encoding="utf-8")
        real = paths.replace

        def fails(src, dst, tries):
            if Path(src).name.startswith(".reddit-tracker-new-"):
                raise PermissionError("in use")
            return real(src, dst, tries)
        with mock.patch.object(paths, "replace", fails), self.assertRaises(PermissionError):
            icon.copy_app(self.data)
        self.assertTrue((home / "old").exists())

    def test_somebody_elses_folder_called_app(self):
        photo = self.data / "app" / "photo.jpg"  # --data can be any folder
        photo.parent.mkdir()
        photo.write_bytes(b"mine")
        with self.assertRaises(icon.NoIcon):
            icon.copy_app(self.data)
        self.assertEqual((photo.read_bytes(), len(list(self.data.iterdir()))), (b"mine", 1))

    def test_the_copy_doesnt_copy_itself(self):
        home = icon.copy_app(self.data)
        (home / "mine").write_text("", encoding="utf-8")
        with mock.patch.object(paths, "app_dir", return_value=home.resolve()):
            self.assertEqual(icon.copy_app(self.data), home)
        self.assertTrue((home / "mine").exists())


class MakeTests(Folders):
    """--make-icon as a whole: its answers tell the start file what to do."""

    def test_made(self):
        code, said = self.make(lambda home: f"made for {home.name}")
        self.assertEqual((code, said.strip()), (icon.DONE, "made for app"))

    def test_anything_that_goes_wrong_leaves_the_old_way(self):
        def broken(home):
            raise icon.NoIcon("no tool for that")
        self.assertEqual(self.make(broken), (icon.FAILED, "(The icon couldn't be made: no tool for that)\n"))
        self.assertEqual(self.make(mock.Mock(side_effect=ZeroDivisionError()))[0], icon.FAILED)
        with mock.patch.dict(icon.MAKERS, clear=True), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(icon.make(reddit_tracker.parse(["--make-icon", "--data", str(self.data)])), icon.FAILED)

    def try_icon(self, says: str | None, **more) -> tuple[mock.Mock, mock.Mock]:
        report = self.data / icon.REPORT

        def click():
            self.assertEqual(report.read_text(encoding="utf-8"), "")
            if says:  # a moment later, from the program the icon starts
                args = reddit_tracker.parse(["--app", "--data", str(self.data)])
                threading.Timer(0.2, icon._report, [args, says]).start()
        click, remove = mock.Mock(side_effect=click), mock.Mock()
        try:
            with icon._one_at_a_time(self.data):  # as make() does
                icon.try_icon(self.data, click, remove, **more)
        finally:
            self.assertFalse(report.exists())
            self.tried = click.called, remove.called
        return click, remove

    def test_the_icon_says_that_its_open(self):
        self.try_icon(icon.OPEN)
        self.assertEqual(self.tried, (True, False))

    def test_an_icon_that_does_nothing_is_removed(self):
        with self.assertRaises(icon.NoIcon):
            self.try_icon(None, seconds=0.3)
        self.assertEqual(self.tried, (True, True))

    def test_an_older_start_file_opens_the_newer_one_that_is_there(self):
        home = icon.copy_app(self.data)
        (home / "rt" / "__init__.py").write_text('VERSION = "99.10.0"\n', encoding="utf-8")
        (home / "reddit_tracker.py").write_text(f"import sys\nopen({str(self.tmp / 'log')!r}, 'w', encoding='utf-8')"
                                                ".write(' '.join(sys.argv[1:]))\nsys.exit(3)\n", encoding="utf-8")
        maker, says = mock.Mock(), "A newer Reddit Tracker is already on this computer, so that one is opened.\n"
        self.assertEqual(self.make(maker), (3, says))
        self.assertFalse(maker.called)
        self.assertEqual((self.tmp / "log").read_text(encoding="utf-8"), f"--make-icon --data {self.data}")
        # nor does the old one work on the newer one's numbers when there's no icon
        for options, code, ran in ((["--port", "8770", "--no-browser"], 3, f"--data {self.data} --port 8770 --no-browser"),
                                   ([], 3, f"--data {self.data}"), (["--network"], 0, None), (["--show-link"], 0, None)):
            (self.tmp / "log").unlink(missing_ok=True)
            with mock.patch.object(server, "main", return_value=0) as main, \
                    contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(icon.window(reddit_tracker.parse(["--data", str(self.data), *options])), code)
            self.assertEqual((main.called, out.getvalue()), (True, "") if ran is None else (False, says))
            self.assertEqual((self.tmp / "log").read_text(encoding="utf-8") if ran else None, ran)
        (home / "reddit_tracker.py").unlink()
        self.assertIsNone(icon._newer(self.data))  # there's nothing to run
        self.assertEqual(icon._version(home), (99, 10, 0))
        for text, version in (('VERSION = "1.2"\n', (1, 2)), ("", ()), ('VERSION = "1..2"\n', ())):
            (home / "rt" / "__init__.py").write_text(text, encoding="utf-8")
            self.assertEqual(icon._version(home), version)

    def test_the_start_file_opened_twice(self):
        """The second one waits for the first, so they never copy at the same moment."""
        now, most = [], []

        def maker(home):
            now.append(1)
            most.append(len(now))
            time.sleep(0.2)
            now.pop()
            return "made"
        with mock.patch.dict(icon.MAKERS, {sys.platform: maker}), contextlib.redirect_stdout(io.StringIO()), \
                mock.patch.object(icon, "close_running", return_value=""):
            args = reddit_tracker.parse(["--make-icon", "--data", str(self.data)])
            threads = [threading.Thread(target=lambda: most.append(icon.make(args))) for _ in range(3)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(20)
        self.assertEqual(sorted(most), [0, 0, 0, 1, 1, 1])
        self.assertTrue((self.data / "app" / "rt" / "server.py").is_file())

    def test_a_good_icon_stays_when_reddit_tracker_itself_has_a_problem(self):
        with self.assertRaises(icon.NotStarted):
            self.try_icon("Reddit Tracker didn't start: another program is using port 8765.")
        self.assertEqual(self.tried, (True, False))
        # the start file shows it and waits
        self.assertEqual(self.make(mock.Mock(side_effect=icon.NotStarted("no"))), (icon.WAIT, "no\n"))

    def test_an_older_version_that_is_open_must_be_closed_first(self):
        out, maker = io.StringIO(), mock.Mock()
        with mock.patch.dict(icon.MAKERS, {sys.platform: maker}), contextlib.redirect_stdout(out), \
                mock.patch.object(server, "is_free", return_value=False), \
                mock.patch.object(server, "look", return_value={"network": False, "mine": None}):
            code = icon.make(reddit_tracker.parse(["--make-icon", "--data", str(self.data)]))
        self.assertEqual((code, maker.called, (self.data / "app").exists()), (icon.WAIT, False, False))
        self.assertIn("Close its window there, then open this again.", out.getvalue())


class QuitTests(ts.Base):
    """Quitting from the page, and a new version taking over from the one that's open."""

    def setUp(self):
        super().setUp()
        self.stopped = threading.Event()
        self.app.stop = self.stopped.set
        port = mock.patch.object(server, "DEFAULT_PORT", self.port)
        port.start()
        self.addCleanup(port.stop)

    def test_quit(self):
        self.assertTrue(self.status()["app"]["can_quit"])
        self.assertEqual(self.ok("/api/quit"), {"ok": True})
        self.assertTrue(self.stopped.wait(5))

    def test_an_import_is_finished_first(self):
        with self.app.db_lock:
            self.ok("/api/quit")
            self.assertFalse(self.stopped.wait(0.6))
        self.assertTrue(self.stopped.wait(5))

    def test_one_for_the_whole_network_cant_be_quit_from_a_page(self):
        self.app.network = True
        self.assertFalse(self.status()["app"]["can_quit"])
        answer = self.post("/api/quit")
        self.assertEqual((answer.status, answer.body["code"]), (409, "cant_quit"))
        self.assertEqual(icon.close_running(self.data), "")  # nor is it stopped for an icon
        self.assertFalse(self.stopped.wait(0.5))

    def test_other_programs_cant_quit_it(self):
        self.assertEqual(self.post("/api/quit", headers={"Cookie": None}).status, 403)
        self.assertEqual(self.post("/api/quit", headers={"X-RT": None}).status, 403)
        self.assertEqual(self.post("/api/quit", headers={"Origin": "http://example.com"}).status, 403)
        with tempfile.TemporaryDirectory() as other:  # another account's: it has another key, and it's left alone
            self.assertEqual(icon.close_running(Path(other)), "")
        self.assertFalse(self.stopped.wait(0.5))

    def test_the_new_version_waits_until_the_old_one_is_closed(self):
        def stop():
            self.srv.shutdown()
            time.sleep(0.4)
            self.srv.server_close()
        self.app.stop = stop
        self.assertEqual(icon.close_running(self.data), "")
        self.assertIsNone(server.ping(self.port))

    def test_an_older_version_cant_be_asked(self):
        routes = {k: v for k, v in server.ROUTES.items() if k != "/api/quit"}
        with mock.patch.object(server, "ROUTES", routes):
            self.assertIn("it didn't close", icon.close_running(self.data))
        for network, words in ((False, "Close its window there"), (True, "paste that line again first")):
            with mock.patch.object(server, "look", return_value={"network": network, "mine": None}), \
                    mock.patch.object(server, "saved_key") as key:
                self.assertIn(words, icon.close_running(self.data))
            key.assert_not_called()  # it isn't given the key
        self.assertFalse(self.stopped.wait(0.3))

    def test_a_copy_on_a_later_port_is_closed_too(self):
        usual = next(p for p in range(self.port - 1, self.port - 11, -1) if server.is_free(p))
        self.app.stop = lambda: (self.srv.shutdown(), self.srv.server_close())
        with mock.patch.object(server, "DEFAULT_PORT", usual):
            self.assertEqual(icon.close_running(self.data), "")
        self.assertIsNone(server.ping(self.port))

    def test_nothing_is_open(self):
        with mock.patch.object(server, "is_free", return_value=True), mock.patch.object(server, "ping") as ping:
            self.assertEqual(icon.close_running(self.data), "")
        ping.assert_not_called()  # on Windows, asking a port nobody uses takes a second


class ClickTests(Folders):
    """--app: what a click on the icon does. There's no window, so a problem is shown in a box."""

    def click(self, main) -> tuple[int, list]:
        shown, was = [], (sys.stdout, sys.stderr)
        try:
            with mock.patch.object(icon, "show", shown.append), mock.patch.object(server, "main", main):
                code = icon.run(reddit_tracker.parse(["--app", "--data", str(self.data)]))
        finally:
            sys.stdout, sys.stderr = was
        return code, shown

    def test_a_problem_is_shown(self):
        def taken(args, on_ready=None):
            server.say("Reddit Tracker didn't start: another program is using port 8765.")
            return 1
        self.assertEqual(self.click(taken), (1, ["Reddit Tracker didn't start: another program is using port 8765."]))
        code, shown = self.click(mock.Mock(side_effect=PermissionError(13, "no")))
        self.assertEqual((code, len(shown)), (1, 1))
        self.assertTrue(shown[0].startswith("Reddit Tracker didn't start: "), shown)

    @unittest.skipUnless(sys.platform == "darwin", "the Mac's own script tool")
    def test_the_box_on_a_mac_can_be_shown(self):
        with mock.patch.object(icon.subprocess, "run") as run:
            icon.show('It\'s "closed".')
        tool, *script, text = run.call_args.args[0]
        self.assertEqual((tool, text), ("/usr/bin/osascript", 'It\'s "closed".'))
        made = subprocess.run(["/usr/bin/osacompile", "-o", str(self.tmp / "box.scpt"), *script],
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, check=False)
        self.assertEqual((made.returncode, made.stdout), (0, b""))

    def test_a_start_file_that_waits_is_told(self):
        def taken(args, on_ready=None):
            server.say("Another program is using port 8765.")
            return 1

        def starts(args, on_ready=None):
            on_ready(None)
            heard.append(report.read_text(encoding="utf-8"))
            report.write_text("", encoding="utf-8")  # it's quit, and the next start file waits for its own
            return code
        report, heard = self.data / icon.REPORT, []
        for main, code, says, shows in ((mock.Mock(return_value=0), 0, icon.OPEN, 0),  # it opened one that's running
                                        (taken, 1, "Another program is using port 8765.", 0), (starts, 0, "", 0),
                                        (starts, 1, "", 0)):
            report.write_text("", encoding="utf-8")
            with mock.patch.object(icon, "_ready"), icon._one_at_a_time(self.data):
                self.assertEqual(self.click(main), (code, [""] * shows), says)
            self.assertEqual(report.read_text(encoding="utf-8"), says)
        self.assertEqual(heard, [icon.OPEN] * 2)
        report.unlink()
        self.click(mock.Mock(return_value=0))
        self.assertFalse(report.exists())  # an ordinary click
        for left in ("", icon.OPEN):  # the start file's window was closed half way, so nobody reads this
            report.write_text(left, encoding="utf-8")
            self.assertEqual(self.click(taken), (1, ["Another program is using port 8765."]))

    def test_on_a_raspberry_pi_the_service_goes_first(self):
        service = self.tmp / "reddit-tracker.service"
        service.write_text("", encoding="utf-8")
        for answers, waits in (([None, None, {"network": True}], 2), ([None] * 30, 30)):
            with mock.patch.object(icon, "SERVICE", service), mock.patch.object(icon.time, "sleep") as sleep, \
                    mock.patch.object(server, "ping", side_effect=answers):
                self.assertEqual(self.click(mock.Mock(return_value=0)), (0, []))
            self.assertEqual(sleep.call_count, waits)

    def test_nothing_is_shown_when_it_works(self):
        def fine(args, on_ready=None):
            server.say("Reddit Tracker is running.")
            print("x" * 9000)
            self.assertLessEqual(len(sys.stdout.text), 3000)  # it may run for months
            self.assertFalse(server.on_screen())
            return 0
        self.assertEqual(self.click(fine), (0, []))

    @unittest.skipIf(os.name == "nt", "for the Mac's icon")
    def test_it_starts_without_a_window_and_says_when_its_ready(self):
        """The icon waits until this output closes: then the page can be opened."""
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        run = subprocess.Popen([sys.executable, "-B", str(paths.app_dir() / "reddit_tracker.py"), "--app",
                                "--no-browser", "--port", str(port), "--data", str(self.data)],
                               stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL)
        try:
            self.assertEqual(run.stdout.read(), b"")  # ends although it's still running
            self.assertIsNone(run.poll())
            self.assertEqual(server.ping(port, tries=3)["app"], "reddit-tracker")
        finally:
            run.terminate()
            self.assertEqual(run.wait(10), 0)
            run.stdout.close()


@unittest.skipUnless(sys.platform == "darwin" and shutil.which("osacompile"), "makes a Mac app")
class MacTests(Folders):
    def setUp(self):
        super().setUp()
        self.folder = self.tmp / "Appli cations"
        self.folder.mkdir()
        self.app = self.folder / "Reddit Tracker.app"
        env = mock.patch.dict(os.environ, {"RT_ICON_DIR": str(self.folder)})
        env.start()
        self.addCleanup(env.stop)
        self.real, self.ran = icon._run, []
        patches = [mock.patch.object(icon, "_run", self.run_all_but_open),
                   mock.patch.object(icon, "try_icon", self.opens())]
        for p in patches:
            p.start()
        for p in patches:
            self.addCleanup(p.stop)

    def run_all_but_open(self, *command, **options):
        self.ran.append(Path(str(command[0])).name)
        if self.ran[-1] != "open":
            self.real(*command, **options)

    def test_the_app(self):
        code, said = self.make(icon.mac)
        self.assertEqual((code, self.ran), (0, ["osacompile", "codesign", "open"]), said)
        self.assertIn("From now on, open it from there.", said)
        with open(self.app / "Contents" / "Info.plist", "rb") as f:
            about = plistlib.load(f)
        self.assertEqual((about["CFBundleName"], about["CFBundleIdentifier"]), ("Reddit Tracker", icon.MAC_ID))
        self.assertFalse([k for k in about if k.endswith("UsageDescription")])  # it never asks for the camera…
        inside = self.app / "Contents" / "Resources"
        self.assertEqual((inside / f"{about['CFBundleIconFile']}.icns").read_bytes(),
                         (icon.ICONS / "icon.icns").read_bytes())
        self.assertFalse((inside / "Assets.car").exists() or "CFBundleIconName" in about)
        self.assertTrue(os.access(self.app / "Contents" / "MacOS" / about["CFBundleExecutable"], os.X_OK))
        check = subprocess.run(["codesign", "--verify", "--strict", str(self.app)], capture_output=True, text=True)
        self.assertEqual(check.returncode, 0, check.stderr)
        self.assertEqual([p.name for p in self.folder.iterdir()], [self.app.name])  # nothing left over

    def test_an_icon_that_opens_nothing_isnt_left_there(self):
        with mock.patch.object(icon, "try_icon", self.opens("")):
            self.assertEqual(self.make(icon.mac)[0], icon.FAILED)
        self.assertEqual(list(self.folder.iterdir()), [])

    def test_its_only_made_again_when_something_changed(self):
        self.make(icon.mac)
        self.ran.clear()
        self.assertEqual(self.make(icon.mac)[0], 0)
        self.assertEqual(self.ran, ["open"])
        with mock.patch.object(icon, "MAC_SCRIPT", icon.MAC_SCRIPT + "\n-- newer\n"):
            self.assertEqual(self.make(icon.mac)[0], 0)
        self.assertEqual(self.ran, ["open", "osacompile", "codesign", "open"])
        self.assertEqual([p.name for p in self.folder.iterdir()], [self.app.name])

    def test_an_icon_that_may_not_be_changed_still_opens_the_new_copy(self):
        self.make(icon.mac)
        with mock.patch.object(icon, "MAC_SCRIPT", icon.MAC_SCRIPT + "\n-- newer\n"), \
                mock.patch.object(icon, "_build_mac", side_effect=PermissionError("App Management")):
            self.assertEqual(self.make(icon.mac)[0], 0)
            shutil.rmtree(self.app)
            self.assertEqual(self.make(icon.mac)[0], icon.FAILED)  # there's no icon at all

    def test_someone_elses_app_with_this_name_is_left_alone(self):
        (self.app / "Contents").mkdir(parents=True)
        code, said = self.make(icon.mac)
        self.assertEqual((code, list(self.app.rglob("*"))), (icon.FAILED, [self.app / "Contents"]))
        self.assertIn("another app is called Reddit Tracker.app", said)

    def test_the_folder(self):
        home = self.tmp / "home"
        home.mkdir()
        with mock.patch.dict(os.environ), mock.patch.object(Path, "home", return_value=home):
            del os.environ["RT_ICON_DIR"]
            with mock.patch.object(icon.os, "access", side_effect=lambda p, mode: str(p) != "/Applications"):
                self.assertEqual(icon.mac_folder(), home / "Applications")  # not an administrator
            self.assertTrue((home / "Applications").is_dir())
            uid = os.getuid()
            with mock.patch.object(icon.os, "access", return_value=True), mock.patch.object(icon, "_is_ours", return_value=True), \
                    mock.patch.object(Path, "exists", return_value=True), mock.patch.object(Path, "stat") as stat, \
                    mock.patch.object(Path, "mkdir"):
                stat.return_value.st_uid = uid
                self.assertEqual(icon.mac_folder(), Path("/Applications"))
                stat.return_value.st_uid = uid + 1  # another administrator's: it opens their Reddit Tracker
                self.assertEqual(icon.mac_folder(), home / "Applications")

    def test_what_the_opener_does(self):
        """rt/open-mac.sh with a Reddit Tracker that only writes down how it was started."""
        home = icon.copy_app(self.data)
        log = self.tmp / "log"
        (home / "reddit_tracker.py").write_text(
            "import os, sys, time, signal\n"
            f"open({str(log)!r}, 'a', encoding='utf-8').write(' '.join(sys.argv[1:]) + '\\n')\n"
            "signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))\n"
            "os.dup2(os.open(os.devnull, os.O_RDWR), 1)\ntime.sleep(30)\n", encoding="utf-8")
        opener = [shutil.which("bash"), str(home / "rt" / "open-mac.sh")]
        started = time.monotonic()
        pid = subprocess.run([*opener, "start"], capture_output=True, text=True, timeout=20).stdout.strip()
        self.assertLess(time.monotonic() - started, 10)  # it doesn't wait for Reddit Tracker to end
        os.kill(int(pid), 0)
        self.assertEqual(log.read_text(encoding="utf-8"), f"--app --data {self.data}\n")
        subprocess.run([*opener, "stop", pid], check=True, timeout=20)
        with self.assertRaises(ProcessLookupError):
            os.kill(int(pid), 0)


def entry_words(line: str) -> list[str]:
    """An Exec line's words, read the way freedesktop.org's rules say: the value's own escapes, then the quotes,
    then %% is one %."""
    text, words, i = line.replace("\\\\", "\\"), [], 0
    while i < len(text):
        if text[i] != '"':
            i += 1
            continue
        word, i = "", i + 1
        while text[i] != '"':
            if text[i] == "\\":
                i += 1
            word, i = word + text[i], i + 1
        words.append(word.replace("%%", "%"))
        i += 1
    return words


@unittest.skipIf(os.name == "nt", "for Linux")
class LinuxTests(Folders):
    def setUp(self):
        super().setUp()
        self.data = self.tmp / 'da ta $HOME `x` "q" 100% a\\b'  # everything a folder's name can hold
        self.data.mkdir()
        self.menu = self.tmp / "menu"
        env = mock.patch.dict(os.environ, {"RT_ICON_DIR": str(self.menu), "DISPLAY": ":0"})
        env.start()
        self.addCleanup(env.stop)
        self.gio = None  # this computer has no gio, or what "gio launch" answers
        patches = [mock.patch.object(icon.subprocess, "Popen"), mock.patch.object(icon, "try_icon", self.opens()),
                   mock.patch.object(icon.shutil, "which", lambda name: None if self.gio is None else name),
                   mock.patch.object(icon.subprocess, "run", self.run_gio),
                   mock.patch.object(icon, "_lasting_python", return_value=sys.executable)]
        self.started, self.launched = [p.start() for p in patches][0], []
        for p in patches:
            self.addCleanup(p.stop)

    def run_gio(self, command, **options):
        self.launched.append(command)
        return mock.Mock(returncode=self.gio)

    def test_its_opened_like_a_click_in_the_menu(self):
        self.gio = 0
        self.assertEqual(self.make(icon.linux)[0], 0)
        self.assertEqual((self.launched, self.started.called),
                         ([["gio", "launch", str(self.menu / "reddit-tracker.desktop")]], False))
        self.gio = 1  # it can't: start it without it
        self.assertEqual(self.make(icon.linux)[0], 0)
        self.assertTrue(self.started.called)

    def test_a_raspberry_pi_keeps_its_folder(self):
        for service, folder in ((self.data, "delete the folder"), (Path(sys.executable), "Keep the folder")):
            with mock.patch.object(icon, "SERVICE", service):
                self.assertIn(folder, self.make(icon.linux)[1])

    def test_not_with_sudo(self):
        with mock.patch.object(icon.os, "geteuid", return_value=0):
            self.assertEqual(self.make(icon.linux)[0], icon.FAILED)
        self.assertFalse(self.menu.exists())

    def test_the_menu_entry(self):
        code, said = self.make(icon.linux)
        self.assertEqual(code, 0, said)
        self.assertIn("in your app menu now", said)
        self.assertEqual([p.name for p in self.menu.iterdir()], ["reddit-tracker.desktop"])
        lines = (self.menu / "reddit-tracker.desktop").read_text(encoding="utf-8").splitlines()
        self.assertEqual(lines[0], "[Desktop Entry]")
        entry = dict(line.split("=", 1) for line in lines[1:])
        self.assertLessEqual({"Type": "Application", "Name": "Reddit Tracker", "Terminal": "false"}.items(), entry.items())
        words = entry_words(entry["Exec"])
        home = self.data / "app"
        self.assertEqual(words, [sys.executable, "-B", str(home / "reddit_tracker.py"), "--app", "--data", str(self.data)])
        self.assertEqual(self.started.call_args[0][0], words)
        self.assertEqual(Path(entry["Icon"].replace("\\\\", "\\")).read_bytes(), (icon.ICONS / "icon.png").read_bytes())

    def test_an_icon_that_opens_nothing_isnt_left_there(self):
        with mock.patch.object(icon, "try_icon", self.opens("")):
            self.assertEqual(self.make(icon.linux)[0], icon.FAILED)
        self.assertEqual(list(self.menu.iterdir()), [])

    def test_no_screen_no_icon(self):
        with mock.patch.dict(os.environ):
            for name in ("DISPLAY", "WAYLAND_DISPLAY"):
                os.environ.pop(name, None)
            self.assertEqual(self.make(icon.linux)[0], icon.FAILED)
        self.assertFalse(self.menu.exists() or self.started.called)

    def test_a_line_break_in_a_folders_name(self):
        with self.assertRaises(icon.NoIcon):
            icon._exec_word("/home/a\nExec=evil")


class FakeWindows:
    """Windows' shortcut maker, as far as rt/icon.py uses it: real tables of functions, called through ctypes, in the
    order of Windows' shobjidl_core.h and objidl.h. It writes down what a shortcut would hold."""
    LINK = ("QueryInterface AddRef Release GetPath GetIDList SetIDList GetDescription SetDescription "
            "GetWorkingDirectory SetWorkingDirectory GetArguments SetArguments GetHotkey SetHotkey GetShowCmd SetShowCmd "
            "GetIconLocation SetIconLocation SetRelativePath Resolve SetPath").split()
    FILE = "QueryInterface AddRef Release GetClassID IsDirty Load Save SaveCompleted GetCurFile".split()
    ARGUMENTS = {"SetIconLocation": ("text", "number"), "Save": ("text", "number"), "Release": (),
                 "QueryInterface": ("pointer", "pointer")}

    def __init__(self, folders: dict):
        self.folders, self.keep, self.now, self.saved, self.refuse = folders, [], {}, {}, set()
        self.link, self.file = self._object(self.LINK), self._object(self.FILE)
        self.buffers = []

    def _object(self, names):
        kinds = {"text": ctypes.c_wchar_p, "number": ctypes.c_int, "pointer": ctypes.c_void_p}
        functions = []
        for name in names:
            arguments = self.ARGUMENTS.get(name, ("text",))
            made = ctypes.CFUNCTYPE(ctypes.c_long, ctypes.c_void_p, *(kinds[a] for a in arguments))(
                lambda this, *values, name=name: self._called(name, values))
            self.keep.append(made)
            functions.append(ctypes.cast(made, ctypes.c_void_p).value)
        table = (ctypes.c_void_p * len(functions))(*functions)
        thing = (ctypes.c_void_p * 1)(ctypes.addressof(table))
        self.keep += [table, thing]
        return ctypes.addressof(thing)

    def _called(self, name, values):
        if name == "QueryInterface":
            ctypes.cast(values[1], ctypes.POINTER(ctypes.c_void_p))[0] = self.file
        elif name == "Save":
            if values[0] in self.refuse:
                return -2147024891  # E_ACCESSDENIED
            self.saved[values[0]] = dict(self.now)
            Path(values[0]).write_bytes(b"lnk")
        elif name != "Release":
            self.now[name] = values if len(values) > 1 else values[0]
        return 0

    # what ctypes.OleDLL("ole32") and OleDLL("shell32") have
    def CoInitialize(self, _):
        return 1

    def CoCreateInstance(self, clsid, outer, context, iid, out):
        self.now = {}
        out._obj.value = self.link

    def SHGetKnownFolderPath(self, which, flags, token, out):
        name = str(uuid.UUID(bytes_le=bytes(which))).upper()
        out._obj.value = self.folders[name]

    def patches(self):
        def hresult(value):
            if value < 0:
                raise PermissionError(13, "Access is denied")
            return value
        windll = mock.Mock()
        return (mock.patch.object(ctypes, "WINFUNCTYPE", ctypes.CFUNCTYPE, create=True),
                mock.patch.object(ctypes, "HRESULT", hresult, create=True),
                mock.patch.object(ctypes, "OleDLL", lambda name: self, create=True),
                mock.patch.object(ctypes, "windll", windll, create=True))


@unittest.skipIf(os.name == "nt", "WindowsRealTests does it for real")
class WindowsTests(Folders):
    def setUp(self):
        super().setUp()
        self.desktop, self.start = self.tmp / "OneDrive" / "Desktöp Jānis", self.tmp / "Start Menu"
        for folder in (self.desktop, self.start):
            folder.mkdir(parents=True)
        python = self.tmp / "Pyth on"
        python.mkdir()
        (python / "pythonw.exe").write_bytes(b"")
        self.python = python
        self.windows = FakeWindows({icon.DESKTOP: str(self.desktop), icon.START_MENU: str(self.start)})
        patches = [*self.windows.patches(), mock.patch.object(icon.sys, "executable", str(python / "python.exe")),
                   mock.patch.object(icon, "try_icon", self.opens()), mock.patch.object(icon.os, "startfile", create=True)]
        self.started = [p.start() for p in patches][-1]
        for p in patches:
            self.addCleanup(p.stop)

    def test_the_shortcuts(self):
        code, said = self.make(icon.windows)
        self.assertEqual(code, 0, said)
        self.assertIn("is in the Start menu and on your desktop now", said)
        home = self.data / "app"
        want = {"SetPath": str(self.python / "pythonw.exe"),
                "SetArguments": f'-B "{home / "reddit_tracker.py"}" --app --data "{self.data}"',
                "SetWorkingDirectory": str(Path.home()), "SetDescription": "Reddit Pro numbers into Google Sheets",
                "SetIconLocation": (str(next(home.glob("icon-*.ico"))), 0)}
        self.assertEqual(self.windows.saved, {str(folder / "Reddit Tracker.lnk"): want
                                              for folder in (self.desktop, self.start)})
        self.started.assert_called_once_with(self.start / "Reddit Tracker.lnk")

    def test_an_icon_that_opens_nothing_isnt_left_there(self):
        with mock.patch.object(icon, "try_icon", self.opens("")):
            self.assertEqual(self.make(icon.windows)[0], icon.FAILED)
        self.assertEqual(list(self.desktop.iterdir()) + list(self.start.iterdir()), [])

    def test_one_of_the_two_is_enough(self):
        self.windows.refuse = {str(self.desktop / "Reddit Tracker.lnk")}
        code, said = self.make(icon.windows)
        self.assertEqual(code, 0, said)
        self.assertIn("is in the Start menu now", said)
        self.windows.refuse.add(str(self.start / "Reddit Tracker.lnk"))
        self.started.reset_mock()
        self.assertEqual(self.make(icon.windows)[0], icon.FAILED)
        self.assertFalse(self.started.called)  # the start file starts it, in a window

    def test_python_from_the_microsoft_store(self):
        """It writes AppData to a private copy, which the Start menu doesn't look at."""
        real, private = os.path.realpath, self.tmp / "Packages" / "Python"

        def realpath(p, **kw):
            if str(p).endswith((".lnk", ".ico")):
                return str(p).replace(str(self.start), str(private)).replace(str(self.data), str(private))
            return real(p, **kw)
        with mock.patch.object(icon.os.path, "realpath", realpath):
            code, said = self.make(icon.windows)
        self.assertEqual(code, 0, said)
        self.assertIn("is on your desktop now", said)
        self.assertFalse((self.start / "Reddit Tracker.lnk").exists())
        self.assertTrue(self.windows.saved[str(self.desktop / "Reddit Tracker.lnk")]["SetIconLocation"][0]
                        .startswith(str(private / "app" / "icon-")))

    def test_no_windowless_python(self):
        (self.python / "pythonw.exe").unlink()
        self.assertEqual(self.make(icon.windows)[0], icon.FAILED)


@unittest.skipUnless(os.name == "nt", "needs Windows")
class WindowsRealTests(Folders):
    def test_a_real_shortcut(self):
        """Made in a test folder, then read back by Windows itself."""
        target, link = Path(sys.executable), self.tmp / "Jānis (1) & co.lnk"
        icon.shortcut(link, [str(target), "-B", "a b.py", "--data", str(self.data)], str(icon.ICONS / "icon.ico"))
        self.assertTrue(link.read_bytes().startswith(b"L\0\0\0"))
        self.assertIn("a b.py".encode("utf-16-le"), link.read_bytes())
        for which in (icon.DESKTOP, icon.START_MENU):
            self.assertTrue(os.path.isabs(icon.known_folder(which)))


class PictureTests(unittest.TestCase):
    def test_the_pictures(self):
        png = (icon.ICONS / "icon.png").read_bytes()
        self.assertEqual((png[:8], struct.unpack(">II", png[16:24])), (b"\x89PNG\r\n\x1a\n", (256, 256)))
        icns = (icon.ICONS / "icon.icns").read_bytes()
        self.assertEqual((icns[:4], struct.unpack(">I", icns[4:8])[0]), (b"icns", len(icns)))
        ico = (icon.ICONS / "icon.ico").read_bytes()
        zero, kind, count = struct.unpack("<HHH", ico[:6])
        self.assertEqual((zero, kind), (0, 1))
        sizes = set()
        for i in range(count):
            w, h, _, _, _, bits, length, at = struct.unpack("<BBBBHHII", ico[6 + 16 * i:22 + 16 * i])
            self.assertEqual((w, bits, at + length <= len(ico)), (h, 32, True))
            sizes.add(w or 256)
        self.assertLessEqual({16, 24, 32, 48, 256}, sizes)


if __name__ == "__main__":
    unittest.main()
