# SPDX-License-Identifier: GPL-3.0-or-later
"""SQLite storage for projects, tasks, and daily check-ins."""

from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS projects (
    id          INTEGER PRIMARY KEY,
    name        TEXT NOT NULL,
    path        TEXT UNIQUE,
    created_at  TEXT NOT NULL,
    archived_at TEXT
);
CREATE TABLE IF NOT EXISTS tasks (
    id           INTEGER PRIMARY KEY,
    project_id   INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    title        TEXT NOT NULL,
    percent      INTEGER NOT NULL DEFAULT 0,
    repeat       TEXT,
    someday      INTEGER NOT NULL DEFAULT 0,
    created_at   TEXT NOT NULL,
    started_at   TEXT,
    completed_at TEXT
);
CREATE TABLE IF NOT EXISTS checkins (
    task_id INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    day     TEXT NOT NULL,
    at      TEXT NOT NULL,
    PRIMARY KEY (task_id, day)
);
CREATE INDEX IF NOT EXISTS tasks_project ON tasks(project_id);
"""

# Bump this and add a step to MIGRATIONS whenever the schema changes.
SCHEMA_VERSION = 4


def name_key(name: str) -> str:
    """The form used to compare project names: Unicode-aware and case-insensitive."""
    return name.strip().casefold()


def _dedupe_names(db: sqlite3.Connection) -> None:
    """Rename projects whose names collide once case is ignored, oldest keeps its name."""
    seen: set[str] = set()
    for row in db.execute("SELECT id, name FROM projects ORDER BY id").fetchall():
        base, name, n = row[1], row[1], 2
        while name_key(name) in seen:
            name = f"{base}-{n}"
            n += 1
        seen.add(name_key(name))
        if name != base:
            db.execute("UPDATE projects SET name = ? WHERE id = ?", (name, row[0]))


def _migrate_1(db: sqlite3.Connection) -> None:
    """Project names become unique (ignoring ASCII case)."""
    _dedupe_names(db)
    db.execute("CREATE UNIQUE INDEX IF NOT EXISTS projects_name ON projects(lower(name))")


def _migrate_2(db: sqlite3.Connection) -> None:
    """Uniqueness moves to a stored casefolded key.

    SQLite's lower() folds only ASCII, so accented names that differ only in case, or a
    German sharp s and "ss", could both exist before. casefold() catches them.
    """
    db.execute("DROP INDEX IF EXISTS projects_name")
    db.execute("ALTER TABLE projects ADD COLUMN name_key TEXT")
    _dedupe_names(db)
    for row in db.execute("SELECT id, name FROM projects").fetchall():
        db.execute("UPDATE projects SET name_key = ? WHERE id = ?", (name_key(row[1]), row[0]))
    db.execute("CREATE UNIQUE INDEX projects_name_key ON projects(name_key)")


def _migrate_3(db: sqlite3.Connection) -> None:
    """Tasks get a change counter, rev, that goes up whenever a task's state changes.

    The dashboard's Undo compares it to tell whether a task was changed since (from the
    terminal, say), even within the same second. A trigger keeps it, so every writer
    counts, older brainstash versions included. Title edits and moves do not count.
    """
    db.execute("ALTER TABLE tasks ADD COLUMN rev INTEGER NOT NULL DEFAULT 0")
    db.execute("""
        CREATE TRIGGER tasks_rev AFTER UPDATE OF percent, started_at, completed_at, someday ON tasks
        WHEN OLD.percent IS NOT NEW.percent OR OLD.started_at IS NOT NEW.started_at
          OR OLD.completed_at IS NOT NEW.completed_at OR OLD.someday IS NOT NEW.someday
        BEGIN
            UPDATE tasks SET rev = rev + 1 WHERE id = NEW.id;
        END""")


def _migrate_4(db: sqlite3.Connection) -> None:
    """Done tasks remember their state from just before, so reopen can put it back.

    prev_percent is NULL when nothing was saved (a task finished before this schema).
    Triggers keep the columns: they are filled when a task becomes done, by any writer,
    and cleared when it stops being done.
    """
    for col in ("prev_percent INTEGER", "prev_started_at TEXT", "prev_someday INTEGER"):
        db.execute(f"ALTER TABLE tasks ADD COLUMN {col}")
    db.execute("""
        CREATE TRIGGER tasks_prev_save AFTER UPDATE OF completed_at ON tasks
        WHEN OLD.completed_at IS NULL AND NEW.completed_at IS NOT NULL
        BEGIN
            UPDATE tasks SET prev_percent = OLD.percent, prev_started_at = OLD.started_at,
                             prev_someday = OLD.someday WHERE id = NEW.id;
        END""")
    db.execute("""
        CREATE TRIGGER tasks_prev_clear AFTER UPDATE OF completed_at ON tasks
        WHEN NEW.completed_at IS NULL
        BEGIN
            UPDATE tasks SET prev_percent = NULL, prev_started_at = NULL, prev_someday = NULL
            WHERE id = NEW.id;
        END""")


MIGRATIONS = {1: _migrate_1, 2: _migrate_2, 3: _migrate_3, 4: _migrate_4}

MAX_TITLE = 2000
MAX_NAME = 200

ACTIVE_DAYS = 7
FMT = "%Y-%m-%d %H:%M:%S"


STATUS_ORDER = {"Active": 0, "New": 1, "Resting": 2, "Done": 3, "Archived": 4}


def sort_projects(items: list[dict]) -> list[dict]:
    """Group by status, newest activity first within each group."""
    items.sort(key=lambda s: s["last_activity"], reverse=True)
    items.sort(key=lambda s: STATUS_ORDER[s["status"]])
    return items


class TaskError(Exception):
    """A user-facing problem, such as an unknown task id."""


def clean_text(text: str, what: str, limit: int) -> str:
    """Trim, fold any run of whitespace or control characters to one space, and check the length."""
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        raise TaskError(f"{what} contains bytes that are not valid text (check the terminal's encoding)") from None
    text = " ".join("".join(" " if (ord(c) < 32 or ord(c) == 127) else c for c in text).split())
    if not text:
        raise TaskError(f"{what} cannot be empty")
    if len(text) > limit:
        raise TaskError(f"{what} is too long ({len(text)} characters; the limit is {limit})")
    return text


def default_db_path() -> Path:
    env = os.environ.get("BRAINSTASH_DB")
    if env:
        return Path(env).expanduser()
    base = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share")
    return base / "brainstash" / "tasks.db"


def clock() -> datetime:
    """The current time. Every date and time in this module comes from here, so tests can freeze it."""
    return datetime.now()


def today_date() -> date:
    return clock().date()


def now() -> str:
    return clock().strftime(FMT)


def today() -> str:
    return today_date().isoformat()


def parse(ts: str | None) -> datetime | None:
    return datetime.strptime(ts, FMT) if ts else None


class Store:
    def __init__(self, path: Path | None = None):
        self.path = path or default_db_path()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.path, timeout=10)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys = ON")
        self._depth = 0
        self._upgrade()

    def _upgrade(self) -> None:
        version = self.db.execute("PRAGMA user_version").fetchone()[0]
        if version > SCHEMA_VERSION:
            raise TaskError(
                f"{self.path} was written by a newer brainstash (schema {version}); upgrade brainstash to use it"
            )
        if version == SCHEMA_VERSION:
            return
        self.db.executescript(SCHEMA)
        with self._write():
            # Re-read inside the lock: another process may have upgraded meanwhile.
            version = self.db.execute("PRAGMA user_version").fetchone()[0]
            for v in range(version + 1, SCHEMA_VERSION + 1):
                MIGRATIONS[v](self.db)
            self.db.execute(f"PRAGMA user_version = {max(version, SCHEMA_VERSION)}")

    @contextmanager
    def _write(self):
        """One write transaction that holds the database lock from the first read.

        Nested calls join the outer transaction, so a method may call another.
        """
        if self._depth:
            self._depth += 1
            try:
                yield
            finally:
                self._depth -= 1
            return
        if self.db.in_transaction:
            self.db.commit()
        self.db.execute("BEGIN IMMEDIATE")
        self._depth = 1
        try:
            yield
        except BaseException:
            self.db.rollback()
            raise
        finally:
            self._depth = 0
        self.db.commit()

    def close(self) -> None:
        self.db.close()

    # ---- projects -------------------------------------------------------

    def project(self, pid: int) -> sqlite3.Row:
        row = self.db.execute("SELECT * FROM projects WHERE id = ?", (pid,)).fetchone()
        if not row:
            raise TaskError(f"No project with id {pid}")
        return row

    def project_by_path(self, path: str) -> sqlite3.Row | None:
        return self.db.execute("SELECT * FROM projects WHERE path = ?", (path,)).fetchone()

    def _by_key(self, name: str) -> sqlite3.Row | None:
        return self.db.execute("SELECT * FROM projects WHERE name_key = ?", (name_key(name),)).fetchone()

    def find_projects(self, name: str) -> list[sqlite3.Row]:
        """Exact case-insensitive match first, then prefix, then substring.

        Archived projects match only by exact name, so a partial name never files
        new work somewhere hidden.
        """
        rows = self.db.execute("SELECT * FROM projects ORDER BY archived_at IS NOT NULL, name").fetchall()
        key = name_key(name)
        exact = [r for r in rows if r["name_key"] == key]
        if exact:
            return exact
        live = [r for r in rows if not r["archived_at"]]
        for test in (lambda n: n.startswith(key), lambda n: key in n):
            hits = [r for r in live if test(r["name_key"])]
            if hits:
                return hits
        return []

    def project_by_name(self, name: str, exact: bool = False) -> sqlite3.Row | None:
        """Find a project by name. With exact=True a partial match is an error, not a hit."""
        if not name.strip():
            raise TaskError("Project name cannot be empty")
        hits = self.find_projects(name)
        is_exact = bool(hits) and hits[0]["name_key"] == name_key(name)
        if exact and hits and not is_exact:
            names = ", ".join(f'"{h["name"]}"' for h in hits)
            raise TaskError(f'No project named exactly "{name.strip()}" (did you mean {names}?)')
        if len(hits) > 1 and not is_exact:
            names = ", ".join(h["name"] for h in hits)
            raise TaskError(f'"{name}" matches more than one project: {names}')
        return hits[0] if hits else None

    def _check_name_free(self, name: str, except_id: int | None = None) -> None:
        row = self._by_key(name)
        if row and row["id"] != except_id:
            raise TaskError(f'A project named "{row["name"]}" already exists')

    def _insert_project(self, name: str, path: str | None) -> int:
        cur = self.db.execute(
            "INSERT INTO projects (name, name_key, path, created_at) VALUES (?, ?, ?, ?)",
            (name, name_key(name), path, now()),
        )
        return int(cur.lastrowid or 0)

    def create_project(self, name: str, path: str | None = None) -> sqlite3.Row:
        name = clean_text(name, "Project name", MAX_NAME)
        with self._write():
            self._check_name_free(name)
            pid = self._insert_project(name, path)
        return self.project(pid)

    def area(self, name: str) -> tuple[sqlite3.Row, bool]:
        """The project with exactly this name, created as an area if missing. Returns (row, created)."""
        name = clean_text(name, "Project name", MAX_NAME)
        with self._write():
            row = self._by_key(name)
            if row:
                return row, False
            pid = self._insert_project(name, None)
        return self.project(pid), True

    def project_for_folder(self, path: str) -> sqlite3.Row:
        row = self.project_by_path(path)
        if row:
            return row
        try:
            base = clean_text(Path(path).name, "Folder name", MAX_NAME - 10)
        except TaskError:
            base = "folder"  # the folder's name is blank, unprintable, or too long
        with self._write():
            # Check again under the lock in case another process just created it.
            row = self.project_by_path(path)
            if row:
                return row
            name, n = base, 2
            while self._by_key(name):
                name = f"{base}-{n}"
                n += 1
            pid = self._insert_project(name, path)
        return self.project(pid)

    def rename_project(self, pid: int, name: str) -> sqlite3.Row:
        name = clean_text(name, "Project name", MAX_NAME)
        with self._write():
            self.project(pid)
            self._check_name_free(name, pid)
            self.db.execute("UPDATE projects SET name = ?, name_key = ? WHERE id = ?", (name, name_key(name), pid))
        return self.project(pid)

    def link_project(self, pid: int, path: str | None) -> sqlite3.Row:
        with self._write():
            self.project(pid)
            if path:
                other = self.project_by_path(path)
                if other and other["id"] != pid:
                    # Checked under the lock, so no task can be added to it before the delete.
                    if self._task_count(other["id"]):
                        raise TaskError(
                            f'This folder already belongs to "{other["name"]}", which has tasks. '
                            "Unlink or rename that project first."
                        )
                    self.db.execute("DELETE FROM projects WHERE id = ?", (other["id"],))
            self.db.execute("UPDATE projects SET path = ? WHERE id = ?", (path, pid))
        return self.project(pid)

    def set_archived(self, pid: int, archived: bool) -> sqlite3.Row:
        with self._write():
            self.project(pid)
            self.db.execute(
                "UPDATE projects SET archived_at = ? WHERE id = ?",
                (now() if archived else None, pid),
            )
        return self.project(pid)

    def delete_project(self, pid: int) -> None:
        with self._write():
            self.db.execute("DELETE FROM projects WHERE id = ?", (pid,))

    def _task_count(self, pid: int) -> int:
        return self.db.execute("SELECT count(*) FROM tasks WHERE project_id = ?", (pid,)).fetchone()[0]

    # ---- tasks ----------------------------------------------------------

    def task(self, tid: int) -> sqlite3.Row:
        row = self.db.execute("SELECT * FROM tasks WHERE id = ?", (tid,)).fetchone()
        if not row:
            raise TaskError(f"No task #{tid}")
        return row

    def add_task(self, pid: int, title: str, daily: bool = False) -> sqlite3.Row:
        title = clean_text(title, "Task text", MAX_TITLE)
        with self._write():
            self.project(pid)
            cur = self.db.execute(
                "INSERT INTO tasks (project_id, title, repeat, created_at) VALUES (?, ?, ?, ?)",
                (pid, title, "daily" if daily else None, now()),
            )
        return self.task(int(cur.lastrowid or 0))

    def start_task(self, tid: int) -> sqlite3.Row:
        with self._write():
            t = self.task(tid)
            if t["repeat"]:
                raise TaskError(f"#{tid} is a daily task; use done to check it off for today")
            if t["completed_at"]:
                raise TaskError(f"#{tid} is already done (reopen it first)")
            if not t["started_at"]:
                self.db.execute("UPDATE tasks SET started_at = ?, someday = 0 WHERE id = ?", (now(), tid))
        return self.task(tid)

    def unstart_task(self, tid: int) -> tuple[sqlite3.Row, sqlite3.Row]:
        """Take back a start: clear the start time and set progress to 0. Returns (before, after)."""
        with self._write():
            t = self.task(tid)
            if t["repeat"]:
                raise TaskError(f"#{tid} is a daily task; daily tasks are never started")
            if t["completed_at"]:
                raise TaskError(f"#{tid} is done (reopen it first)")
            if not t["started_at"]:
                raise TaskError(f"#{tid} is not started")
            self.db.execute("UPDATE tasks SET started_at = NULL, percent = 0 WHERE id = ?", (tid,))
        return t, self.task(tid)

    def restore_start(self, tid: int, started_at: str, percent: int) -> sqlite3.Row:
        """Put back a start that unstart_task cleared (used by the dashboard's Undo)."""
        with self._write():
            t = self.task(tid)
            if t["repeat"] or t["completed_at"] or t["started_at"] or t["percent"]:
                raise TaskError(f"#{tid} changed after it was set to not started, so there is nothing to undo")
            self.db.execute("UPDATE tasks SET started_at = ?, percent = ? WHERE id = ?", (started_at, percent, tid))
        return self.task(tid)

    def set_percent(self, tid: int, pct: int) -> sqlite3.Row:
        with self._write():
            t = self.task(tid)
            if t["repeat"]:
                raise TaskError(f"#{tid} is a daily task; it has no percent")
            if not 0 <= pct <= 100:
                raise TaskError("Percent must be between 0 and 100")
            if pct == 100:
                return self.complete_task(tid)
            ts = now()
            self.db.execute(
                "UPDATE tasks SET percent = ?, completed_at = NULL, someday = 0,"
                " started_at = COALESCE(started_at, CASE WHEN ? > 0 THEN ? END) WHERE id = ?",
                (pct, pct, ts, tid),
            )
        return self.task(tid)

    def complete_task(self, tid: int) -> sqlite3.Row:
        with self._write():
            t = self.task(tid)
            ts = now()
            if t["repeat"]:
                self.db.execute(
                    "INSERT OR IGNORE INTO checkins (task_id, day, at) VALUES (?, ?, ?)",
                    (tid, today(), ts),
                )
            else:
                self.db.execute(
                    "UPDATE tasks SET percent = 100, someday = 0, completed_at = COALESCE(completed_at, ?),"
                    " started_at = COALESCE(started_at, ?) WHERE id = ?",
                    (ts, ts, tid),
                )
        return self.task(tid)

    def reopen_task(self, tid: int) -> sqlite3.Row:
        with self._write():
            t = self.task(tid)
            if t["repeat"]:
                cur = self.db.execute("DELETE FROM checkins WHERE task_id = ? AND day = ?", (tid, today()))
                if not cur.rowcount:
                    raise TaskError(f"#{tid} is not checked off today")
            elif not t["completed_at"]:
                raise TaskError(f"#{tid} is not done")
            else:
                # Back to the state from just before it was done, when that was saved. A task
                # finished before stash saved it goes to 75%: it was finished once, so it is mostly done.
                self.db.execute(
                    "UPDATE tasks SET completed_at = NULL,"
                    " percent = CASE WHEN prev_percent IS NOT NULL THEN prev_percent"
                    "   WHEN percent = 100 THEN 75 ELSE percent END,"
                    " started_at = CASE WHEN prev_percent IS NOT NULL THEN prev_started_at ELSE started_at END,"
                    " someday = CASE WHEN prev_percent IS NOT NULL THEN prev_someday ELSE someday END"
                    " WHERE id = ?",
                    (tid,),
                )
        return self.task(tid)

    def restore_task(self, tid: int, percent: int, started_at: str | None, someday: bool) -> sqlite3.Row:
        """Put a done task back exactly as it was before (used by the dashboard's Undo)."""
        if isinstance(percent, bool) or not isinstance(percent, int) or not 0 <= percent <= 99:
            raise TaskError("Percent must be a whole number from 0 to 99 for an open task")
        if started_at is not None:
            example = "2026-11-27 14:05:00"
            if not isinstance(started_at, str) or not started_at:
                raise TaskError(f"The start time must look like {example}")
            try:
                when = parse(started_at)
            except ValueError:
                when = None
            # Exactly this layout, since times are compared as strings (strptime also takes "2026-1-1 0:0:0").
            if when is None or when.strftime(FMT) != started_at or when.year < 2000:
                raise TaskError(f"The start time must look like {example}")
            if when and when > clock():
                raise TaskError("The start time cannot be in the future")
        if percent > 0 and started_at is None:
            raise TaskError("A task with progress must have a start time")
        if not isinstance(someday, bool):
            raise TaskError("someday must be true or false")
        with self._write():
            t = self.task(tid)
            if t["repeat"]:
                raise TaskError(f"#{tid} is a daily task; use reopen to uncheck it")
            if not t["completed_at"]:
                raise TaskError(f"#{tid} is not done, so there is nothing to undo")
            self.db.execute(
                "UPDATE tasks SET completed_at = NULL, percent = ?, started_at = ?, someday = ? WHERE id = ?",
                (percent, started_at, 1 if someday else 0, tid),
            )
        return self.task(tid)

    def edit_task(self, tid: int, title: str) -> sqlite3.Row:
        title = clean_text(title, "Task text", MAX_TITLE)
        with self._write():
            self.task(tid)
            self.db.execute("UPDATE tasks SET title = ? WHERE id = ?", (title, tid))
        return self.task(tid)

    def move_task(self, tid: int, pid: int) -> sqlite3.Row:
        with self._write():
            self.task(tid)
            self.project(pid)
            self.db.execute("UPDATE tasks SET project_id = ? WHERE id = ?", (pid, tid))
        return self.task(tid)

    def toggle_someday(self, tid: int) -> sqlite3.Row:
        with self._write():
            t = self.task(tid)
            # A daily task cannot be parked, but one parked by an older version can come back.
            if t["repeat"] and not t["someday"]:
                raise TaskError(f"#{tid} is a daily task; daily tasks cannot be parked in Someday")
            new = 0 if t["someday"] else 1
            # Parked or unparked while done: that newer choice is what reopen puts back.
            self.db.execute(
                "UPDATE tasks SET someday = ?,"
                " prev_someday = CASE WHEN prev_percent IS NOT NULL THEN ? ELSE prev_someday END WHERE id = ?",
                (new, new, tid),
            )
        return self.task(tid)

    def delete_task(self, tid: int) -> sqlite3.Row:
        with self._write():
            t = self.task(tid)
            self.db.execute("DELETE FROM tasks WHERE id = ?", (tid,))
        return t

    # ---- views ----------------------------------------------------------

    def _checkin_days(self, tid: int, days: int = ACTIVE_DAYS) -> set[str]:
        since = (today_date() - timedelta(days=days - 1)).isoformat()
        rows = self.db.execute(
            "SELECT day FROM checkins WHERE task_id = ? AND day >= ?", (tid, since)
        ).fetchall()
        return {r["day"] for r in rows}

    def task_dict(self, t: sqlite3.Row) -> dict:
        d = dict(t)
        for internal in ("rev", "prev_percent", "prev_started_at", "prev_someday"):
            d.pop(internal, None)  # bookkeeping for Undo and reopen; the page does not need it
        d["someday"] = bool(d["someday"])
        d["daily"] = d.pop("repeat") == "daily"
        if d["daily"]:
            days = self._checkin_days(t["id"])
            d["done_today"] = today() in days
            d["last7"] = len(days)
            d["week"] = [
                (today_date() - timedelta(days=i)).isoformat() in days for i in range(ACTIVE_DAYS - 1, -1, -1)
            ]
        return d

    def tasks(self, pid: int) -> list[dict]:
        rows = self.db.execute(
            "SELECT * FROM tasks WHERE project_id = ?"
            " ORDER BY completed_at IS NOT NULL, started_at IS NULL, percent DESC, created_at",
            (pid,),
        ).fetchall()
        return [self.task_dict(r) for r in rows]

    def summary(self, p: sqlite3.Row, tasks: list[dict] | None = None) -> dict:
        tasks = self.tasks(p["id"]) if tasks is None else tasks
        regular = [t for t in tasks if not t["daily"] and not t["someday"]]
        open_ = [t for t in regular if not t["completed_at"]]
        done = [t for t in regular if t["completed_at"]]
        daily = [t for t in tasks if t["daily"]]
        progress = round(sum(t["percent"] for t in regular) / len(regular)) if regular else None

        stamps = [p["created_at"]]
        for t in tasks:
            stamps += [t["created_at"], t["started_at"], t["completed_at"]]
        last_checkin = self.db.execute(
            "SELECT max(c.at) FROM checkins c JOIN tasks t ON t.id = c.task_id WHERE t.project_id = ?",
            (p["id"],),
        ).fetchone()[0]
        stamps.append(last_checkin)
        last = max(s for s in stamps if s)

        if p["archived_at"]:
            status = "Archived"
        elif not tasks:
            status = "New"
        elif not open_ and done and not daily:
            status = "Done"
        elif (parse(last) or datetime.min) >= clock() - timedelta(days=ACTIVE_DAYS):
            status = "Active"
        else:
            status = "Resting"

        return {
            "id": p["id"],
            "name": p["name"],
            "path": p["path"],
            "kind": "folder" if p["path"] else "area",
            "created_at": p["created_at"],
            "archived_at": p["archived_at"],
            "status": status,
            "open": len(open_),
            "in_progress": sum(1 for t in open_ if t["started_at"]),
            "done": len(done),
            "someday": sum(1 for t in tasks if t["someday"] and not t["completed_at"] and not t["daily"]),
            "daily": len(daily),
            "daily_done_today": sum(1 for t in daily if t["done_today"]),
            "progress": progress,
            "last_activity": last,
        }

    def projects(self, include_archived: bool = False) -> list[dict]:
        rows = self.db.execute("SELECT * FROM projects").fetchall()
        out = [self.summary(r) for r in rows if include_archived or not r["archived_at"]]
        return sort_projects(out)

    def today_list(self) -> list[dict]:
        rows = self.db.execute(
            "SELECT t.*, p.name AS project_name FROM tasks t JOIN projects p ON p.id = t.project_id"
            " WHERE t.repeat = 'daily' AND p.archived_at IS NULL ORDER BY p.name, t.created_at"
        ).fetchall()
        out = []
        for r in rows:
            d = self.task_dict(r)
            d["project_name"] = r["project_name"]
            out.append(d)
        return out

    def wins(self, days: int = 7) -> dict:
        # From midnight days-1 days ago: exactly `days` calendar dates, today included.
        since = (today_date() - timedelta(days=days - 1)).isoformat() + " 00:00:00"
        done = self.db.execute(
            "SELECT t.*, p.name AS project_name FROM tasks t JOIN projects p ON p.id = t.project_id"
            " WHERE t.completed_at >= ? ORDER BY t.completed_at DESC",
            (since,),
        ).fetchall()
        checkins = self.db.execute(
            "SELECT count(*) FROM checkins WHERE at >= ?", (since,)
        ).fetchone()[0]
        active_days = self.db.execute(
            "SELECT count(DISTINCT d) FROM ("
            " SELECT substr(completed_at, 1, 10) AS d FROM tasks WHERE completed_at >= ?"
            " UNION SELECT day FROM checkins WHERE at >= ?"
            " UNION SELECT substr(started_at, 1, 10) FROM tasks WHERE started_at >= ?)",
            (since, since, since),
        ).fetchone()[0]
        items = []
        for r in done:
            d = dict(r)
            items.append({"id": d["id"], "title": d["title"], "project_name": d["project_name"],
                          "completed_at": d["completed_at"]})
        return {"days": days, "tasks": items, "checkins": checkins, "active_days": active_days}

    def state(self) -> dict:
        rows = self.db.execute("SELECT * FROM projects").fetchall()
        projects = []
        for r in rows:
            tasks = self.tasks(r["id"])
            s = self.summary(r, tasks)
            s["tasks"] = tasks
            projects.append(s)
        sort_projects(projects)
        return {
            "now": now(),
            "today": today(),
            "projects": projects,
            "daily": self.today_list(),
            "wins": self.wins(7),
            "db_path": str(self.path),
        }
