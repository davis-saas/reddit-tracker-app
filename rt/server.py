"""The local web server: the page, its API, Google's sign-in answer, and who may use it.

Only this computer may use it, unless it was started with --network: then other devices need the
link with the key (it sets a cookie). Every change the Sheets must show is counted (job.bump()
while holding db_lock) and then the Sheets job is started.
"""
from __future__ import annotations

import contextlib
import datetime as dt
import functools
import hmac
import html
import ipaddress
import itertools
import json
import os
import re
import secrets
import shutil
import signal
import socket
import socketserver
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import BinaryIO, Iterator

from . import VERSION, backup, engine, paths, store
from .csvfiles import KINDS
from .google import Google, GoogleError
from .settings import ALL, Settings, SettingsError
from .sheets import LASTING, META_FIELDS, TABS, SheetsJob, _quote, _tabs

DEFAULT_PORT = 8765
MAX_BODY = 40_000_000
MAX_BACKUP = 1_000_000_000  # an opened backup file: far more than decades of numbers
OPEN_BACKUP = "/api/backups/open"
MAX_FILES = 200
SIGN_IN_HOURS = 12
LOG_BYTES = 1_000_000
COOKIE = "rt_key"  # other devices (--network)
LOCAL_COOKIE = "rt_local"  # this computer's own browser (see local_cookie)
PAGE = Path(__file__).with_name("page.html")
FONTS = {f"/fonts/{name}.woff2": Path(__file__).with_name("fonts") / f"{name}.woff2" for name in ("montserrat", "opensans")}
# The Data Studio report a client's "Connect a Data Studio report" copies, unless Settings names another
REPORT_TEMPLATE = "76a8c6b4-f966-4c6c-a50a-49d9aa5bdc03"
REPORT_ID = re.compile(r"^[A-Za-z0-9_-]{8,100}$")
REPORT_LINK = re.compile(r"/reporting/([A-Za-z0-9_-]{8,100})")
SECURITY = (("X-Frame-Options", "DENY"),
            ("Content-Security-Policy", "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
                                        "img-src data:; font-src 'self'; connect-src 'self'; form-action 'self'; base-uri 'none'; "
                                        "frame-ancestors 'none'"),
            ("X-Content-Type-Options", "nosniff"), ("Referrer-Policy", "no-referrer"), ("Cache-Control", "no-store"))
QUIET = ("/api/status", "/api/ping")  # polled all day: only their failures go in the log
SECRET = re.compile(r"((?:code|state|key|token)=)[^&\s\"']+|ya29\.[\w.-]+|1//[\w.-]+")
HIDDEN = r"\1…"
TOO_BIG = "These files are too big to send at once. Drop fewer files at a time."
TOO_BIG_BACKUP = "This file is too big to be a Reddit Tracker backup."
SHARED = "Another client uses this Sheet too. Choose a different Sheet for one of them."
FIX = {**dict.fromkeys(("not_found", "trashed", "not_a_sheet", "excel_file", "read_only"), "choose"),
       **dict.fromkeys(("rejected", "signed_out"), "signin"), "shrink": "replace", "tab_taken": "tab",
       "bad_numbers": None,
       **dict.fromkeys(("too_big", "drive_full"), "new"), "app_refused": None, "too_much": None,
       **dict.fromkeys(("offline", "quota", "google_down", "protected", "cert", "other", "storage_full"), "retry")}
GOOGLE_STATUS = {**dict.fromkeys(("bad_paste", "bad_state", "code_expired", "denied", "exchange_failed"), 400),
                 **dict.fromkeys(("wrong_account", "signed_out", "rejected", "no_app_file", "bad_app_file",
                                  "app_refused"), 409)}
CANT_SAVE = engine.UNWRITABLE + "."
DAMAGED = ("the file with your numbers is damaged or missing. Close Reddit Tracker and start it again: it will offer to "
           "put back the last good copy")
STARTED_EMPTY = {"damaged": "The file with your numbers was damaged, so Reddit Tracker started a new one. The damaged one is "
                            "kept in the backups folder.",
                 "missing": "The file with your numbers was gone, so Reddit Tracker started a new one."}
TEST_BANNER = ('<div role="note" style="background:#fde68a;color:#3b2f00;padding:6px 16px;text-align:center;'
               'font:14px system-ui,sans-serif">Test mode: Google is simulated on this computer. Nothing goes to the '
               'real Google.</div>').encode("utf-8")


class Refused(Exception):
    """A request the server turns down, with a plain message for the page."""

    def __init__(self, code: str, message: str, status: int = 400, field: str | None = None):
        super().__init__(message)
        self.code, self.message, self.status, self.field = code, message, status, field


def say(text: str) -> None:
    """Print to the console window; never fail on characters it can't show, or when there is none."""
    try:
        try:
            print(text, flush=True)
        except UnicodeEncodeError:
            enc = getattr(sys.stdout, "encoding", None) or "ascii"
            print(text.encode(enc, "replace").decode(enc), flush=True)
    except (OSError, ValueError, AttributeError):
        pass


def peer_is_loopback(handler: BaseHTTPRequestHandler) -> bool:
    addr = str(handler.client_address[0])
    try:
        return ipaddress.ip_address(addr[7:] if addr.startswith("::ffff:") else addr).is_loopback
    except ValueError:
        return False


def same_key(got: str | None, key: str | None) -> bool:
    return bool(got and key) and hmac.compare_digest(got.encode("utf-8"), key.encode("utf-8"))


def lan_hosts() -> list[str]:
    """This computer's name on the local network (name.local) and its network address."""
    name = socket.gethostname().split(".")[0]
    hosts = [f"{name}.local"] if name and name != "localhost" else []
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("10.255.255.255", 1))  # picks the address the computer uses on its network; sends nothing
            ip = s.getsockname()[0]
        if not ip.startswith(("127.", "0.", "169.254.")):
            hosts.append(ip)
    except OSError:
        pass
    return hosts


def key_in_backup(path: str | None, name: str = "access_key") -> str | None:
    """A key in a settings backup (used while settings.json is damaged)."""
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))["options"][name] if path else None
    except (OSError, ValueError, KeyError, TypeError):
        return None


@functools.lru_cache(maxsize=None)
def tab_headers() -> tuple:
    """((tab, header), ...) for a new Sheet, taken from the tables themselves."""
    con = sqlite3.connect(":memory:")
    try:
        con.executescript(store.SCHEMA)
        tables = store.build_tables(con)
        return tuple((name, next(iter(tables[name]))) for name in TABS)
    finally:
        con.close()


def report_template_id(value) -> str | None:
    """The template's id from the option: None (never set) = ours, "" = off."""
    if value is None:
        return REPORT_TEMPLATE
    return value or None


def report_id_from(text) -> str:
    """A pasted Data Studio / Looker Studio report link (or just its id): the id, else Refused."""
    text = str(text or "").strip()
    found = REPORT_LINK.search(text)
    rid = found.group(1) if found else text
    if not REPORT_ID.match(rid):
        raise Refused("bad_report_link", "That doesn't look like a link to a Data Studio report. Open the report, "
                                         "copy the address from the browser's address bar and paste it here.",
                      field="link")
    return rid


def report_link(template: str, sheet_id: str, content_tab: int, client_name: str) -> str:
    """Data Studio's Linking API: a copy of the template, its data source pointed at this Sheet's content tab.
    The copy is made (and owned) by whoever opens it, with their own Google access to the Sheet. Google leaves the
    template's Analytics IDs out of the copy by default; spelling that out (r.keepMeasurementId=false) breaks the copy."""
    query = urllib.parse.urlencode([
        ("c.reportId", template), ("r.reportName", f"{client_name} | Reddit organic report"),
        ("ds.*.connector", "googleSheets"), ("ds.*.spreadsheetId", sheet_id),
        ("ds.*.worksheetId", str(content_tab)), ("ds.*.hasHeader", "true"), ("ds.*.refreshFields", "false")])
    return "https://datastudio.google.com/reporting/create?" + query


