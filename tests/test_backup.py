"""Going back to an earlier copy, the backup file, and starting with a damaged or missing database.
Synthetic clients only (Acme Jane / acme_jane, Bolt Bikes / bolt_bikes)."""
from __future__ import annotations

import io
import json
import os
import sqlite3
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
for _folder in (HERE.parent, HERE):
    if str(_folder) not in sys.path:
        sys.path.insert(0, str(_folder))

import builders as b  # noqa: E402
import test_server as ts  # noqa: E402
from rt import backup, settings, store  # noqa: E402
from rt.server import App  # noqa: E402

POSTS, COMMENTS, ACCOUNT, BOLT_POSTS = ts.POSTS, ts.COMMENTS, ts.ACCOUNT, ts.BOLT_POSTS


def rows(path: Path) -> dict:
    """Everything a database holds, by table."""
    con = sqlite3.connect(str(path))
    try:
        return {t: sorted((r for r in con.execute(f"SELECT * FROM {t}") if r[0] != store.SAME_COPY), key=repr)
                for t in store.TABLES}
    finally:
        con.close()


class PutBackTests(ts.Base):
    def setUp(self):
        super().setUp()
        self.sign_in()
        self.acme, self.bolt = self.add("acme_jane", "Acme Jane"), self.add("bolt_bikes", "Bolt Bikes")
        self.sid = self.ok("/api/sheets/new", {"target": self.acme["id"]})["sheet"]["id"]
        self.bolt_sid = self.ok("/api/sheets/new", {"target": self.bolt["id"]})["sheet"]["id"]
        self.wait_sheets()
        self.db = self.data / "reddit.db"

    def copies(self) -> list[dict]:
        return self.get("/api/backups").body["copies"]

    def test_undo_an_import(self):
        self.assertEqual(self.copies(), [])
        self.drop(POSTS)
        first = rows(self.db)
        self.drop(COMMENTS, BOLT_POSTS)
        self.wait_sheets()
        full, sheet = rows(self.db), self.fake.values(self.sid, "content")
        newest = self.copies()[0]  # made before the second import
        self.assertEqual((newest["items"], newest["newest"]), (len(first["pro_items"]), "2026-10-08"))
        self.assertEqual(self.ok("/api/backups/put-back", {"id": newest["id"]})["ok"], True)
        self.wait_sheets()
        self.assertEqual(rows(self.db), first)
        # the Sheets that now hold more than this computer are not touched: their page asks first
        states = {c["name"]: (c["sheet"]["state"], c["sheet"]["code"], c["sheet"]["fix"]) for c in self.status()["clients"]}
        self.assertEqual(states, dict.fromkeys(("Acme Jane", "Bolt Bikes"), ("problem", "shrink", "replace")))
        self.assertEqual(self.fake.values(self.sid, "content"), sheet)
        self.ok("/api/sheets/replace-anyway", {"target": self.acme["id"]})
        self.wait_sheets()
        self.assert_sheet(self.sid, {"acme_jane"})
        # putting back can be undone too
        self.ok("/api/backups/put-back", {"id": self.copies()[0]["id"]})
        self.wait_sheets()
        self.assertEqual(rows(self.db), full)
        self.assertEqual([c["sheet"]["state"] for c in self.status()["clients"]], ["ok", "ok"])
        self.assert_sheet(self.sid, {"acme_jane"})
        self.assert_sheet(self.bolt_sid, {"bolt_bikes"})

    def test_what_was_put_back_isnt_offered_as_a_copy(self):
        self.drop(POSTS)
        self.drop(COMMENTS)
        before = [c["id"] for c in self.copies()]
        self.ok("/api/backups/put-back", {"id": before[0]})
        found = store.backup_files(self.data / "backups")
        self.assertEqual([c["id"] for c in self.copies()], [max(found) - 1, *before])  # not the newest: it's what's here
        self.drop(COMMENTS)
        self.assertEqual([c["id"] for c in self.copies()][:2], [max(found) + 1, max(found) - 1])  # nor the same one twice

    def test_the_all_clients_sheet_keeps_a_client_this_computer_doesnt_know(self):
        """The backup was made before Cedar was added: the Sheet is the only place that has its numbers."""
        sid = self.ok("/api/sheets/new", {"target": "all"})["sheet"]["id"]
        self.drop(POSTS, BOLT_POSTS)
        self.wait_sheets()
        raw = self.app.backup_file()[1]
        cedar = self.add("cedar_cafe", "Cedar Cafe")
        self.drop(("cedar_cafe Post Insights Report.csv", b.report("post", b.post_rows(4, prefix="Cedar"))))
        self.wait_sheets()
        full = {t: self.fake.values(sid, t) for t in ("content", "content_history", "account_daily")}
        self.assertIn("cedar_cafe", {r[1] for r in full["content"]})
        self.assertEqual(self.post("/api/backups/open?use=1", raw=raw, headers={
            "Content-Type": "application/octet-stream"}).status, 200)
        self.wait_sheets()

        def check(says):
            self.assertEqual({t: self.fake.values(sid, t) for t in full}, full)
            sheet = self.status()["all_sheet"]
            self.assertEqual(sheet["code"], "shrink")
            self.assertIn(says, sheet["message"])
        check("also has numbers of u/cedar_cafe that")
        self.ok("/api/sheets/use-sheet", {"target": "all"})  # pressed too soon: still nothing is lost
        self.wait_sheets()
        check("add the missing client first")
        cedar = self.add("cedar_cafe", "Cedar Cafe")
        self.ok("/api/sheets/use-sheet", {"target": "all"})
        self.wait_sheets()
        self.assertEqual(self.status()["all_sheet"]["state"], "ok")
        self.assertEqual({t: sorted(self.fake.values(sid, t), key=repr) for t in full},
                         {t: sorted(v, key=repr) for t, v in full.items()})
        self.assertEqual(self.client(cedar["id"])["items"], 4)
        self.ok("/api/clients/pause", {"id": cedar["id"], "paused": True, "rev": self.app.settings.rev()})
        self.wait_sheets()
        self.assertNotIn("cedar_cafe", {r[1] for r in self.fake.values(sid, "content")})  # saved here: it may go

    def test_a_mistyped_username_never_empties_the_sheet(self):
        self.drop(POSTS)
        self.wait_sheets()
        full = self.fake.values(self.sid, "content")
        self.app.close()
        with tempfile.TemporaryDirectory() as tmp:
            other = App(Path(tmp), google=self.fake.client(Path(tmp), self.clock), timer=ts.NoTimer, echo=False)
            try:
                wrong = other.add_client({"rev": other.settings.rev(), "username": "acme-jane", "name": "Acme"})["client"]
                other.settings.set_sheet(wrong["id"], self.sid, "Shared")
                other.update_now({})
                for _ in range(500):
                    if not other.job.state()["running"]:
                        break
                    ts.time.sleep(0.01)
                status = other.job.sheet_status(self.sid)
            finally:
                other.close()
        self.assertEqual(status["code"], "shrink")
        self.assertIn("numbers of u/acme_jane that", status["message"])
        self.assertIn("correct the username", status["message"])
        self.assertEqual(self.fake.values(self.sid, "content"), full)

    def test_nothing_changes_when_it_fails(self):
        self.drop(POSTS)
        self.drop(COMMENTS)
        before, copy = rows(self.db), self.copies()[0]
        for bad in (999, "1", None, True):
            r = self.post("/api/backups/put-back", {"id": bad})
            if bad is not True:  # True is 1, the first copy: harmless
                self.assertEqual((r.status, r.body["code"]), (404, "no_such_copy"), bad)
        self.ok("/api/backups/put-back", {"id": self.copies()[0]["id"]})
        self.assertEqual(rows(self.db), before)
        with mock.patch.object(store, "backup_db", side_effect=OSError(28, "No space left on device")):
            r = self.post("/api/backups/put-back", {"id": copy["id"]})
        self.assertEqual(r.status, 500)
        self.assertEqual(rows(self.db), before)
        path = store.backup_files(self.data / "backups")[copy["id"]]
        path.write_bytes(path.read_bytes()[:5000])
        self.assertNotIn(copy["id"], [c["id"] for c in self.copies()])  # a damaged copy isn't offered
        r = self.post("/api/backups/put-back", {"id": copy["id"]})
        self.assertEqual((r.status, r.body["code"]), (422, "not_a_backup"))
        self.assertEqual(rows(self.db), before)

    def test_the_copy_put_back_is_never_tidied_away_first(self):
        self.drop(POSTS)
        for _ in range(8):
            self.app.numbers_changed()
            con = store.connect(self.db)
            store.backup_db(con, self.data / "backups")
            con.close()
        oldest = self.copies()[4]["id"]  # the next copy pushes this one out
        self.ok("/api/backups/put-back", {"id": oldest})
        self.assertIn(oldest, store.backup_files(self.data / "backups"))

    def test_an_unused_go_ahead_ends_with_the_undo(self):
        """"Use this computer's numbers" said while offline isn't about the copy put back after it."""
        self.drop(POSTS)
        self.drop(COMMENTS)
        self.wait_sheets()
        sheet = self.fake.values(self.sid, "content")
        self.fake.offline = True
        self.ok("/api/sheets/replace-anyway", {"target": self.acme["id"]})
        self.wait_sheets()
        self.fake.offline = False
        self.ok("/api/backups/put-back", {"id": self.copies()[0]["id"]})
        self.wait_sheets()
        self.assertEqual(self.client(self.acme["id"])["sheet"]["code"], "shrink")
        self.assertEqual(self.fake.values(self.sid, "content"), sheet)


