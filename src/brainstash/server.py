# SPDX-License-Identifier: GPL-3.0-or-later
"""Local web dashboard: serves one page plus a small JSON API on 127.0.0.1."""

from __future__ import annotations

import json
import os
import platform
import sqlite3
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources

from . import __version__
from .db import Store, TaskError, default_db_path, now

PAGE = resources.files(__package__).joinpath("dashboard.html")

# stash ui sets this when it starts the server, so running the module by hand is refused.
LAUNCH_ENV = "BRAINSTASH_SERVER_LAUNCH"
STARTED_AT: str | None = None
MAX_BODY = 64 * 1024


class BadRequest(Exception):
    """The request itself is malformed; answered with 400."""


def num(a: dict, key: str) -> int:
    v = a.get(key)
    if isinstance(v, bool) or not isinstance(v, int) or not 0 <= v < 2**63:
        raise BadRequest(f'"{key}" must be a whole number')
    return v


def flag(a: dict, key: str) -> bool:
    v = a.get(key, False)
    if not isinstance(v, bool):
        raise BadRequest(f'"{key}" must be true or false')
    return v


def text(a: dict, key: str) -> str:
    v = a.get(key, "")
    if not isinstance(v, str):
        raise BadRequest(f'"{key}" must be a string')
    return v


TASK_OPS = {"start", "unstart", "undo_unstart", "percent", "done", "reopen", "restore", "edit", "delete", "someday", "move"}

# What each task looked like in the database just before the dashboard marked it done, so
# Undo restores that, not the page's copy, which can be a few seconds behind the terminal.
# Kept in memory only: after a restart, Undo falls back to the values the page sends.
UNDO: dict[int, dict] = {}
UNDO_LOCK = threading.Lock()
UNDO_LIMIT = 500
PROJECT_OPS = {"add", "rename_project", "archive_project", "create_area"}

# Ids of adds already saved, with when. The page sends the same id again when it retries an
# add whose reply never arrived, so a dropped connection cannot add a task or area twice.
# An id counts for ADDED_TTL seconds and only for the same op. In memory only, like UNDO:
# a retry that comes after a dashboard restart is not recognized.
ADDED: dict[str, float] = {}
ADDED_LOCK = threading.Lock()  # held across the check and the add, so two retries cannot both add
ADDED_LIMIT = 500
ADDED_TTL = 15 * 60


def add_once(a: dict, add) -> None:
    rid = a.get("request_id")
    if rid is None:
        return add()
    if not isinstance(rid, str) or not 0 < len(rid) <= 100:
        raise BadRequest('"request_id" must be a string of 1 to 100 characters')
    key = f"{a.get('op')}:{rid}"
    with ADDED_LOCK:
        now_s = time.monotonic()
        while ADDED and (len(ADDED) > ADDED_LIMIT or now_s - next(iter(ADDED.values())) > ADDED_TTL):
            ADDED.pop(next(iter(ADDED)))  # oldest first: ids go in in time order
        if key in ADDED:
            return  # saved already; the reply to the first try was lost
        add()
        ADDED[key] = now_s


def same_task(t, saved: dict) -> bool:
    """Whether a task is unchanged since the record was saved. The creation time catches a
    task that was deleted and whose number went to a new task (task numbers can be reused)."""
    return t["rev"] == saved["rev"] and t["created_at"] == saved["created_at"]


def mark_done(store: Store, tid: int) -> None:
    """Mark a task done, remembering its state from the same database transaction."""
    with store._write():
        t = store.task(tid)
        store.complete_task(tid)
        after = store.task(tid)
    if t["repeat"] or t["completed_at"]:
        return  # a daily check-in, or already done: there is no earlier state to undo to
    with UNDO_LOCK:
        UNDO.pop(tid, None)  # re-insert, so the newest record is the last one evicted
        UNDO[tid] = {"percent": t["percent"], "started_at": t["started_at"], "someday": bool(t["someday"]),
                     "rev": after["rev"], "created_at": t["created_at"]}
        while len(UNDO) > UNDO_LIMIT:
            UNDO.pop(next(iter(UNDO)))


# The start time and percent each task had before the dashboard set it back to not started,
# so its Undo can put the exact time back. In memory only, like UNDO.
UNSTARTED: dict[int, dict] = {}


