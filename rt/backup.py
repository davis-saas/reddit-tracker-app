"""Copies of the numbers: putting an earlier one back, the backup file to keep somewhere else, and starting
again when the database is damaged or gone. The copies themselves are made by store.backup_db."""
from __future__ import annotations

import contextlib
import io
import json
import shutil
import sqlite3
import tempfile
import time
import zipfile
import zlib
from pathlib import Path
from typing import BinaryIO, Callable, Iterator

from . import VERSION, paths, store
from .settings import SettingsError, readable

FILE_KIND = "reddit-tracker-backup"
TEMPORARY = ".backup-"  # how the names of folders and files used for a moment start
FILE_END = ".rtbackup"  # not .zip: Safari unpacks those by itself
MAX_DATABASE = 2_000_000_000  # unpacked; a file that claims more isn't a backup of ours


class BackupError(SettingsError):
    """A copy or backup file that can't be used, answered like a settings problem."""


def _not_ours() -> BackupError:
    return BackupError("not_a_backup", "That isn't a Reddit Tracker backup file, or it's damaged. Nothing was changed. "
                                       f"Backup files end in {FILE_END}.")


# ---------------------------------------------------------------- The copies on this computer

def look(path: Path) -> dict:
    """What a copy of the database holds: {"items", "days", "newest"}. Raises BackupError when it can't be used."""
    try:
        con = store.open_read(path)
        try:
            tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            made = tables.issuperset(store.TABLES) and con.execute(
                "SELECT value FROM meta WHERE key='schema_version'").fetchone()
            if not made or con.execute("PRAGMA quick_check(1)").fetchone()[0] != "ok":
                raise _not_ours()
            if made[0] != store.SCHEMA_VERSION:
                raise BackupError("newer_backup", "This backup was made by a newer Reddit Tracker. Download the newest "
                                                  "version, then open it there.")
            newest = con.execute("SELECT MAX(d) FROM (SELECT MAX(export_date) d FROM uploads UNION ALL "
                                 "SELECT MAX(export_date) FROM pro_snapshots)").fetchone()[0]
            return {"items": con.execute("SELECT COUNT(*) FROM pro_items").fetchone()[0],
                    "days": con.execute("SELECT COUNT(*) FROM account_daily").fetchone()[0], "newest": newest}
        finally:
            con.close()
    except sqlite3.Error:
        raise _not_ours() from None


def copies(backups_dir: Path) -> list[dict]:
    """The copies made before imports, newest first: {"id", "at", "items", "days", "newest"}. One that can't be
    read is left out."""
    out = []
    for n, path in sorted(store.backup_files(backups_dir).items(), reverse=True):
        try:
            out.append({"id": n, "at": paths.utc(path.stat().st_mtime), **look(path)})
        except (OSError, BackupError):
            continue
    return out


def copy_path(backups_dir: Path, number) -> Path:
    path = store.backup_files(backups_dir).get(number) if isinstance(number, int) else None
    if path is None:
        raise BackupError("no_such_copy", "That copy isn't there any more. Reload the page.", status=404)
    return path


def put_back(con: sqlite3.Connection, path: Path, also: Callable[[], None] | None = None) -> None:
    """Make the database hold what the copy at `path` holds: all of it or, if anything fails, nothing. also():
    done just before it's final, so it stops the change when it fails (what it did is its caller's to undo when
    the last step fails). con: nothing unsaved on it."""
    con.execute("ATTACH DATABASE ? AS copy", (str(path),))
    try:
        try:
            con.execute("BEGIN IMMEDIATE")
            for table in store.TABLES:
                columns = ", ".join(r[1] for r in con.execute(f"PRAGMA main.table_info({table})"))
                con.execute(f"DELETE FROM main.{table}")
                con.execute(f"INSERT INTO main.{table} ({columns}) SELECT {columns} FROM copy.{table}")
            con.execute("DELETE FROM main.meta WHERE key IN (?, ?)", (store.TROUBLE, store.SAME_COPY))
            if also:
                also()
            con.commit()
        except BaseException:
            con.rollback()
            raise
    finally:
        con.execute("DETACH DATABASE copy")


# ---------------------------------------------------------------- The backup file

@contextlib.contextmanager
def _for_a_moment(folder: Path) -> Iterator[Path]:
    """A folder that's removed again. On Windows a virus scanner may still be reading what was just written: that
    must not turn finished work into an error (tidy removes what stays)."""
    tmp = Path(tempfile.mkdtemp(prefix=TEMPORARY, dir=folder))
    try:
        yield tmp
    finally:
        for wait in (0.05, 0.1, 0.2, 0.4, 0.8, 0):
            shutil.rmtree(tmp, ignore_errors=True)
            if not tmp.exists():
                break
            time.sleep(wait)