class BackupFileTests(ts.Base):
    def setUp(self):
        super().setUp()
        self.sign_in()
        self.acme = self.add("acme_jane", "Acme Jane")
        self.sid = self.ok("/api/sheets/new", {"target": self.acme["id"]})["sheet"]["id"]
        self.drop(POSTS, COMMENTS, ACCOUNT)
        self.wait_sheets()

    def raw(self) -> bytes:
        return self.app.backup_file()[1]

    def open(self, raw: bytes, use: bool = False, kind: str = "application/octet-stream", **headers):
        return self.post("/api/backups/open" + ("?use=1" if use else ""), raw=raw,
                         headers={"Content-Type": kind, **headers})

    def test_what_is_in_it(self):
        self.app.settings.new_access_key()
        r = self.get("/api/backup-file")
        self.assertEqual((r.status, r.headers["Content-Type"]), (200, "application/octet-stream"))
        self.assertRegex(r.headers["Content-Disposition"], r'filename="Reddit Tracker backup \d{4}-\d\d-\d\d\.rtbackup"')
        raw = self.raw()
        with zipfile.ZipFile(io.BytesIO(raw)) as z:
            self.assertEqual(z.namelist(), ["backup.json", "settings.json", "reddit.db"])
            inside = b"".join(z.read(n) for n in z.namelist())
            self.assertEqual(json.loads(z.read("settings.json"))["clients"][0]["name"], "Acme Jane")
        token = json.loads((self.data / "google_token.json").read_text(encoding="utf-8"))
        secrets = [self.app.local_key(), self.app.settings.option("access_key"), token["refresh_token"],
                   token["access_token"], token["email"]]
        for secret in secrets:  # neither the sign-in nor this computer's keys
            self.assertTrue(secret)
            self.assertNotIn(secret.encode("utf-8"), inside)
        self.assertFalse([p.name for p in self.data.iterdir() if p.name.startswith(".backup-")])

    def test_on_another_computer(self):
        raw, full = self.raw(), rows(self.data / "reddit.db")
        with tempfile.TemporaryDirectory() as tmp:
            other = App(Path(tmp), google=self.fake.client(Path(tmp), self.clock), timer=ts.NoTimer, echo=False)
            try:
                key = other.local_key()
                about = other.open_backup(io.BytesIO(raw))
                self.assertEqual((about["clients"], about["newest"]), (["Acme Jane"], "2026-10-08"))
                self.assertEqual((about["items"], about["days"]), (len(full["pro_items"]), len(full["account_daily"])))
                self.assertEqual(other.settings.clients(), [])  # only looked at so far
                other.open_backup(io.BytesIO(raw), use=True)
                self.assertEqual(rows(Path(tmp) / "reddit.db"), full)
                self.assertEqual(other.settings.clients(), self.app.settings.clients())
                self.assertEqual(other.local_key(), key)  # the open page keeps working
                for _ in range(500):
                    if not other.job.state()["running"]:
                        break
                    ts.time.sleep(0.01)
                self.assertEqual(other.status(False)["clients"][0]["sheet"]["state"], "ok")  # the same Sheet carries on
                self.assert_sheet(self.sid, {"acme_jane"})
            finally:
                other.close()

    def test_it_replaces_everything_or_nothing(self):
        raw, full = self.raw(), rows(self.data / "reddit.db")
        self.add("bolt_bikes", "Bolt Bikes")
        self.drop(BOLT_POSTS)
        now = rows(self.data / "reddit.db")
        saved = (self.data / "settings.json").read_bytes()

        class Full(sqlite3.Connection):
            """A disk that's full just when the numbers become final."""
            def commit(self):
                raise sqlite3.OperationalError("database or disk is full")

        def on_a_full_disk(path):
            return sqlite3.connect(str(path), factory=Full)
        no_space = OSError(28, "No space left on device")
        for broken in (mock.patch.object(store, "connect", on_a_full_disk),
                       mock.patch.object(settings, "_ready", side_effect=no_space),
                       mock.patch.object(settings, "_swap", side_effect=no_space)):
            with broken, mock.patch.object(store, "backup_db"):
                self.assertEqual(self.open(raw, use=True).status, 500)
            self.assertEqual(rows(self.data / "reddit.db"), now)
            self.assertEqual((self.data / "settings.json").read_bytes(), saved)
            self.assertEqual([p.name for p in self.data.iterdir() if p.name.endswith(".tmp")], [])
        self.assertEqual(len(self.app.settings.clients()), 2)
        self.assertEqual(self.open(raw, use=True).status, 200)
        self.assertEqual(rows(self.data / "reddit.db"), full)
        self.assertEqual([c["name"] for c in self.app.settings.clients()], ["Acme Jane"])
        self.wait_sheets()

    def test_other_files_are_refused(self):
        before, good = rows(self.data / "reddit.db"), self.raw()

        def packed(**parts) -> bytes:
            out = io.BytesIO()
            with zipfile.ZipFile(io.BytesIO(good)) as src, zipfile.ZipFile(out, "w") as z:
                for name in src.namelist():
                    data = parts.get(name.split(".")[0], src.read(name))
                    if data is not None:
                        z.writestr(name, data)
            return out.getvalue()
        old_tracker = self.data / "other.db"
        con = sqlite3.connect(str(old_tracker))
        con.execute("CREATE TABLE things (a)")
        con.commit()
        con.close()
        for raw in (b"", b"hello", b.POSTS_CSV.encode("utf-8"), good[:len(good) // 2], packed(backup=None),
                    packed(backup=b"[]"), packed(backup=b'{"kind": "other"}'), packed(settings=b"{"),
                    packed(settings=b'{"clients": [{}]}'), packed(reddit=None), packed(reddit=b"not a database at all"),
                    packed(reddit=old_tracker.read_bytes())):
            r = self.open(raw, use=True)
            self.assertEqual((r.status, r.body["code"]), (422, "not_a_backup"), raw[:40])
        self.assertEqual(rows(self.data / "reddit.db"), before)
        self.assertEqual(len(self.app.settings.clients()), 1)

    def test_a_big_one_opens(self):
        raw = self.raw()
        with mock.patch.object(ts.server, "MAX_BODY", len(raw) // 2):  # the limit for dropped files isn't about this
            r = self.open(raw)
            self.assertEqual((r.status, r.body["clients"]), (200, ["Acme Jane"]))
            self.assertEqual(self.post("/api/files/preview", raw=raw).status, 413)
        with mock.patch.object(ts.server, "MAX_BACKUP", len(raw) - 1):
            r = self.open(raw)
        self.assertEqual((r.status, r.body["code"], "Drop fewer" in r.body["error"]), (413, "too_big", False))
        self.assertEqual([p.name for p in self.data.iterdir() if p.name.startswith((".backup-", "tmp"))], [])

    def test_only_from_the_page(self):
        raw = self.raw()
        self.drop(("acme_jane Post Insights Report.csv",
                   b.report("post", b.post_rows(2, day="2026-10-15", newest="2026-10-14", prefix="N"))))
        before = rows(self.data / "reddit.db")
        for kind in ("text/plain", "multipart/form-data", "application/x-www-form-urlencoded", "application/json"):
            self.assertEqual(self.open(raw, True, kind).status, 403, kind)
        self.assertEqual(self.open(raw, True, **{"X-RT": None}).status, 403)
        self.assertEqual(self.open(raw, True, Origin="http://example.com").status, 403)
        self.assertEqual(self.open(raw, True, Cookie=None).status, 403)
        self.assertEqual(self.post("/api/clients/add", raw=b"{}", headers={"Content-Type": "application/octet-stream"})
                         .status, 403)
        self.assertEqual(rows(self.data / "reddit.db"), before)

    def test_a_full_disk_while_opening(self):
        full = mock.patch.object(ts.server.tempfile, "TemporaryFile", side_effect=OSError(28, "No space left on device"))
        with full:
            r = self.open(self.raw(), use=True)
        self.assertEqual(r.status, 500)
        self.assertEqual(self.open(self.raw()).status, 200)

    def test_a_disk_that_cant_be_written_to_is_said_for_a_big_one_too(self):
        cant = mock.patch.object(ts.server.tempfile, "TemporaryFile", side_effect=PermissionError(13, "Permission denied"))
        with cant:
            r = self.open(b"x" * 4_000_000)
        self.assertEqual(r.status, 500)
        self.assertIn("can't save", r.body["error"])

    def test_a_folder_that_cant_be_removed_at_once(self):
        """Windows: a virus scanner still reads what was just written."""
        raw, real, tries = self.raw(), backup.shutil.rmtree, []

        def busy(path, ignore_errors=False, **kw):
            tries.append(path)
            if len(tries) % 3:
                if not ignore_errors:
                    raise PermissionError(13, "in use")
            else:
                real(path, ignore_errors=ignore_errors, **kw)
        with mock.patch.object(backup.shutil, "rmtree", busy), mock.patch.object(backup.time, "sleep"):
            self.assertEqual(self.open(raw, use=True).status, 200)
            self.assertEqual(self.get("/api/backup-file").status, 200)
        self.assertEqual(list(self.data.glob(".backup-*")), [])

    def test_a_newer_one_says_so(self):
        with mock.patch.object(store, "SCHEMA_VERSION", "0"):
            r = self.open(self.raw())
        self.assertEqual((r.status, r.body["code"]), (422, "newer_backup"))


class StartTests(ts.Base):
    """Starting with a database that's damaged or gone."""

    def setUp(self):
        super().setUp()
        self.sign_in()
        self.acme = self.add("acme_jane", "Acme Jane")
        self.sid = self.ok("/api/sheets/new", {"target": self.acme["id"]})["sheet"]["id"]
        self.drop(POSTS)
        self.drop(COMMENTS, ACCOUNT)
        self.wait_sheets()
        self.db = self.data / "reddit.db"

    def start_again(self) -> None:
        """Close Reddit Tracker, let the test change its files, and open it again."""
        self.app.close()
        self.change()
        self.app = App(self.data, google=self.google, timer=ts.NoTimer, echo=False)
        self.addCleanup(self.app.close)
        self.srv.app, self.app.port = self.app, self.port

    def damage(self) -> None:
        raw = bytearray(self.db.read_bytes())
        raw[4096:len(raw) // 2] = b"\x5a" * (len(raw) // 2 - 4096)
        self.db.write_bytes(raw)

    def check_offer(self, problem: str) -> None:
        sheet = self.fake.values(self.sid, "content")
        s = self.status()
        self.assertEqual((s["database"]["problem"], s["database"]["copy"]["newest"]), (problem, "2026-10-08"))
        self.app.job.bump()
        self.app.job.start()
        self.wait_sheets()
        self.assertEqual(self.fake.values(self.sid, "content"), sheet)  # an empty database never empties a Sheet
        self.assertEqual(self.status()["clients"][0]["sheet"]["code"], "shrink")
        self.ok("/api/backups/put-back", {"id": s["database"]["copy"]["id"]})
        self.wait_sheets()
        s = self.status()
        self.assertIsNone(s["database"])
        self.assertGreater(s["clients"][0]["items"], 0)

    def test_a_damaged_database_is_kept_and_a_copy_is_offered(self):
        self.change = self.damage
        self.start_again()
        self.assertTrue((self.data / "backups" / "reddit-damaged.1.db").exists())
        self.change = lambda: None
        self.start_again()  # still offered after another start
        self.check_offer("damaged")

    def test_a_file_that_isnt_a_database(self):
        self.change = lambda: self.db.write_bytes(b"garbage " * 2000)
        self.start_again()
        self.check_offer("damaged")

    def test_a_database_that_is_gone(self):
        self.change = self.db.unlink
        self.start_again()
        self.check_offer("missing")
        self.change = lambda: self.db.write_bytes(b"")  # emptied, e.g. by a full disk
        self.start_again()
        self.assertEqual(self.status()["database"]["problem"], "missing")
        self.assertEqual(self.ok("/api/backups/carry-on"), {"ok": True})
        self.assertIsNone(self.status()["database"])

    def test_the_copy_from_before_the_loss_stays_on_offer(self):
        """Files dropped before the button is pressed: the newest copy then holds only what came after the loss."""
        good = self.status()["clients"][0]["items"]
        self.change = self.db.unlink
        self.start_again()
        offer = self.status()["database"]["copy"]
        self.assertGreater(offer["items"], 0)
        self.drop(("acme_jane Post Insights Report.csv",
                   b.report("post", b.post_rows(2, day="2026-10-15", newest="2026-10-14", prefix="N"))))
        for _ in range(8):
            con = store.connect(self.db)
            store.backup_db(con, self.data / "backups")
            con.close()
        self.assertEqual(self.status()["database"]["copy"], offer)
        self.ok("/api/backups/put-back", {"id": offer["id"]})
        self.assertEqual(self.status()["clients"][0]["items"], offer["items"])
        self.ok("/api/sheets/use-sheet", {"target": self.acme["id"]})  # the Sheet has what came after that copy
        self.wait_sheets()
        s = self.status()
        self.assertEqual((s["clients"][0]["items"], s["database"]), (good, None))

    def test_no_empty_copy_is_offered(self):
        for path in store.backup_files(self.data / "backups").values():
            con = store.open_read(path)
            empty = not con.execute("SELECT 1 FROM pro_items").fetchone()
            con.close()
            if not empty:
                path.unlink()
        self.change = self.db.unlink
        self.start_again()
        self.assertEqual(self.status()["database"], {"problem": "missing", "copy": None})

    def test_a_lost_database_never_empties_a_sheet_later_on(self):
        """As many new rows as the Sheet has, week after week, are still other rows."""
        self.change = self.db.unlink
        self.start_again()
        self.ok("/api/backups/carry-on")
        before = {t: self.fake.values(self.sid, t) for t in ("content", "content_history", "account_daily")}
        n = len(before["content"])
        for week in ("2026-10-15", "2026-10-22"):
            self.drop(("acme_jane Post Insights Report.csv", b.report("post", b.post_rows(
                n, day=week, newest=b.shift(week, -1), prefix=f"N{week}"))))
            self.wait_sheets()
            self.assertEqual(self.client(self.acme["id"])["sheet"]["code"], "shrink")
        self.assertEqual({t: self.fake.values(self.sid, t) for t in before}, before)

    def test_another_computers_rows_are_never_overwritten(self):
        with tempfile.TemporaryDirectory() as tmp:
            other = App(Path(tmp), google=self.fake.client(Path(tmp), self.clock), timer=ts.NoTimer, echo=False)
            try:
                theirs = other.add_client({"rev": other.settings.rev(), "username": "acme_jane", "name": "Acme"})["client"]
                other.settings.set_sheet(theirs["id"], self.sid, "Shared")
                n = len(self.fake.values(self.sid, "content")) - 1
                text = b.report("post", b.post_rows(n, day="2026-10-15", newest="2026-10-14", prefix="B"))
                other.import_files({"files": [b.dropped("f", "acme_jane Post Insights Report.csv", text,
                                                        expect=theirs["id"])]})
                self.wait_for(other)
                other.replace_anyway({"target": theirs["id"]})
                self.wait_for(other)
                sheet = self.fake.values(self.sid, "content")
                self.assertEqual(len(sheet) - 1, n)
            finally:
                other.close()
        self.drop(("acme_jane Post Insights Report.csv",
                   b.report("post", b.post_rows(3, day="2026-10-22", newest="2026-10-21", prefix="C"))))
        self.wait_sheets()
        self.assertEqual(self.client(self.acme["id"])["sheet"]["code"], "shrink")
        self.assertEqual(self.fake.values(self.sid, "content"), sheet)

    def wait_for(self, app: App) -> None:
        for _ in range(500):
            if not app.job.state()["running"]:
                return
            ts.time.sleep(0.01)
        self.fail("The other computer's Sheets update didn't finish")

    def test_an_unused_go_ahead_ends_with_the_loss(self):
        """"Use this computer's numbers" pressed without internet, then the database is lost: the update that
        resumes at the next start must not empty the Sheet."""
        for change in (self.db.unlink, self.damage):
            with self.subTest(change):
                before = {t: self.fake.values(self.sid, t) for t in ("content", "content_history", "account_daily")}
                self.app.job.allow_shrink_once(self.sid)
                self.app.job.bump()
                self.change = change
                self.start_again()
                self.assertEqual(self.app.job.resume(), "started")
                self.wait_sheets()
                self.assertEqual({t: self.fake.values(self.sid, t) for t in before}, before)
                self.assertEqual(self.client(self.acme["id"])["sheet"]["code"], "shrink")
                self.ok("/api/backups/put-back", {"id": self.status()["database"]["copy"]["id"]})
                self.ok("/api/sheets/use-sheet", {"target": self.acme["id"]})
                self.wait_sheets()

    def test_after_an_undo_the_right_copy_is_offered(self):
        good = rows(self.db)
        self.drop(("acme_jane Post Insights Report.csv",
                   b.report("post", b.post_rows(5, day="2026-10-15", newest="2026-10-14", prefix="Wrong"))))
        self.ok("/api/backups/put-back", {"id": self.get("/api/backups").body["copies"][0]["id"]})
        self.assertEqual(rows(self.db), good)
        self.wait_sheets()
        self.change = self.db.unlink
        self.start_again()
        self.ok("/api/backups/put-back", {"id": self.status()["database"]["copy"]["id"]})
        self.assertEqual(rows(self.db), good)
        self.wait_sheets()

    def test_leftovers_of_a_power_cut_go(self):
        old, new = self.data / ".backup-old", self.data / ".backup-new"
        for folder in (old, new):
            folder.mkdir()
            (folder / "reddit.db").write_bytes(b"numbers")
        (self.data / ".backup-file").write_bytes(b"upload")
        for p in (old, self.data / ".backup-file"):
            os.utime(p, (1_700_000_000, 1_700_000_000))
        self.change = lambda: None
        self.start_again()
        self.assertEqual([p.name for p in self.data.glob(".backup-*")], [".backup-new"])

    def test_a_first_start_has_nothing_to_offer(self):
        with tempfile.TemporaryDirectory() as tmp:
            fresh = App(Path(tmp), google=self.fake.client(Path(tmp), self.clock, sign_in=False), timer=ts.NoTimer,
                        echo=False)
            try:
                self.assertIsNone(fresh.status(False)["database"])
                self.assertEqual(fresh.list_copies(), {"copies": []})
            finally:
                fresh.close()

    def test_another_programs_database_is_never_moved(self):
        with tempfile.TemporaryDirectory() as tmp:
            con = sqlite3.connect(str(Path(tmp) / "reddit.db"))
            con.execute("CREATE TABLE things (a)")
            con.commit()
            con.close()
            with self.assertRaises(store.ForeignDatabase):
                backup.start_database(Path(tmp) / "reddit.db", Path(tmp) / "backups", True)
            self.assertEqual([p.name for p in Path(tmp).iterdir()], ["reddit.db"])


if __name__ == "__main__":
    unittest.main()