def mark_unstarted(store: Store, tid: int) -> None:
    with store._write():  # read the counter in the same transaction as the change
        before, after = store.unstart_task(tid)
    with UNDO_LOCK:
        UNSTARTED.pop(tid, None)
        UNSTARTED[tid] = {"started_at": before["started_at"], "percent": before["percent"],
                          "rev": after["rev"], "created_at": before["created_at"]}
        while len(UNSTARTED) > UNDO_LIMIT:
            UNSTARTED.pop(next(iter(UNSTARTED)))


def undo_unstart(store: Store, tid: int) -> None:
    with UNDO_LOCK:
        saved = UNSTARTED.pop(tid, None)
    if not saved:
        raise TaskError(f"Nothing to undo for #{tid}")
    # Check and restore in one transaction. The change counter catches any change since,
    # even a start and unstart again from the terminal that leave the task looking the same.
    with store._write():
        if not same_task(store.task(tid), saved):
            raise TaskError(f"#{tid} changed after it was set to not started, so there is nothing to undo")
        store.restore_start(tid, saved["started_at"], saved["percent"])


def undo_done(store: Store, tid: int, a: dict) -> None:
    """Undo a done: from the server's own record when it has one, else from the page's values."""
    with UNDO_LOCK:
        saved = UNDO.get(tid)
    if saved:
        with UNDO_LOCK:
            UNDO.pop(tid, None)
        # Check and restore in one transaction, so a terminal change cannot slip in between.
        # The change counter catches any change since, even within the same second.
        with store._write():
            t = store.task(tid)
            if not same_task(t, saved):
                # Reopened or finished again since (from the terminal, say): that newer change stands.
                raise TaskError(f"#{tid} changed after it was marked done, so there is nothing to undo")
            store.restore_task(tid, saved["percent"], saved["started_at"], saved["someday"])
        return
    started = a.get("started_at")
    if started is not None and not isinstance(started, str):
        raise BadRequest('"started_at" must be a string or null')
    store.restore_task(tid, num(a, "value"), started, flag(a, "someday"))


def do_action(store: Store, a: dict) -> None:
    op = a.get("op")
    if op not in TASK_OPS | PROJECT_OPS:
        raise BadRequest(f"Unknown action {op!r}")
    tid = num(a, "id") if op in TASK_OPS else 0
    if op == "add":
        project_id, title, daily = num(a, "project_id"), text(a, "title"), flag(a, "daily")
        add_once(a, lambda: store.add_task(project_id, title, daily))
    elif op == "start":
        store.start_task(tid)
    elif op == "unstart":
        mark_unstarted(store, tid)
    elif op == "undo_unstart":
        undo_unstart(store, tid)
    elif op == "percent":
        store.set_percent(tid, num(a, "value"))
    elif op == "done":
        mark_done(store, tid)
    elif op == "reopen":
        store.reopen_task(tid)
    elif op == "restore":
        undo_done(store, tid, a)
    elif op == "edit":
        store.edit_task(tid, text(a, "title"))
    elif op == "delete":
        store.delete_task(tid)
    elif op == "someday":
        store.toggle_someday(tid)
    elif op == "move":
        store.move_task(tid, num(a, "project_id"))
    elif op == "rename_project":
        store.rename_project(num(a, "project_id"), text(a, "name"))
    elif op == "archive_project":
        store.set_archived(num(a, "project_id"), flag(a, "archived"))
    elif op == "create_area":
        name = text(a, "name")
        add_once(a, lambda: store.create_project(name))
    else:
        raise BadRequest(f"Unknown action {op!r}")