def sheet_card(sheet_id: str | None, title: str | None, saved: dict | None, live: dict | None, running: bool,
               shared: bool, signed_in: bool, pending: bool, configured: bool = True) -> dict:
    """What a client's (or the All clients) Sheet shows: state none|ok|waiting|writing|problem and its fix.
    saved = the job's last result for this Sheet; live = this target in the current or last pass.
    configured False (Google isn't set up, or no longer accepts this copy): signing in can't help."""
    if not sheet_id:
        return {"id": None, "title": None, "url": None, "state": "none", "updated_at": None, "message": None,
                "code": None, "fix": "choose"}
    saved = saved if saved and "ok" in saved else None
    card = {"id": sheet_id, "title": (saved or {}).get("title") or title,
            "url": f"https://docs.google.com/spreadsheets/d/{sheet_id}/edit",
            "updated_at": (saved or {}).get("ok_at"), "message": None, "code": None, "fix": None}
    if shared:
        return {**card, "state": "problem", "code": "shared", "message": SHARED}
    live = live if live and live.get("sheet_id") == sheet_id else None
    if live and running and live["state"] in ("waiting", "writing"):
        return {**card, "state": "writing"}
    if live and live["state"] in ("done", "failed"):
        saved = {"ok": live["state"] == "done", "code": live["code"], "message": live["message"]}
    if live and live["state"] == "skipped":  # the pass stopped before it (offline, Google said wait)
        card.update(state="waiting", message=live.get("message") or "Not updated yet: waiting for Google.")
    elif saved is None:
        card.update(state="waiting", message="Not filled yet")
    elif saved["ok"]:
        card["state"] = "ok"
    else:
        code = saved.get("code") or "other"
        card.update(state="problem", code=code, message=saved.get("message"), fix=FIX.get(code))
        if code in ("rejected", "signed_out") and signed_in:
            card.update(state="waiting", code=None, fix=None, message="Will update now that you're signed in.")
    if not configured:
        card["fix"] = None if card["fix"] == "signin" else card["fix"]
    elif not signed_in and pending and not (card["state"] == "problem" and card["code"] in LASTING):
        card.update(state="waiting", code=None, fix="signin", message="Waiting for you to sign in with Google.")
    return card


def checked_files(body: dict) -> list[dict]:
    """The dropped files from a preview or import request, or a 400."""
    files = body.get("files")

    def good(f) -> bool:
        return (isinstance(f, dict) and all(isinstance(f.get(k), str) for k in ("id", "name", "text"))
                and (f.get("modified") is None or type(f["modified"]) is int)
                and all(f.get(k) is None or isinstance(f[k], str) for k in ("client", "expect")))
    if not (isinstance(files, list) and 1 <= len(files) <= MAX_FILES and all(map(good, files))
            and len({f["id"] for f in files}) == len(files)):
        raise Refused("bad_request", f"The page sent the files in a way Reddit Tracker can't read. Reload the page "
                                     f"and drop them again ({MAX_FILES} files at most).")
    return [{k: f.get(k) for k in ("id", "name", "text", "modified", "client", "expect")} for f in files]


def sentence(e: Exception) -> str:
    """A problem's plain message as a whole sentence."""
    text = getattr(e, "message", None) or plain(e)
    return text if getattr(e, "message", None) else text[:1].upper() + text[1:] + "."


def plain(e: Exception) -> str:
    """An unexpected error in plain words (no full stop: it goes inside a sentence)."""
    if isinstance(e, sqlite3.OperationalError) and "locked" in str(e):
        return "Reddit Tracker's database is busy. Try again in a moment"
    if engine.unwritable(e):
        return CANT_SAVE.rstrip(".")
    if isinstance(e, sqlite3.DatabaseError) and any(w in str(e) for w in ("malformed", "not a database", "missing")):
        return DAMAGED
    return "something unexpected went wrong (the details are in log.txt in the data folder)"