def make_file(con: sqlite3.Connection, settings: dict, folder: Path) -> bytes:
    """Everything needed on another computer (clients and numbers), without the Google sign-in and this
    computer's own keys. folder: where the database is copied to for a moment."""
    options = {k: v for k, v in settings["options"].items() if k not in ("access_key", "local_key")}
    parts = [("backup.json", json.dumps({"kind": FILE_KIND, "version": VERSION, "made_at": paths.now_utc()}).encode()),
             ("settings.json", json.dumps({**settings, "options": options}, ensure_ascii=False, indent=2).encode("utf-8"))]
    out = io.BytesIO()
    with _for_a_moment(folder) as tmp, zipfile.ZipFile(out, "w") as z:
        copy = tmp / "reddit.db"
        store.copy_db(con, copy)
        for name, data in parts + [("reddit.db", copy.read_bytes())]:
            info = zipfile.ZipInfo(name)  # its own fixed date: a clock before 1980 (a Raspberry Pi) can't be stored
            info.compress_type = zipfile.ZIP_DEFLATED
            z.writestr(info, data)
    return out.getvalue()


@contextlib.contextmanager
def open_file(file: BinaryIO, folder: Path) -> Iterator[tuple[Path, dict, str | None]]:
    """(its database in a temporary file, its settings, when it was made) of a backup file. BackupError when it
    isn't one."""
    with _for_a_moment(folder) as tmp:
        db = tmp / "reddit.db"
        try:
            with zipfile.ZipFile(file) as z:
                sizes = {i.filename: i.file_size for i in z.infolist()}
                if max(sizes.get("backup.json", 0), sizes.get("settings.json", 0)) > 10_000_000 \
                        or sizes.get("reddit.db", 0) > MAX_DATABASE:
                    raise _not_ours()
                about = json.loads(z.read("backup.json").decode("utf-8"))
                if about.get("kind") != FILE_KIND:
                    raise _not_ours()
                settings = readable(z.read("settings.json"))
                with z.open("reddit.db") as src, open(db, "wb") as dst:
                    while True:
                        part = src.read(1 << 20)
                        if not part:
                            break
                        dst.write(part)
        except (zipfile.BadZipFile, zlib.error, KeyError, ValueError, AttributeError, EOFError, RuntimeError):
            raise _not_ours() from None  # RuntimeError: a zip with a password, or packed some other way
        if settings is None:
            raise _not_ours()
        yield db, settings, about.get("made_at")


# ---------------------------------------------------------------- Starting

def tidy(folder: Path) -> None:
    """Remove what a power cut left of a backup being saved or opened: it can hold all the numbers. Not anything
    from the last hour: another Reddit Tracker may be using this folder."""
    for left in Path(folder).glob(TEMPORARY + "*"):
        with contextlib.suppress(OSError):
            if time.time() - left.stat().st_mtime > 3600:
                shutil.rmtree(left) if left.is_dir() else left.unlink()


def damaged(e: BaseException) -> bool:
    return isinstance(e, sqlite3.DatabaseError) and any(w in str(e) for w in ("malformed", "not a database"))


def start_database(path: Path, backups_dir: Path, clients: bool) -> str | None:
    """Make sure there's a database to work with. A damaged one is moved to the backups folder and a new, empty
    one takes its place; so does one that's gone although there are clients. Returns "damaged" or "missing" the
    time it happens; store.trouble says so until a copy is put back or the person carries on without."""
    new, problem = not path.exists() or path.stat().st_size == 0, None
    try:
        con = store.connect(path)
        try:
            if not new and con.execute("PRAGMA quick_check(1)").fetchone()[0] != "ok":
                raise sqlite3.DatabaseError("malformed")
        finally:
            con.close()
        if not (new and clients):
            return None
        problem = "missing"
    except sqlite3.DatabaseError as e:
        if not damaged(e):
            raise
        backups_dir.mkdir(parents=True, exist_ok=True)
        n = 1
        while (backups_dir / f"reddit-damaged.{n}.db").exists():
            n += 1
        for end in ("-wal", "-shm", ""):  # the database itself last: until then, the next start does this again
            part = path.with_name(path.name + end)
            if part.exists():
                paths.replace(part, backups_dir / f"reddit-damaged.{n}.db{end}")
        problem = "damaged"
    # settled now: the copies made from here on hold only what came after the loss
    note = {"problem": problem, "copy": next((c for c in copies(backups_dir) if c["items"] or c["days"]), None)}
    con = store.connect(path)
    try:
        con.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (store.TROUBLE, json.dumps(note)))
        con.commit()
    finally:
        con.close()
    return problem


def carry_on(con: sqlite3.Connection) -> None:
    con.execute("DELETE FROM meta WHERE key=?", (store.TROUBLE,))
    con.commit()