class Handler(BaseHTTPRequestHandler):
    server_version = "brainstash"
    timeout = 10  # a client that stops sending mid-request frees its thread after this many seconds

    def log_message(self, fmt, *args):  # keep the background log quiet
        pass

    def _send(self, code: int, body: bytes, ctype: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        # No other site may show this page in a frame (blocks clickjacking of Done or Delete).
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Content-Security-Policy", "frame-ancestors 'none'")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, code: int, data: dict) -> None:
        self._send(code, json.dumps(data).encode(), "application/json")

    def send_error(self, code, message=None, explain=None):
        # Unsupported methods and malformed requests get JSON too, never an HTML page.
        self.close_connection = True
        try:
            self._json(code, {"error": message or self.responses.get(code, ("error",))[0]})
        except OSError:
            pass

    def _with_store(self, fn) -> None:
        """Run fn(store) and answer with its state; every failure becomes a JSON error."""
        try:
            store = Store()
        except (sqlite3.Error, OSError, TaskError) as e:
            return self._json(500, {"error": f"cannot open the data file: {e}"})
        try:
            fn(store)
            return self._json(200, store.state())
        except (TaskError, BadRequest) as e:
            return self._json(400, {"error": str(e)})
        except sqlite3.Error as e:
            return self._json(500, {"error": f"database error: {e}"})
        except Exception as e:  # noqa: BLE001 - answer instead of dropping the connection
            print(f"brainstash: {type(e).__name__}: {e}", file=sys.stderr)
            return self._json(500, {"error": "internal error"})
        finally:
            store.close()

    def _host_ok(self) -> bool:
        host = (self.headers.get("Host") or "").split(":")[0]
        return host in ("127.0.0.1", "localhost")

    def do_GET(self):
        if not self._host_ok():
            return self._json(403, {"error": "forbidden"})
        path = self.path.split("?")[0]
        if path in ("/", "/index.html"):
            # The header shows the version of this running server, which can lag behind an upgrade.
            page = PAGE.read_bytes().replace(b"__BRAINSTASH_VERSION__", __version__.encode())
            return self._send(200, page, "text/html; charset=utf-8")
        if path == "/api/ping":
            return self._json(200, {
                "app": "brainstash",
                "version": __version__,
                "pid": os.getpid(),
                "port": self.server.server_address[1],
                "started_at": STARTED_AT,
                "db": str(default_db_path()),
                "python": platform.python_version(),
                "python_path": sys.executable,
            })
        if path == "/api/state":
            return self._with_store(lambda store: None)
        self._json(404, {"error": "not found"})

    def do_POST(self):
        # The custom header blocks cross-site form posts from other pages.
        if not self._host_ok() or self.headers.get("X-Brainstash") != "1":
            return self._json(403, {"error": "forbidden"})
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return self.send_error(400, "bad Content-Length")
        if length < 0:
            return self.send_error(400, "bad Content-Length")
        if length > MAX_BODY:
            return self.send_error(413, f"request body is over {MAX_BODY} bytes")
        try:
            body = json.loads(self.rfile.read(length) or b"{}")
        except (ValueError, RecursionError):
            return self.send_error(400, "bad JSON")
        except TimeoutError:
            return self.send_error(408, "request body did not arrive")
        if not isinstance(body, dict):
            return self.send_error(400, "expected a JSON object")
        path = self.path.split("?")[0]
        if path == "/api/shutdown":
            self._json(200, {"ok": True})
            threading.Thread(target=self.server.shutdown, daemon=True).start()
            return
        if path != "/api/action":
            return self._json(404, {"error": "not found"})
        return self._with_store(lambda store: do_action(store, body))


def bind(port: int) -> ThreadingHTTPServer:
    """Claim the port, or exit with a one-line message if it is taken."""
    try:
        return ThreadingHTTPServer(("127.0.0.1", port), Handler)
    except OSError as e:
        raise SystemExit(f"brainstash: cannot listen on 127.0.0.1:{port}: {e.strerror or e}") from None


def serve(port: int, httpd: ThreadingHTTPServer | None = None) -> None:
    global STARTED_AT
    httpd = httpd or bind(port)
    STARTED_AT = now()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()


def main(argv: list[str] | None = None) -> int:
    """Entry point used only by `stash ui`, which starts this in the background."""
    from .cli import Painter, color_enabled, pre_color

    argv = sys.argv[1:] if argv is None else argv
    mode = pre_color(argv)
    err = Painter(color_enabled(mode if mode in ("auto", "always", "never") else "auto", sys.stderr))

    def fail(text: str) -> int:
        print(err("error: ", "red", "bold") + err(text, "red"), file=sys.stderr)
        return 2

    if os.environ.get(LAUNCH_ENV) != "1":
        print(
            err("error: ", "red", "bold")
            + err("this is the background dashboard server and is not meant to be run directly.", "red")
            + "\n  Start the dashboard with:  " + err("stash ui", "green")
            + "\n  Check whether it is running:  " + err("stash ui --status", "green")
            + "\n  Stop it:  " + err("stash ui --stop", "green"),
            file=sys.stderr,
        )
        return 2
    from .cli import DEFAULT_PORT

    try:
        port = int(argv[argv.index("--port") + 1]) if "--port" in argv else DEFAULT_PORT
        if not 0 < port < 65536:
            raise ValueError
    except (IndexError, ValueError):
        return fail("--port needs a number from 1 to 65535")
    try:
        serve(port)
    except SystemExit as e:  # bind() exits with a message when the port is taken
        return fail(str(e).removeprefix("brainstash: "))
    return 0


if __name__ == "__main__":
    sys.exit(main())