class App:
    """Everything the server works with: settings, the database, Google and the Sheets job."""

    def __init__(self, data: Path, network: bool = False, google: Google | None = None, timer=None,
                 echo: bool = True):
        self.data, self.network, self.echo = Path(data), network, echo
        self.port = DEFAULT_PORT
        self.db_path = self.data / "reddit.db"
        self.db_lock = threading.RLock()
        self._log_lock = threading.Lock()
        self.backups_dir = self.data / "backups"
        self.settings = Settings(self.data / "settings.json", self.backups_dir)
        # tables exist before the page asks; ForeignDatabase stops here
        backup.tidy(self.data)
        problem = backup.start_database(self.db_path, self.backups_dir, self.has_clients())
        if problem:
            self.log(STARTED_EMPTY[problem])
        # Held open (after one read) until close(): SQLite deletes reddit.db-wal and -shm when its last
        # connection closes, and would make them again at every status poll (wear on a Pi's SD card).
        self._held = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._held.execute("SELECT 1 FROM meta LIMIT 1").fetchall()
        self.google = google or Google(self.data, paths.find_google_app_file(self.data), log=self.log)
        self.job = SheetsJob(self.data / "sheets_status.json", self.db_lock, self.build_targets, self.google,
                             self.log, **({"timer": timer} if timer else {}))
        if store.trouble(self._held):  # before any update can resume with the empty database
            try:
                self.job.rewrite_all()
            except OSError as e:
                self.log(f"Couldn't save how the Sheets went: {e}")
        self._key = self._local = None
        self._lost: dict = {}  # {usernames: store.lost_periods}, worked out once per change to the database
        self._changes = 0
        self._closing = threading.Event()
        self.stop = None  # set while it runs: ends the server, and so Reddit Tracker
        if network:
            self.access_key()
        self.local_key()

    # ---------------------------------------------------------------- basics

    def has_clients(self) -> bool:
        try:
            return bool(self.settings.clients())
        except SettingsError:
            return True  # a damaged list: there were some

    def close(self, stopping: bool = True) -> None:
        """stopping: it ran and is being stopped on purpose (not a start that failed), so a Sheets update
        cut off now resumes at once at the next start."""
        self._closing.set()
        if stopping:
            self.job.close()
        self._held.close()

    def log(self, text: str, echo: bool = True) -> None:
        """A line in log.txt (rotated at 1 MB); also shown in the console window unless echo is False.
        Never fails: a log that can't be written (full or read-only disk) must not break a request."""
        line = f"{dt.datetime.now():%Y-%m-%d %H:%M:%S} {SECRET.sub(HIDDEN, text)}\n"
        with self._log_lock:
            try:
                path = self.data / "log.txt"
                if path.exists() and path.stat().st_size > LOG_BYTES:
                    paths.replace(path, self.data / "log.old.txt")
                with open(path, "a", encoding="utf-8", errors="replace") as f:
                    f.write(line)
            except Exception:
                pass
        if echo and self.echo:
            say(SECRET.sub(HIDDEN, text))

    def access_key(self) -> str | None:
        """The key in the link for other devices (made on the first --network start). While settings.json
        is damaged: the last one known, or the one in its backup."""
        try:
            key = self.settings.option("access_key")
            if key is None and self.network:
                key = self.settings.new_access_key()
        except SettingsError as e:
            key = self._key or key_in_backup(e.backup)
        self._key = key
        return key

    def local_key(self) -> str | None:
        """The key in the link this computer's browser opens (made on the first start). While settings.json
        is damaged: the last one known, or the one in its backup."""
        try:
            key = self.settings.option("local_key") or self.settings.new_local_key()
        except SettingsError as e:
            key = self._local or key_in_backup(e.backup, "local_key")
        self._local = key
        return key

    def local_link(self) -> str:
        key = self.local_key()
        return f"http://127.0.0.1:{self.port}/" + (f"?key={key}" if key else "")

    def links(self) -> list[str]:
        key = self.access_key() if self.network else None
        return [f"http://{host}:{self.port}/?key={key}" for host in lan_hosts()] if key else []

    def build_targets(self) -> list[dict]:
        """The Sheets to write. Each one's tables are read only when it's written (read_tables)."""
        targets = store.sheet_targets(self.settings.data())
        for t in targets:
            t["read_tables"] = functools.partial(self.read_tables, t["users"])
            t["others"] = self.read_tables
        return targets

    @contextlib.contextmanager
    def read_tables(self, users: set, tab: str | None = None):
        """These usernames' tables (or only `tab`), all from one database snapshot: a read transaction kept
        until they're used up (content_history is read from it as it's used). No db_lock is needed: a change
        saved meanwhile is counted and goes in the next pass."""
        con = store.open_read(self.db_path)
        try:
            con.execute("BEGIN")
            yield store.build_tables(con, users, tab)
        finally:
            con.close()

    def update_sheets(self, change=None, reason: str = "", force: bool = False):
        """(change(), how the Sheets job started): the change is made and counted under db_lock.
        force: rewrite every Sheet, even one whose numbers haven't changed."""
        with self.db_lock:
            result = change() if change else None
            self.job.bump()
        return result, self.job.start(reason, force=force)

    def target_sheet(self, target) -> str | None:
        """The Sheet id of a client (or of the All clients Sheet, target "all")."""
        if not isinstance(target, str) or not target:
            raise Refused("bad_request", "Choose which client this Sheet is for.")
        if target == ALL:
            return (self.settings.data()["all_sheet"] or {}).get("id")
        return self.settings.client(target)["sheet_id"]

    def numbers_changed(self) -> None:
        """The saved posts and comments changed: what may be missing from them is worked out again."""
        self._changes += 1
        self._lost.clear()

    def missing(self, con, users: set, today: dt.date) -> list[dict]:
        """What's missing from these usernames' numbers (engine.missing_notes)."""
        who, change = frozenset(users), self._changes
        lost = self._lost.get(who)
        if lost is None:
            since = (today - dt.timedelta(days=engine.LOST_SHOWN_DAYS)).isoformat()
            lost = store.lost_periods(con, users, since)
            if change == self._changes:  # nothing was imported while it was read
                self._lost[who] = lost
        return engine.missing_notes(con, users, today, lost)

    def canonical(self, con):
        configured = [c["reddit_username"] for c in self.settings.clients()]
        return lambda name: store.canonical_user(con, name, configured)

    def check_sign_in(self) -> None:
        """Ask Google whether the saved sign-in still works: one that Google ended then shows on the page before
        the next import, not after it. Changes nothing else, and no internet is no problem."""
        if not self.google.status()["signed_in"]:
            return
        try:
            self.google.access_token(force=True)
        except GoogleError as e:
            if not self.google.status()["signed_in"]:
                self.log(e.message)
        except Exception as e:  # e.g. the disk is full: the next real use of the sign-in says so
            self.log(f"The Google sign-in couldn't be checked: {type(e).__name__}", echo=False)

    def keep_checking_sign_in(self) -> None:
        """check_sign_in now, and again every SIGN_IN_HOURS while Reddit Tracker stays open."""
        while not self._closing.is_set():
            self.check_sign_in()
            self._closing.wait(SIGN_IN_HOURS * 3600)

    # ---------------------------------------------------------------- status

    def status(self, remote: bool) -> dict:
        g = self.google.status()
        job = self.job.state()
        out = {"app": {"version": VERSION, "network": self.network, "remote": remote, "data_dir": str(self.data),
                       "links": self.links(), "can_quit": bool(self.stop) and not self.network},
               "rev": self.settings.rev(),
               "google": {**g, "busy": self.google.busy, "last": self.google.last},
               "clients": [], "all_sheet": None,
               "sheets": {k: job[k] for k in ("running", "done", "total", "pending", "finished_at", "next_retry_at")},
               "last_import": self.job.last_import(), "first_run": True, "report": None, "database": None}
        try:
            data = self.settings.data()
        except SettingsError as e:
            if e.code != "broken_file":
                raise
            out["settings_problem"] = {"message": e.message, "backup": e.backup}
            return out
        live = {t["key"]: t for t in job["targets"]}
        template = report_template_id(data["options"].get("report_template"))
        out["report"] = {"id": template, "is_default": template == REPORT_TEMPLATE,
                         "url": f"https://datastudio.google.com/reporting/{template}" if template else None}
        clients, all_id = data["clients"], (data["all_sheet"] or {}).get("id")
        uses: dict = {}
        for c in clients:
            uses[c["sheet_id"]] = uses.get(c["sheet_id"], 0) + 1

        def card(key: str, sheet_id: str | None, title: str | None, shared: bool = False) -> dict:
            saved = self.job.sheet_status(sheet_id) if sheet_id else None
            return sheet_card(sheet_id, title, saved, live.get(key), job["running"], shared, g["signed_in"],
                              job["pending"], g["configured"])
        con, today = store.open_read(self.db_path), dt.date.today()
        try:
            for c in clients:
                name, users, sid = c["reddit_username"], {c["reddit_username"].lower()}, c["sheet_id"]
                seen = store.client_activity(con, users)
                shared_name = any(o is not c and o["reddit_username"].lower() == name.lower() for o in clients)
                out["clients"].append({
                    "id": c["id"], "name": c["name"], "username": name, "paused": c["paused"],
                    "last": {k: seen[k] for k in KINDS}, "items": seen["items"],
                    "upload_by": seen["upload_by"], "lost_after": seen["lost_after"],
                    "missing": self.missing(con, users, today),
                    "username_locked": not shared_name and store.items_for_usernames(con, users) > 0,
                    "sheet": {**card(c["id"], sid, c["sheet_title"], bool(sid) and (uses[sid] > 1 or sid == all_id)),
                              "report": self.report_for(c, template)}})
            if all_id:
                out["all_sheet"] = card(ALL, all_id, data["all_sheet"].get("title"))
            out["first_run"] = not clients or not store.ever_imported(con)
            trouble = store.trouble(con)
        finally:
            con.close()
        if trouble:
            if trouble["copy"] and trouble["copy"]["id"] not in store.backup_files(self.backups_dir):
                trouble["copy"] = None  # someone tidied the folder
            out["database"] = trouble
        return out

    # ---------------------------------------------------------------- files

    def preview(self, body: dict) -> dict:
        files = checked_files(body)
        clients = self.settings.clients()
        con = store.open_read(self.db_path)
        try:
            return engine.preview(con, clients, files, dt.date.today(), lock=self.db_lock)
        finally:
            con.close()

    def import_files(self, body: dict) -> dict:
        files = checked_files(body)
        with self.db_lock:
            clients = self.settings.clients()
            con = store.connect(self.db_path)
            try:
                plan = engine.run_import(con, clients, files, dt.date.today(), self.backups_dir,
                                         self.data / "uploads", on_saved=self.job.bump)
            finally:
                con.close()
                self.numbers_changed()
            if plan["imported"]:  # the whole batch is in: a pass that began part-way through must not count
                self.job.bump()
        if plan["imported"]:
            self.job.set_last_import(paths.now_utc(), plan["receipt"])
        plan["sheets"] = self.job.start("new numbers") if plan["imported"] or self.job.pending() else None
        return plan

    # ---------------------------------------------------------------- Google

    def begin(self, body: dict) -> dict:
        purpose, target, file_id = body.get("purpose"), body.get("target"), body.get("file_id")
        if purpose not in ("signin", "pick") or not all(v is None or isinstance(v, str) for v in (target, file_id)):
            raise Refused("bad_request", "The page asked Google for something Reddit Tracker doesn't know. Reload it.")
        if purpose == "pick":
            self.target_sheet(target)
        return {"url": self.google.begin(purpose, target, self.port, file_id or None)["url"]}

    def finish(self, params: dict) -> dict:
        """Complete a sign-in or a Sheet choice from Google's answer (the /oauth address, or a pasted one)."""
        try:
            result = self.google.finish(params)
        except GoogleError:
            raise  # Google's own answer: already published for the page
        except Exception as e:  # e.g. the sign-in can't be saved: the page waits for this answer
            self.google.last = {"ok": False, "message": sentence(e), "at": paths.now_utc(), "purpose": None,
                                "target": None}
            raise
        target = result["target"]
        if result["purpose"] == "signin":
            self.update_sheets(reason="signed in", force=True)
            return {"ok": True, "purpose": "signin", "target": target}
        try:
            if not result["picked"]:
                raise Refused("nothing_picked", "No Sheet was chosen. Click Choose Sheet again and pick one.", 422)
            picked = result["picked"][0]
            check = self.google.check_file(picked)
            if check["code"] != "ok":
                raise Refused(check["code"], check["message"], 422)
            title = check["title"] or "Google Sheet"
            # filled anew even if unchanged (it may be chosen again because it looks wrong); the others aren't
            self.update_sheets(lambda: (self.settings.set_sheet(target, picked, title), self.job.rewrite(picked))[0],
                               "Sheet chosen")
        except Exception as e:  # the page waits for this answer: never leave it spinning
            self.google.last = {"ok": False, "message": sentence(e), "at": paths.now_utc(), "purpose": "pick",
                                "target": target}
            raise
        self.google.last = {"ok": True, "message": f"Chose “{title}”. Filling it now.", "at": paths.now_utc(),
                            "purpose": "pick", "target": target}
        return {"ok": True, "purpose": "pick", "target": target, "picked_title": title}

    def finish_pasted(self, body: dict) -> dict:
        text = body.get("url")
        return self.finish(self.google.parse_pasted(text if isinstance(text, str) else ""))

    def sign_out(self, body: dict) -> dict:
        self.google.sign_out()
        return {"ok": True}

    def remove_access(self, body: dict) -> dict:
        return {"ok": True, "revoked": self.google.remove_access()}

    # ---------------------------------------------------------------- clients

    def add_client(self, body: dict) -> dict:
        with self.db_lock:
            con = store.open_read(self.db_path)
            try:
                client = self.settings.add_client(body.get("rev"), body.get("username"), body.get("name"),
                                                  canonical=self.canonical(con))
                has_data = store.items_for_usernames(con, {client["reddit_username"].lower()}) > 0
            finally:
                con.close()
            if has_data:  # numbers saved earlier for this account: its Sheets need them
                self.job.bump()
        return {"client": client, "rev": self.settings.rev(), "sheets": self.job.start("client added") if has_data
                else None}

    def update_client(self, body: dict) -> dict:
        username = body.get("username")
        with self.db_lock:
            con = store.open_read(self.db_path)
            try:
                old = self.settings.client(body.get("id"))
                items = store.items_for_usernames(con, {old["reddit_username"].lower()}) if username is not None \
                    else None
                client = self.settings.update_client(body.get("rev"), old["id"], name=body.get("name"),
                                                     username_text=username, items_count=items,
                                                     canonical=self.canonical(con))
            finally:
                con.close()
            moved = client["reddit_username"].lower() != old["reddit_username"].lower()
            if moved:
                self.job.bump()
        return {"client": client, "rev": self.settings.rev(), "sheets": self.job.start("username changed") if moved
                else None}

    def pause(self, body: dict) -> dict:
        client, sheets = self.update_sheets(
            lambda: self.settings.set_paused(body.get("rev"), body.get("id"), body.get("paused")), "paused or resumed")
        return {"client": client, "rev": self.settings.rev(), "sheets": sheets}

    def remove(self, body: dict) -> dict:
        _, sheets = self.update_sheets(lambda: self.settings.remove_client(body.get("rev"), body.get("id")),
                                       "client removed")
        return {"rev": self.settings.rev(), "sheets": sheets}

    # ---------------------------------------------------------------- Sheets

    def new_sheet(self, body: dict) -> dict:
        target = body.get("target")
        self.target_sheet(target)
        name = "All clients" if target == ALL else self.settings.client(target)["name"]
        made = self.google.create_spreadsheet(f"Reddit Tracker – {name}", list(tab_headers()))
        _, sheets = self.update_sheets(lambda: self.settings.set_sheet(target, made["id"], made["title"]), "new Sheet")
        return {"sheet": made, "sheets": sheets}

    def stop_sheet(self, body: dict) -> dict:
        target = body.get("target")
        self.target_sheet(target)
        with self.db_lock:
            self.settings.clear_sheet(target)
        return {"ok": True}

    def update_now(self, body: dict) -> dict:
        self.settings.data()  # a damaged settings file is refused here (409)
        return {"sheets": self.update_sheets(reason="asked", force=True)[1]}

    def check_sheet(self, body: dict) -> dict:
        sheet_id = self.target_sheet(body.get("target"))
        if not sheet_id:
            raise Refused("no_sheet", "There's no Sheet to check yet. Choose one first.", 422)
        check = self.google.check_file(sheet_id)
        if check["code"] != "ok":
            raise Refused(check["code"], check["message"], 422)
        sheets = self.update_sheets(lambda: self.job.rewrite(sheet_id), "Sheet checked")[1]
        return {"sheet": {"id": sheet_id, "title": check["title"], "code": "ok"}, "sheets": sheets}

    def use_sheet(self, body: dict) -> dict:
        """"Keep the Sheet's numbers": take back what a Sheet (e.g. filled by an older tracker) holds for its
        clients (All clients: the paused ones too, whose rows then leave it), then write it as usual. Nothing this
        computer has is lost: where both have a number, the more complete one stays."""
        target = body.get("target")
        sheet_id = self.target_sheet(target)
        if not sheet_id:
            raise Refused("no_sheet", "There's no Sheet to read.", 422)
        data = self.settings.data()
        clients = [c for c in data["clients"] if c.get("reddit_username")
                   and (target == ALL or c["id"] == target and not c["paused"])]
        if not clients:
            raise Refused("no_client", "This client is paused or has no Reddit username, so nothing can be kept.",
                          422)
        tabs = _tabs(self.google.get_meta(sheet_id, META_FIELDS))
        ours = [name for name in TABS if name in tabs]
        read = {**dict.fromkeys(TABS, []), **(dict(zip(ours, self.google.values_batch_get(
            sheet_id, [_quote(tabs[name]["title"]) for name in ours]))) if ours else {})}
        with self.db_lock:
            con = store.connect(self.db_path)
            try:
                configured = [c["reddit_username"] for c in data["clients"]]
                users = {c["reddit_username"].lower(): store.canonical_user(con, c["reddit_username"], configured)
                         for c in clients}
                store.backup_db(con, self.backups_dir)
                try:
                    got = store.import_sheet_tables(con, users, read["content"], read["content_history"],
                                                    read["account_daily"])
                except store.SheetLayoutError:
                    con.rollback()
                    raise Refused("not_ours", "This Sheet's tabs aren't laid out the way Reddit Tracker writes "
                                              "them, so its numbers can't be read. Make a new Sheet instead.", 422)
                except store.SheetValueError as e:
                    con.rollback()
                    raise Refused("bad_sheet", f"The Sheet's numbers can't be read: {e}. Nothing was changed. Fix or "
                                               "delete that row in the Sheet, then try again.", 422)
                con.commit()
            finally:
                con.close()
                self.numbers_changed()
            self.job.bump()
        if not got["items"] and not got["days"]:
            raise Refused("nothing_to_keep", "This Sheet has no rows for this client's Reddit username, so "
                                             "there was nothing to keep.", 422)
        sheets = self.update_sheets(lambda: self.job.rewrite(sheet_id), "kept the Sheet's numbers")[1]
        return {"kept": got, "sheets": sheets}

    def replace_anyway(self, body: dict) -> dict:
        sheet_id = self.target_sheet(body.get("target"))
        if not sheet_id:
            raise Refused("no_sheet", "There's no Sheet to replace.", 422)
        # under db_lock: it's about the numbers of this moment, never about a copy being put back right now
        return {"sheets": self.update_sheets(lambda: self.job.allow_shrink_once(sheet_id), "Replace anyway")[1]}

    # ---------------------------------------------------------------- Data Studio

    def report_for(self, client: dict, template: str | None) -> dict | None:
        """None: no button (no template, or no Sheet). url None: the content tab's id isn't known yet."""
        sid = client["sheet_id"]
        if not template or not sid:
            return None
        tab = ((self.job.sheet_status(sid) or {}).get("tabs") or {}).get("content")
        return {"url": report_link(template, sid, tab, client["name"]) if isinstance(tab, int) else None}

    def report(self, body: dict) -> dict:
        """The Data Studio link for a client whose Sheet's tab ids aren't known yet: asks Google once."""
        template = report_template_id(self.settings.data()["options"].get("report_template"))
        if not template:
            raise Refused("report_off", "Data Studio reports are turned off. Choose a template in Settings.", 409)
        client = self.settings.client(body.get("client"))
        sid = client["sheet_id"]
        if not sid:
            raise Refused("no_sheet", "This client has no Google Sheet yet. Choose or make one first.", 422)
        tabs = _tabs(self.google.get_meta(sid, META_FIELDS))
        if "content" not in tabs:
            raise Refused("not_filled", "This client's Sheet has no numbers yet. Import their reports first, "
                                        "then try again.", 422)
        self.job.set_tabs(sid, {name: tabs[name]["id"] for name in TABS if name in tabs})
        return {"url": report_link(template, sid, tabs["content"]["id"], client["name"])}

    def set_report_template(self, body: dict) -> dict:
        """link: a report link or id (your own template), None (ours again) or "" (turned off)."""
        link = body.get("link")
        if link is not None and not isinstance(link, str):
            raise Refused("bad_request", "Paste the link to your Data Studio report.", field="link")
        value = None if link is None else (report_id_from(link) if link.strip() else "")
        if value == REPORT_TEMPLATE:
            value = None
        with self.db_lock:
            self.settings.set_option("report_template", value)
        template = report_template_id(value)
        return {"report": {"id": template, "is_default": template == REPORT_TEMPLATE,
                           "url": f"https://datastudio.google.com/reporting/{template}" if template else None}}

    # ---------------------------------------------------------------- earlier copies and the backup file

    def list_copies(self) -> dict:
        con = store.open_read(self.db_path)
        try:
            same = store.same_copy(con)
        finally:
            con.close()
        found = backup.copies(self.backups_dir)
        # the one made right after a copy was put back is what's here now, and later the same as the one after it
        numbers = [c["id"] for c in found]
        twice = same in numbers and (same == numbers[0] or same + 1 in numbers)
        return {"copies": [c for c in found if not (twice and c["id"] == same)]}

    def put_back(self, body: dict) -> dict:
        """Go back to a copy made before an import. Clients and Sheets stay as they are now."""
        with self.db_lock:  # an import at the same moment could tidy this copy away
            path = backup.copy_path(self.backups_dir, body.get("id"))
            backup.look(path)
            return {"ok": True, "sheets": self.take_numbers(path)}

    def carry_on(self, body: dict) -> dict:
        """The numbers were lost, and the person starts again without a copy."""
        with self.db_lock:
            con = store.connect(self.db_path)
            try:
                backup.carry_on(con)
            finally:
                con.close()
        return {"ok": True}

    def take_numbers(self, path: Path, settings: dict | None = None) -> str:
        """Put a copy's numbers (and a backup file's settings) in place of what's here now, which is copied first.
        A Sheet that holds more than the copy isn't overwritten: its next write asks (sheets.ShrinkError)."""
        with self.db_lock:
            con = store.connect(self.db_path)
            try:
                store.backup_db(con, self.backups_dir, spare=path)
                with self.settings.taking_over(settings) if settings else contextlib.nullcontext() as swap:
                    def last_steps():
                        self.job.rewrite_all()  # before a Sheets update running now can read the new numbers
                        if swap:
                            swap()
                    backup.put_back(con, path, also=last_steps)
                try:  # copied as well: after a loss, the newest copy must be what was put back, not what was undone
                    store.backup_db(con, self.backups_dir, spare=path)
                    store.note_same_copy(con, max(store.backup_files(self.backups_dir)))
                except (OSError, sqlite3.Error) as e:
                    self.log(f"Couldn't copy the numbers that were put back: {e}")
            finally:
                con.close()
                self.numbers_changed()
            self.job.bump()
        return self.job.start("an earlier copy was put back")

    def backup_file(self) -> tuple[str, bytes]:
        """(file name, contents) of a backup to keep somewhere else."""
        with self.db_lock:  # clients and numbers from the same moment
            settings = self.settings.data()
            con = store.open_read(self.db_path)
            try:
                raw = backup.make_file(con, settings, self.data)
            finally:
                con.close()
        return f"Reddit Tracker backup {dt.date.today():%Y-%m-%d}{backup.FILE_END}", raw

    def open_backup(self, file: BinaryIO, use: bool = False) -> dict:
        """What a backup file holds; with use, put it in place of everything here."""
        with backup.open_file(file, self.data) as (db, settings, made_at):
            about = {"made_at": made_at, "clients": [c["name"] for c in settings["clients"]], **backup.look(db)}
            if not use:
                return about
            return {**about, "ok": True, "sheets": self.take_numbers(db, settings)}

    # ---------------------------------------------------------------- the rest

    def quit(self, body: dict) -> dict:
        """Close Reddit Tracker (it has no window of its own when it's opened from its icon). An import that's
        running is finished first; a Sheets update carries on at the next start."""
        if self.network or not self.stop:
            raise Refused("cant_quit", "This Reddit Tracker runs for every device on the network, so it can't be "
                                       "closed from here.", 409)

        def finish():
            with self.db_lock:
                time.sleep(0.3)  # the answer to the page goes out first
                self.stop()
        threading.Thread(target=finish, daemon=True).start()
        return {"ok": True}

    def new_link(self, body: dict) -> dict:
        if not self.network:
            raise Refused("not_network", "Other devices can only use Reddit Tracker when it's started with "
                                         "--network (the Raspberry Pi installer does that).", 409)
        with self.db_lock:
            self._key = self.settings.new_access_key()
        return {"links": self.links()}

    def restore(self, body: dict) -> dict:
        with self.db_lock:
            return {"ok": True, **self.settings.restore_last_saved()}

    def export(self, params: dict) -> tuple[str, Iterator[bytes]]:
        """(file name, CSV bytes in parts) of one client's tab, for "Download CSV": only that tab of that
        client is read, and sent as it's read (a long history is never in memory at once)."""
        client = self.settings.client((params.get("client") or [""])[0])
        tab = (params.get("tab") or ["content"])[0]
        if tab not in TABS:
            raise Refused("bad_request", "There's no such tab.")

        def parts():
            with self.read_tables({client["reddit_username"].lower()}, tab) as tables:
                yield "\ufeff".encode("utf-8")
                for text in store.export_csv(tables[tab]):
                    yield text.encode("utf-8")
        csv_parts = parts()
        first = next(csv_parts)  # the tables are read here: a problem is answered before the download starts
        return f"{client['name']} {tab}.csv", itertools.chain([first], csv_parts)


ROUTES = {"/api/files/preview": App.preview, "/api/files/import": App.import_files, "/api/google/begin": App.begin,
          "/api/google/finish": App.finish_pasted, "/api/google/signout": App.sign_out,
          "/api/google/remove-access": App.remove_access,
          "/api/clients/add": App.add_client, "/api/clients/update": App.update_client, "/api/clients/pause": App.pause,
          "/api/clients/remove": App.remove, "/api/sheets/new": App.new_sheet, "/api/sheets/stop": App.stop_sheet,
          "/api/sheets/update": App.update_now, "/api/sheets/check": App.check_sheet,
          "/api/sheets/replace-anyway": App.replace_anyway, "/api/sheets/use-sheet": App.use_sheet, "/api/network/new-link": App.new_link,
          "/api/quit": App.quit, "/api/settings/restore": App.restore, "/api/report": App.report,
          "/api/backups/put-back": App.put_back, "/api/backups/carry-on": App.carry_on,
          "/api/settings/report": App.set_report_template}


def run_command(*options: str) -> str:
    """How to run reddit_tracker.py with these options in a terminal on this computer."""
    return " ".join(("py" if os.name == "nt" else "python3", f'"{paths.app_dir() / "reddit_tracker.py"}"') + options)


def text_html(text: str) -> str:
    return html.escape(text, quote=False)


def small_page(title: str, body: str) -> bytes:
    return ('<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width='
            f'device-width,initial-scale=1"><link rel="icon" href="data:,"><title>{text_html(title)} · Reddit Tracker'
            '</title><style>body{font:16px/'
            '1.5 system-ui,sans-serif;max-width:34em;margin:12vh auto;padding:0 16px;color:#1c1c1c;background:#fff}'
            '@media(prefers-color-scheme:dark){body{color:#e6e6e6;background:#141414}}input{width:100%;box-sizing:'
            'border-box;font:inherit;padding:8px}button{font:inherit;min-height:44px;padding:8px 16px;margin-top:8px}'
            f'</style></head><body>{body}</body></html>').encode("utf-8")


CLOSE_SOON = "<script>setTimeout(function(){window.close()},1500)</script>"
COPY_SCRIPT = ("<script>document.getElementById('c').onclick=function(){var i=document.getElementById('u'),"
               "m=document.getElementById('m');i.focus();i.select();(navigator.clipboard?navigator.clipboard."
               "writeText(i.value):Promise.reject()).then(function(){m.textContent='Copied.'},function(){"
               "m.textContent='Press Ctrl+C (⌘C on a Mac) to copy it.'})}</script>")


class Handler(BaseHTTPRequestHandler):
    server_version = "RedditTracker"
    sys_version = ""
    timeout = 300
    is_local = False
    answered = False  # the answer has begun: a problem now can only cut it short

    @property
    def app(self) -> App:
        return self.server.app

    def local(self) -> bool:
        """This computer's own browser at its own address. Anything else needs the key (DNS rebinding too)."""
        port = self.server.server_address[1]
        names = ("127.0.0.1", "localhost", "[::1]")
        hosts = [f"{name}:{port}" for name in names] + (list(names) if port == 80 else [])  # browsers drop :80
        return peer_is_loopback(self) and self.headers.get("Host", "") in hosts

    def cookie(self, wanted: str = COOKIE) -> str:
        for part in (self.headers.get("Cookie") or "").split(";"):
            name, _, value = part.strip().partition("=")
            if name == wanted:
                return value
        return ""

    def allowed(self) -> bool:
        """This computer's browser with its key (other accounts and programs here don't have it), or another
        device with the --network key."""
        if self.is_local and same_key(self.cookie(local_cookie(self.app.port)), self.app.local_key()):
            return True
        return bool(self.app.network) and same_key(self.cookie(), self.app.access_key())

    # ---------------------------------------------------------------- answers

    def end_headers(self) -> None:
        for name, value in SECURITY:
            self.send_header(name, value)
        super().end_headers()

    def send(self, status: int, body, kind: str, headers: tuple = ()) -> None:
        """body: bytes, or bytes in parts (a download, sent as it's made: closing the connection ends it)."""
        try:
            self.send_response(status)
            self.send_header("Content-Type", kind)
            if isinstance(body, bytes):
                self.send_header("Content-Length", str(len(body)))
            for name, value in headers:
                self.send_header(name, value)
            self.end_headers()
            self.answered = True
            for part in [body] if isinstance(body, bytes) else body:
                self.wfile.write(part)
        except (ConnectionError, socket.timeout):
            pass  # the tab was closed or the connection dropped; the work itself is done

    def json(self, data: dict, status: int = 200) -> None:
        self.send(status, json.dumps(data, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

    def page(self, status: int, title: str, body: str) -> None:
        self.send(status, small_page(title, body), "text/html; charset=utf-8")

    def refuse(self, e) -> None:
        status = GOOGLE_STATUS.get(e.code, 502) if isinstance(e, GoogleError) else e.status  # not Google's own
        self.json({"error": e.message, "code": e.code, "field": getattr(e, "field", None)}, status)

    def need_link(self, as_page: bool = False) -> None:
        if self.is_local:
            text = ("Open Reddit Tracker from its icon (or its start file, for example start-mac.command or "
                    "start-windows.bat): it opens the page with this computer's key. Other accounts and programs on "
                    "this computer can't use it.")
        elif self.app.network:  # never the app's or data folder's place: this caller may be anyone on the network
            text = ("This device needs the Reddit Tracker link (it ends in ?key=…). On the computer where Reddit "
                    "Tracker runs, start it with --show-link to see it. Or copy it from Settings → Use from other "
                    "devices on a device that already works.")
        else:
            text = "Reddit Tracker only answers on the computer it runs on."
        if as_page:
            return self.page(403, "Needs the link", f"<h1>This device needs the link</h1><p>{text_html(text)}</p>")
        self.json({"error": text, "code": "need_link"}, 403)

    def key_cookie(self, name: str = COOKIE, key: str | None = None) -> tuple:
        key = key or self.app.access_key()
        return (("Set-Cookie", f"{name}={key}; HttpOnly; SameSite=Lax; Max-Age=31536000; Path=/"),)

    def log_request(self, code="-", size="-") -> None:
        path = (getattr(self, "path", "") or "").split("?", 1)[0]
        command = getattr(self, "command", None) or "-"
        code = code.value if isinstance(code, HTTPStatus) else code
        if not (command == "GET" and path in QUIET and str(code) == "200"):
            self.app.log(f"{command} {path} {code}", echo=False)

    def log_message(self, *args) -> None:  # never the raw request line: it can hold a sign-in code or a key
        pass

    def failed(self, e: Exception, path: str) -> None:
        self.app.log(f"{self.command} {path} failed: {type(e).__name__}: {str(e)[:300]}")
        if self.answered:  # a download that had begun: it ends short (the connection closes)
            self.close_connection = True
            return
        said = {"/api/files/import": "The import didn't finish: {}. Drop the files again to see which ones were saved.",
                "/api/files/preview": "The files couldn't be checked: {}.",
                "/api/status": "Reddit Tracker can't show your clients: {}."}.get(path, "That didn't work: {}.")
        self.json({"error": said.format(plain(e)), "code": "status_failed" if path == "/api/status" else "failed"},
                  500)

    # ---------------------------------------------------------------- GET

    def do_GET(self) -> None:
        path, _, query = self.path.partition("?")
        params = urllib.parse.parse_qs(query)
        self.is_local = self.local()
        if path == "/oauth":  # Google sends back the same browser, which has this computer's key
            return self.oauth(query) if self.is_local and self.allowed() else self.need_link(as_page=True)
        if path == "/" and "key" in params:
            return self.key_link(params["key"][0])
        if path == "/api/ping":  # the start files ask whether it's already running, and whose it is
            answer = {"app": "reddit-tracker", "version": VERSION, "network": self.app.network}
            if self.is_local and "ask" in params:
                answer["proof"] = proof(self.app.local_key(), self.app.port, params["ask"][0])
            return self.json(answer)
        if not self.allowed():
            return self.need_link(as_page=path == "/")
        try:
            if path == "/":
                body = PAGE.read_bytes()
                if self.app.google.test_mode:
                    body = body.replace(b"<body>", b"<body>" + TEST_BANNER, 1)
                return self.send(200, body, "text/html; charset=utf-8", () if self.is_local else self.key_cookie())
            if path in FONTS:
                return self.send(200, FONTS[path].read_bytes(), "font/woff2")
            if path == "/api/status":
                return self.json(self.app.status(remote=not self.is_local))
            if path == "/api/backups":
                return self.json(self.app.list_copies())
            if path in ("/api/export.csv", "/api/backup-file"):
                csv = path == "/api/export.csv"
                name, data = self.app.export(params) if csv else self.app.backup_file()
                plain_name = re.sub(r"[^A-Za-z0-9 ._-]", "_", name)
                return self.send(200, data, "text/csv; charset=utf-8" if csv else "application/octet-stream", ((
                    "Content-Disposition",
                    f'attachment; filename="{plain_name}"; filename*=UTF-8\'\'{urllib.parse.quote(name)}'),))
            self.json({"error": "There's no such page.", "code": "no_such_page"}, 404)
        except (SettingsError, Refused, GoogleError) as e:
            self.refuse(e)
        except Exception as e:
            self.failed(e, path)

    def key_link(self, key: str) -> None:
        """The link for other devices: the right key sets the cookie and goes to the page."""
        if self.is_local and same_key(key, self.app.local_key()):
            return self.send(302, b"", "text/plain",
                             (("Location", "/"),) + self.key_cookie(local_cookie(self.app.port), self.app.local_key()))
        if self.app.network and same_key(key, self.app.access_key()):
            return self.send(302, b"", "text/plain", (("Location", "/"),) + self.key_cookie())
        if self.allowed():  # this computer, or a device that still has a working key (an old bookmark)
            return self.send(302, b"", "text/plain", (("Location", "/"),))
        self.need_link(as_page=True)

    def oauth(self, query: str) -> None:
        """Where Google sends the browser back after Allow. Never shows what the address holds,
        except to hand it to the device where the sign-in started."""
        try:
            done = self.app.finish(urllib.parse.parse_qs(query, keep_blank_values=True))
            text = f"Got your Sheet “{done['picked_title']}”." if done["purpose"] == "pick" else "You're signed in."
            return self.page(200, "Done", f"<h1>{text_html(text)}</h1><p>You can close this tab and go back to "
                                          f"Reddit Tracker.</p>{CLOSE_SOON}")
        except GoogleError as e:
            if e.code == "bad_state":
                url = html.escape(f"http://{self.headers.get('Host')}{self.path}")
                return self.page(200, "Sign-in", (
                    "<h1>Finish signing in on the other device</h1><p>This sign-in was started on another device (like "
                    "a Raspberry Pi), or it's old. If you started it on another device, copy this address and paste it "
                    f'there:</p><input id="u" readonly value="{url}" aria-label="The whole address"><button id="c">'
                    'Copy</button><p id="m" role="status"></p><p>Otherwise go back to Reddit Tracker and try again.</p>'
                    + COPY_SCRIPT))
            message = e.message
        except (SettingsError, Refused) as e:
            message = e.message
        except Exception as e:
            self.app.log(f"GET /oauth failed: {type(e).__name__}")
            message = sentence(e)
        self.page(200, "That didn't work", f"<h1>That didn't work</h1><p>{text_html(message)}</p><p>You can close "
                                           "this tab and go back to Reddit Tracker.</p>")

    # ---------------------------------------------------------------- POST

    def from_page(self, kind: str = "application/json") -> bool:
        """Only Reddit Tracker's own page sends this kind (never what a plain form sends) with X-RT, from its own
        address."""
        origin = self.headers.get("Origin")
        return (self.headers.get("Content-Type", "").split(";")[0].strip().lower() == kind
                and self.headers.get("X-RT") == "1"
                and (origin is None or urllib.parse.urlsplit(origin).netloc == self.headers.get("Host")))

    def drain(self, left: int) -> None:
        """Read what's left of a request that's refused, so the browser gets to see the answer."""
        self.close_connection = True
        while left > 0:
            chunk = self.rfile.read(min(left, 1 << 20))
            if not chunk:
                break
            left -= len(chunk)

    def opened_backup(self, size: int, use: bool) -> dict:
        """The page sends a backup file as it is. Kept on disk, not in memory: it can be bigger than anything else."""
        with contextlib.ExitStack() as opened:
            left = size
            try:
                file = opened.enter_context(tempfile.TemporaryFile(prefix=backup.TEMPORARY, dir=self.app.data))
                while left > 0:
                    chunk = self.rfile.read(min(left, 1 << 20))
                    if not chunk:
                        raise ConnectionError("the page went away")
                    left -= len(chunk)
                    file.write(chunk)
                file.seek(0)
            except OSError as e:  # e.g. the disk is full or can't be written to
                if not isinstance(e, (ConnectionError, socket.timeout)):
                    self.drain(left)
                raise
            return self.app.open_backup(file, use)

    def do_POST(self) -> None:
        path, _, query = self.path.partition("?")
        opens = path == OPEN_BACKUP
        self.is_local = self.local()
        if not self.allowed():
            return self.need_link()
        if not self.from_page("application/octet-stream" if opens else "application/json"):
            return self.json({"error": "Reddit Tracker only takes requests from its own page.", "code": "forbidden"}, 403)
        try:
            size = int(self.headers.get("Content-Length", ""))
        except ValueError:
            return self.json({"error": "The request had no length.", "code": "bad_request"}, 411)
        limit = MAX_BACKUP if opens else MAX_BODY
        if size > limit:
            self.drain(size if size <= 2 * limit else 0)
            return self.json({"error": TOO_BIG_BACKUP if opens else TOO_BIG, "code": "too_big"}, 413)
        if opens:
            try:
                return self.json(self.opened_backup(size, "use=1" in query.split("&")))
            except SettingsError as e:
                return self.refuse(e)
            except Exception as e:
                return self.failed(e, path)
        try:
            body = json.loads(self.rfile.read(max(size, 0)).decode("utf-8") or "{}")
        except (ValueError, RecursionError):  # not JSON, not UTF-8, or nested too deep
            body = None
        if not isinstance(body, dict):
            return self.json({"error": "The request wasn't readable. Reload the page.", "code": "bad_request"}, 400)
        route = ROUTES.get(path)
        if route is None:
            return self.json({"error": "There's no such page.", "code": "no_such_page"}, 404)
        try:
            answer = route(self.app, body)
            if "links" in answer:  # the page opens the first one: keep this device on the address it uses
                answer["links"].sort(key=lambda link: urllib.parse.urlsplit(link).netloc != self.headers.get("Host"))
            self.json(answer)
        except (SettingsError, Refused, GoogleError) as e:
            self.refuse(e)
        except Exception as e:
            self.failed(e, path)


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = os.name != "nt"
    app: App

    def server_bind(self) -> None:
        """Without looking up this computer's name, as HTTPServer does. Nothing needs it, and on some Macs it takes
        half a minute and makes the Mac ask whether Python may "find devices on local networks"."""
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]

    def handle_error(self, request, client_address) -> None:
        """A request that broke off: a closed tab or a dropped connection is normal and stays quiet;
        anything else goes in log.txt (never a traceback in the console window)."""
        e = sys.exc_info()[1]
        if not isinstance(e, (ConnectionError, socket.timeout)):
            self.app.log(f"A request failed: {type(e).__name__}: {str(e)[:300]}", echo=False)


def create(app: App, port: int, host: str | None = None) -> Server:
    """Bind the server on 127.0.0.1 (with --network: every address of this computer)."""
    server = Server((host or ("0.0.0.0" if app.network else "127.0.0.1"), port), Handler)
    server.app = app
    app.port = server.server_address[1]
    return server


def local_cookie(port: int) -> str:
    """A browser sends its cookies to every port of 127.0.0.1, so two copies next to each other (two data folders)
    need names of their own."""
    return LOCAL_COOKIE if port == DEFAULT_PORT else f"{LOCAL_COOKIE}_{port}"


def is_free(port: int) -> bool:
    """Nothing uses this port. (Asking a free port whether Reddit Tracker is there takes Windows a second.)"""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        try:
            if os.name == "nt":  # which would share the port with a copy that's open for the whole network
                s.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            s.bind(("" if os.name == "nt" else "127.0.0.1", port))
            return True
        except OSError:
            return False


def proof(key: str | None, port: int, ask: str) -> str:
    """Shows that this copy has the key, without the key itself. The port is in it, so that a program that pretends to
    be Reddit Tracker can't pass on another copy's answer as its own."""
    return hmac.new((key or secrets.token_hex()).encode("utf-8"), f"{port} {ask}".encode("utf-8"), "sha256").hexdigest()


def look(port: int, data: Path, tries: int = 1) -> dict | None:
    """The Reddit Tracker on this port (what ping says), or None. "mine" is added: whether it uses this data folder; if
    not, it's another account's on this computer. None: it can't prove it, so it's older than 1.2.0 (or it isn't
    Reddit Tracker at all). Only one that proved it may be opened: the browser gives the page this computer's key."""
    ask = secrets.token_hex(16)
    answer = ping(port, tries, ask)
    if answer:
        key = saved_key(data)  # after the answer: a copy that is only just starting has made it by then
        answer["mine"] = (bool(key) and same_key(str(answer["proof"]), proof(key, port, ask)) if "proof" in answer
                          else None)
    return answer


def too_old(answer: dict) -> str:
    """What to do about a Reddit Tracker that can't prove whose it is."""
    if answer.get("network"):
        return ("An older Reddit Tracker is already open on this computer, for your other devices too. Close its window, "
                "then open this again. (On a Raspberry Pi that you set up with the one line from the README, there's no "
                "window: paste that line again first.)")
    return ("An older Reddit Tracker is already open on this computer (maybe in another person's account). Close its "
            "window there, then open this again.")


def ping(port: int, tries: int = 1, ask: str = "") -> dict | None:
    """The /api/ping answer of a Reddit Tracker on this port, or None. tries > 1 also waits a moment for
    a copy that is only just starting (two starts at the same moment)."""
    for i in range(tries):
        try:
            got, until = b"", time.monotonic() + 2
            with socket.create_connection(("127.0.0.1", port), timeout=1) as s:
                s.sendall(f"GET /api/ping{f'?ask={ask}' if ask else ''} HTTP/1.0\r\nHost: 127.0.0.1:{port}\r\n\r\n"
                          .encode("ascii"))
                # any program can be on this port: one that never stops talking must not keep this one from starting
                while len(got) < 10_000 and time.monotonic() < until:
                    part = s.recv(10_000)
                    if not part:
                        break
                    got += part
            answer = json.loads(got.partition(b"\r\n\r\n")[2].decode("utf-8"))
            if isinstance(answer, dict) and answer.get("app") == "reddit-tracker":
                return answer
        except Exception:
            pass
        if i + 1 < tries:
            time.sleep(0.25)
    return None


def saved_key(data: Path) -> str | None:
    """This computer's key, as the copy that uses this data folder saved it."""
    try:
        return Settings(data / "settings.json", data / "backups").option("local_key")
    except SettingsError as e:
        return key_in_backup(e.backup, "local_key")


def open_page(url: str) -> None:
    """Open the page in the browser. On Linux with xdg-open itself, so that a browser it starts doesn't take over this
    app's private umask (its downloads would be too)."""
    if sys.platform.startswith("linux") and shutil.which("xdg-open"):
        try:
            opening = subprocess.Popen(["xdg-open", url], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                       stderr=subprocess.DEVNULL, start_new_session=True, umask=0o022)
            if opening.wait(5) == 0:
                return
        except subprocess.TimeoutExpired:
            return  # on a Raspberry Pi it stays as long as the browser is open
        except OSError:
            pass
    webbrowser.open(url)


def already_running(args, port: int, answer: dict, data: Path) -> int:
    """This person's Reddit Tracker already answers on this port: open it (0), or say why this start can't work (3)."""
    url = f"http://127.0.0.1:{port}"
    if args.network and not answer.get("network"):
        say("Reddit Tracker is already open on this computer, but only for this computer. Quit it (Settings → Quit "
            "Reddit Tracker, or close its window), then start it again.")
        return 3  # won't work until the other copy is closed (install-raspberry-pi.sh looks for 3)
    if args.network or args.no_browser:
        say(f"Reddit Tracker is already running: {url}")
    else:
        say(f"Reddit Tracker is already running. Opening it: {url}")
        open_page(f"{url}/?key={saved_key(data)}")
    return 0


def show_link(data: Path, port: int) -> int:
    """--show-link: print the links for other devices, without starting anything."""
    settings = Settings(data / "settings.json", data / "backups")
    try:
        key = settings.option("access_key")
    except SettingsError as e:
        key = key_in_backup(e.backup)
    if not key:
        say("Reddit Tracker hasn't started in network mode yet.")
        return 0
    for host in lan_hosts():
        say(f"http://{host}:{port}/?key={key}")
    return 0


def on_screen() -> bool:
    """Printing to a window someone is looking at (not a system log such as the Raspberry Pi's journal)."""
    try:
        return sys.stdout.isatty()
    except (AttributeError, ValueError):
        return False


def banner(app: App) -> None:
    shown = on_screen()  # a key printed into a system log could be read by others: there, it's left out
    lines = ["", f"Reddit Tracker {VERSION} is running.",
             f"Open it in your browser: {app.local_link() if shown else f'http://127.0.0.1:{app.port}'}"]
    if app.network:
        lines += ["On your phone or another computer on the same network, open (keep this link private):"]
        lines += [f"  {link}" if shown else f"  {link.split('?', 1)[0]}?key=… (run with --show-link to see it)"
                  for link in app.links()]
    if app.google.test_mode:
        lines.append("TEST MODE: Google is simulated on this computer. Nothing goes to the real Google.")
    lines += [f"Your data folder: {app.data}", "Keep this window open while you use Reddit Tracker. Close it to stop.",
              ""]
    say("\n".join(lines))


STOP_SIGNALS = ("SIGINT", "SIGTERM", "SIGHUP")


def _stop(*_) -> None:
    _hold_signals()  # closing a window sends SIGHUP twice: the second must not cut the clean-up short
    raise KeyboardInterrupt


def _hold_signals() -> dict:
    """Ignore Ctrl+C, SIGTERM and SIGHUP while Reddit Tracker closes up: {signal: its handler before}."""
    held = {}
    if threading.current_thread() is threading.main_thread():
        for name in STOP_SIGNALS:
            if hasattr(signal, name):
                held[getattr(signal, name)] = signal.signal(getattr(signal, name), signal.SIG_IGN)
    return held


def main(args, on_ready=None) -> int:
    """Start Reddit Tracker (args from reddit_tracker.py). on_ready(server) is for tests."""
    data = paths.data_dir(args.data)
    port = args.port or DEFAULT_PORT
    if args.show_link:
        return show_link(data, port)
    app = server = None
    served, before = False, {}
    try:
        ports = range(port, port + (1 if args.network or args.port else 11))  # a fixed port, or the next free one

        others: dict[int, dict] = {}  # {port: the Reddit Tracker there, which isn't this person's or can't prove it}

        def running(p: int, tries: int = 1) -> dict | None:
            """This person's Reddit Tracker, if it's open on this port. (For the whole network there's only one.)"""
            answer = look(p, data, tries)
            if answer and not (answer["mine"] or args.network):
                others[p] = answer  # another account's is like any other program
                return None
            return answer
        for p in ports:  # all of them first: the usual port may have been taken when this person's copy started
            answer = None if p > port and is_free(p) else running(p)
            if answer:
                return already_running(args, p, answer, data)
        for p in ports:
            old = next((a for a in others.values() if a["mine"] is None), None)
            if old:  # it may be this person's: never two of them with the same numbers
                say(too_old(old))
                return 3
            if p in others:  # a Mac would let this one share the port
                continue
            try:
                app = app or App(data, network=args.network)
                server = create(app, p)
                break
            except store.ForeignDatabase as e:
                say(f"Reddit Tracker didn't start. {e}")
                return 1
            except sqlite3.Error as e:
                answer = "locked" in str(e) and running(p, tries=12)  # another copy starting at the same moment
                if answer:
                    return already_running(args, p, answer, data)
                if p in others:
                    continue
                say(f"Reddit Tracker didn't start. {CANT_SAVE} Its data folder: {data}" if engine.unwritable(e) else
                    f"Reddit Tracker didn't start: its database in {data} can't be opened ({e}).")
                return 1
            except OSError:
                answer = running(p, tries=2)  # taken a moment ago by another copy starting at the same moment?
                if answer:
                    return already_running(args, p, answer, data)
        if server is None:
            say(f"Reddit Tracker didn't start: another program is using port {port}. Close that program, or start "
                f"Reddit Tracker with another port, for example: {run_command('--port', str(port + 20))}")
            return 1
        banner(app)
        app.log(f"Reddit Tracker {VERSION} started on port {app.port}.", echo=False)

        def resume() -> None:
            try:
                if app.job.resume() == "started":
                    app.log("The Google Sheets were missing the newest numbers, so they're being updated now.")
            except Exception as e:
                app.log(f"The Google Sheets update couldn't start: {type(e).__name__}")
            app.keep_checking_sign_in()
        threading.Thread(target=resume, daemon=True).start()
        if not (args.no_browser or args.network):
            threading.Timer(0.5, open_page, [app.local_link()]).start()
        if on_ready:
            on_ready(server)
        if threading.current_thread() is threading.main_thread():  # systemd's stop: close up like Ctrl+C
            before[signal.SIGINT] = signal.getsignal(signal.SIGINT)
            before[signal.SIGTERM] = signal.signal(signal.SIGTERM, _stop)
            # closing the Terminal window too (unless started with nohup, which ignores it)
            if hasattr(signal, "SIGHUP") and signal.getsignal(signal.SIGHUP) is signal.SIG_DFL:
                before[signal.SIGHUP] = signal.signal(signal.SIGHUP, _stop)
        served = True
        app.stop = server.shutdown
        try:
            server.serve_forever(poll_interval=0.25)
            say("Reddit Tracker was closed from its page.")
        except KeyboardInterrupt:
            say("Reddit Tracker stopped.")
        return 0
    finally:
        held = _hold_signals()
        try:
            if server:
                server.server_close()
            if app:
                app.close(stopping=served)
        finally:
            for sig, handler in {**held, **before}.items():  # as they were before (this may be a test)
                signal.signal(sig, handler)
