# SPDX-License-Identifier: GPL-3.0-or-later
"""The `stash` command (alias `t`): quick task capture and review from the terminal."""

from __future__ import annotations

import json
import os
import platform
import shutil
import sqlite3
import subprocess
import sys
import http.client
import time
import traceback
import urllib.parse
import urllib.request
import webbrowser
from datetime import datetime
from pathlib import Path

from . import __version__ as VERSION
from .db import MAX_NAME, MAX_TITLE, SCHEMA_VERSION, Store, TaskError, clean_text, default_db_path, name_key, parse

DEFAULT_PORT = 8765
INBOX = "Inbox"
MAX_ID = 2**63 - 1  # largest integer SQLite stores
MAX_WINS_DAYS = 3650


# ---- color ---------------------------------------------------------------

class Painter:
    CODES = {
        "bold": "1", "dim": "2", "red": "31", "green": "32", "yellow": "33", "blue": "34",
        "magenta": "35", "cyan": "36", "gray": "90",
    }

    def __init__(self, enabled: bool):
        self.on = enabled

    def __call__(self, text: str, *styles: str) -> str:
        if not self.on or not styles:
            return text
        codes = ";".join(self.CODES.get(s, s) for s in styles)
        return f"\033[{codes}m{text}\033[0m"

    def bar(self, pct: int | None, width: int = 10) -> str:
        if pct is None:
            return " " * (width + (0 if self.on else 2))
        filled = round(pct / 100 * width)
        if self.on:
            color = "48;5;71" if pct < 100 else "48;5;72"
            return f"\033[{color}m{' ' * filled}\033[48;5;238m{' ' * (width - filled)}\033[0m"
        return "[" + "#" * filled + "-" * (width - filled) + "]"


def color_enabled(mode: str, stream) -> bool:
    if mode == "always":
        return True
    if mode == "never":
        return False
    if os.environ.get("NO_COLOR"):
        return False
    force = os.environ.get("FORCE_COLOR")
    if force is not None and force != "":
        return force.lower() not in ("0", "false", "no")
    return stream is not None and stream.isatty()  # None when the stream was closed (`>&-`)


out = Painter(False)
err = Painter(False)


def setup_color(mode: str) -> None:
    global out, err
    out = Painter(color_enabled(mode, sys.stdout))
    err = Painter(color_enabled(mode, sys.stderr))


def say(text: str = "") -> None:
    print(text)


def ok(text: str) -> None:
    print(out(text, "green"))


def warn(text: str) -> None:
    print(err("warning: ", "yellow", "bold") + err(text, "yellow"), file=sys.stderr)


def fail(text: str, code: int = 1) -> int:
    print(err("error: ", "red", "bold") + err(text, "red"), file=sys.stderr)
    return code


STATUS_STYLE = {
    "Active": ("green", "bold"), "New": ("cyan",), "Resting": ("magenta",),
    "Done": ("blue",), "Archived": ("gray",),
}


# ---- formatting ------------------------------------------------------------

def ago(ts: str | None) -> str:
    if not ts:
        return ""
    secs = (datetime.now() - parse(ts)).total_seconds()
    if secs < 60:
        return "just now"
    mins = secs / 60
    if mins < 60:
        return f"{int(mins)}m ago"
    hours = mins / 60
    if hours < 24:
        return f"{int(hours)}h ago"
    days = hours / 24
    if days < 14:
        return f"{int(days)}d ago"
    if days < 60:
        return f"{int(days // 7)}w ago"
    if days < 365:
        return f"{int(days // 30)}mo ago"
    return f"{days / 365:.1f}y ago"


def span(a: str, b: str) -> str:
    secs = (parse(b) - parse(a)).total_seconds()
    if secs < 3600:
        return f"{max(1, int(secs // 60))}m"
    if secs < 86400:
        return f"{int(secs // 3600)}h"
    return f"{int(secs // 86400)}d"


def plural(n: int, word: str) -> str:
    return word if n == 1 else word + "s"


def short_path(p: str | None) -> str:
    if not p:
        return "area (no folder)"
    home = str(Path.home())
    return "~" + p[len(home):] if p == home or p.startswith(home + "/") else p


def clip(text: str, width: int) -> str:
    return text if len(text) <= width else text[: max(1, width - 3)] + "..."


def term_width() -> int:
    return shutil.get_terminal_size((100, 24)).columns


def status_label(s: str) -> str:
    return out(s, *STATUS_STYLE.get(s, ()))


def pct_text(t: dict) -> str:
    return f"{t['percent']:>3}%"


def title_width(tasks: list[dict], width: int) -> int:
    return min(max((len(t['title']) for t in tasks), default=10), max(16, width - 58))


def task_line(t: dict, idw: int, width: int, tw: int = 0) -> str:
    tw = tw or title_width([t], width)
    tid = out(f"#{t['id']:<{idw}}", "gray")
    if t["daily"]:
        box = out("[x]", "green", "bold") if t["done_today"] else out("[ ]", "dim")
        week = "".join(out("*", "green") if d else out(".", "gray") for d in t["week"])
        meta = f"{week} {t['last7']}/7 days"
        title = f"{clip(t['title'], tw):<{tw}}"
        title = out(title, "dim") if t["done_today"] else title
        return f"  {tid}  {box} {title}  {meta}"
    if t["completed_at"]:
        took = span(t["started_at"] or t["created_at"], t["completed_at"])
        meta = f"done {ago(t['completed_at'])}, took {took}"
        title = f"{clip(t['title'], tw):<{tw}}"
        label = out(f"{'done':<{(10 if out.on else 12) + 5}}", "blue")
        return f"  {tid}  {label} {out(title, 'dim')}  {out(meta, 'gray')}"
    parts = []
    if t["started_at"]:
        parts.append(f"started {ago(t['started_at'])}")
    parts.append(f"logged {ago(t['created_at'])}")
    meta = ", ".join(parts)
    title = f"{clip(t['title'], tw):<{tw}}"
    if t["someday"]:
        title = out(title, "dim") + out(" someday", "magenta")
    elif t["started_at"]:
        title = out(title, "bold")
    pct = out(pct_text(t), "green" if t["percent"] else "gray")
    return f"  {tid}  {out.bar(t['percent'])} {pct}  {title}  {out(meta, 'gray')}"


def project_header(s: dict) -> str:
    bits = [out(s["name"], "bold", "cyan"), status_label(s["status"])]
    counts = f"{s['open']} open"
    if s["in_progress"]:
        counts += f", {s['in_progress']} in progress"
    bits.append(counts)
    if s["daily"]:
        bits.append(f"daily {s['daily_done_today']}/{s['daily']} today")
    line = "  " + "  ".join(bits)
    if s["progress"] is not None:
        line += f"  {out.bar(s['progress'])} {s['progress']}%"
    return line + "\n  " + out(short_path(s["path"]), "gray")


# ---- context -----------------------------------------------------------------

def git_root(cwd: Path) -> Path | None:
    try:
        r = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"], cwd=cwd, capture_output=True, timeout=3
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    # Raw bytes, decoded like file names, so a path that is not valid text cannot crash here.
    root = os.fsdecode(r.stdout).strip()
    return Path(root) if r.returncode == 0 and root else None


def is_text(path: Path) -> bool:
    """False for a path whose name has bytes that are not valid UTF-8 (they cannot be stored)."""
    try:
        str(path).encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def project_root(cwd: Path) -> Path | None:
    """The folder that becomes the project: the git root, else the folder itself.

    A git repo at the home folder (or /), such as a dotfiles repo, does not swallow
    every folder under it; those fall back to the folder itself. Home and / are never
    projects, and neither is a folder whose path is not valid text.
    """
    home = Path.home().resolve()
    root = git_root(cwd)
    if root is None or root in (home, Path("/")):
        root = cwd
    if root in (home, Path("/")) or not is_text(root):
        return None
    return root


def folder_key(store: Store) -> tuple[str | None, bool]:
    """Return (folder path, already registered) for the current directory.

    A registered ancestor folder wins, then project_root().
    """
    cwd = Path.cwd().resolve()
    home = Path.home().resolve()
    for p in [cwd, *cwd.parents]:
        if p == home or p == Path("/"):
            break
        if is_text(p) and store.project_by_path(str(p)):
            return str(p), True
    root = project_root(cwd)
    return (str(root), False) if root else (None, False)


def resolve_project(store: Store, name: str | None, create: bool, exact: bool = False):
    """Pick the project from -p NAME or the current folder. Returns a Row or None.

    exact=True makes -p NAME an exact name, for commands that change the project itself.
    """
    if name:
        row = store.project_by_name(name, exact=exact)
        if row:
            return row
        if not create:
            raise TaskError(f'No project or area named "{name}" (see: stash projects)')
        row, created = store.area(name)
        if created:
            warn(f'created new area "{row["name"]}"')
        return row
    path, known = folder_key(store)
    if path:
        if known or create:
            return store.project_for_folder(path)
        return None
    if create:
        return store.area(INBOX)[0]
    return None


def is_number(text: str) -> bool:
    """Plain ASCII digits only; str.isdigit() also accepts characters like superscripts."""
    return text.isascii() and text.isdigit()


def parse_id(text: str) -> int:
    t = text[1:] if text.startswith("#") else text
    if not is_number(t):
        raise TaskError(f'"{text}" is not a task number')
    digits = t.lstrip("0") or "0"  # leading zeros do not count toward the length
    if len(digits) > len(str(MAX_ID)):
        raise TaskError(f"No task #{digits[:20]}..." if len(digits) > 20 else f"No task #{digits}")
    n = int(digits)
    if n > MAX_ID:
        raise TaskError(f"No task #{t}")
    return n


def edit_distance(a: str, b: str) -> int:
    """Edits to turn a into b, counting a swap of two neighboring letters as one edit."""
    d = [[i + j if i * j == 0 else 0 for j in range(len(b) + 1)] for i in range(len(a) + 1)]
    for i in range(1, len(a) + 1):
        for j in range(1, len(b) + 1):
            cost = 0 if a[i - 1] == b[j - 1] else 1
            d[i][j] = min(d[i - 1][j] + 1, d[i][j - 1] + 1, d[i - 1][j - 1] + cost)
            if i > 1 and j > 1 and a[i - 1] == b[j - 2] and a[i - 2] == b[j - 1]:
                d[i][j] = min(d[i][j], d[i - 2][j - 2] + 1)
    return d[len(a)][len(b)]


def looks_like(key: str, target: str) -> bool:
    """True if key is target, a typo of it, or a clear start of it (all casefolded)."""
    if key == target:
        return True
    if target.startswith(key) and len(key) >= 0.4 * len(target):
        return True
    return edit_distance(key, target) <= (1 if len(key) <= 4 else 2)


def near_matches(store: Store, word: str, skip_id: int | None = None) -> list[str]:
    """Project names that `word` looks like a typo or a shortened form of.

    `word` is compared with the whole name and with each word in it, so a typo of the
    first word of "Home and garden", or the word "project" for "Side project", counts.
    Words under three letters never match (too many false alarms), and neither do exact
    whole-name matches or the project skip_id.
    """
    key = name_key(word)
    if not 3 <= len(key) <= MAX_NAME:  # too short to judge, or too long to be any project's name
        return []
    hits = []
    for r in store.db.execute("SELECT id, name, name_key FROM projects ORDER BY name").fetchall():
        k = r["name_key"]
        if k == key or r["id"] == skip_id:
            continue
        parts = [w for w in k.replace("-", " ").replace("_", " ").split() if len(w) >= 3]
        if looks_like(key, k) or any(looks_like(key, w) for w in parts):
            hits.append(r["name"])
    return hits


def each_id(args: list[str], action) -> int:
    """Run action(id) for every id, keep going past failures, and report them all at the end."""
    errors = []
    for a in args:
        try:
            action(parse_id(a))
        except TaskError as e:
            errors.append(str(e))
    for e in errors:
        fail(e)
    if errors and len(args) > 1:
        fail(f"{len(errors)} of {len(args)} {plural(len(args), 'task')} failed")
    return 1 if errors else 0


# ---- commands ----------------------------------------------------------------

def show_project(store: Store, p, show_all: bool) -> None:
    tasks = store.tasks(p["id"])
    s = store.summary(p, tasks)
    width = term_width()
    say()
    say(project_header(s))
    say()
    regular = [t for t in tasks if not t["daily"]]
    open_ = [t for t in regular if not t["completed_at"] and (show_all or not t["someday"])]
    done = [t for t in regular if t["completed_at"]]
    daily = [t for t in tasks if t["daily"]]
    idw = max((len(str(t["id"])) for t in tasks), default=1)
    tw = title_width(tasks, width)
    if not tasks:
        say(out('  Nothing here yet. Add the first one:  stash add "what needs doing"', "gray"))
    if open_:
        for t in open_:
            say(task_line(t, idw, width, tw))
    elif regular and not done:
        pass
    elif regular:
        say(out("  All caught up. Nice work.", "green"))
    if daily:
        say()
        say("  " + out("Daily", "bold") + out(f"  {sum(t['done_today'] for t in daily)} of {len(daily)} today", "gray"))
        for t in daily:
            say(task_line(t, idw, width, tw))
    if show_all and done:
        say()
        say("  " + out("Done", "bold"))
        for t in sorted(done, key=lambda t: t["completed_at"], reverse=True):
            say(task_line(t, idw, width, tw))
    hidden = []
    if not show_all and s["someday"]:
        hidden.append(f"{s['someday']} someday")
    if not show_all and done:
        hidden.append(f"{len(done)} done")
    if hidden:
        say()
        say(out(f"  Hidden: {', '.join(hidden)}  (stash -a shows them)", "gray"))
    say()


def show_projects(store: Store, include_archived: bool) -> None:
    items = store.projects(include_archived)
    say()
    if not items:
        say(out('  No projects yet. cd into a project folder and run:  stash add "first task"', "gray"))
        say()
        return
    namew = max(12, max(len(s["name"]) for s in items))
    namew = min(namew, 28)
    pw = 15 if out.on else 17
    say(out(f"  {'PROJECT':<{namew}}  {'STATUS':<8}  {'OPEN':>4}  {'PROGRESS':<{pw}}  LAST ACTIVE", "bold"))
    for s in items:
        name = clip(s["name"], namew)
        name = out(f"{name:<{namew}}", "cyan" if s["kind"] == "folder" else "magenta")
        status = status_label(f"{s['status']:<8}")
        opn = f"{s['open']:>4}" if s["open"] or s["done"] else f"{'-':>4}"
        if s["progress"] is not None:
            prog = f"{out.bar(s['progress'])} {s['progress']:>3}%"
        elif s["daily"]:
            prog = f"{'daily ' + str(s['daily_done_today']) + '/' + str(s['daily']):<{pw}}"
        else:
            prog = " " * pw
        say(f"  {name}  {status}  {opn}  {prog}  {out(ago(s['last_activity']), 'gray')}")
    say()
    say(out("  cyan = folder project, magenta = area", "gray"))
    say()


def show_today(store: Store) -> None:
    items = store.today_list()
    say()
    if not items:
        say(out('  No daily tasks yet. Add one:  stash add -p self-care --daily "Take meds"', "gray"))
        say()
        return
    done = sum(t["done_today"] for t in items)
    say("  " + out("Today", "bold") + out(f"  {done} of {len(items)} done", "gray"))
    idw = max(len(str(t["id"])) for t in items)
    current = None
    for t in items:
        if t["project_name"] != current:
            current = t["project_name"]
            say()
            say("  " + out(current, "magenta", "bold"))
        say(task_line(t, idw, term_width(), title_width(items, term_width())))
    say()
    if done == len(items):
        ok("  Everything for today is checked off.")
        say()


def show_wins(store: Store, days: int) -> None:
    w = store.wins(days)
    say()
    say("  " + out(f"Last {days} days", "bold"))
    say(
        f"  {out(str(len(w['tasks'])), 'green', 'bold')} {plural(len(w['tasks']), 'task')} done, "
        f"{out(str(w['checkins']), 'green', 'bold')} daily {plural(w['checkins'], 'check-in')}, "
        f"active on {out(str(w['active_days']), 'green', 'bold')} of {days} days"
    )
    if w["tasks"]:
        say()
        for t in w["tasks"]:
            say(f"  {out('+', 'green')} {t['title']}  {out(t['project_name'] + ', ' + ago(t['completed_at']), 'gray')}")
    say()


def show_task(store: Store, tid: int) -> None:
    t = store.task_dict(store.task(tid))
    p = store.project(t["project_id"])
    say()
    say(f"  {out('#' + str(t['id']), 'gray')}  {out(t['title'], 'bold')}")
    say(f"  {'project':<10} {p['name']}")
    if t["daily"]:
        say(f"  {'type':<10} daily, {t['last7']}/7 days, {'done' if t['done_today'] else 'not done'} today")
    else:
        say(f"  {'percent':<10} {out.bar(t['percent'])} {t['percent']}%")
    say(f"  {'logged':<10} {t['created_at']}  {out(ago(t['created_at']), 'gray')}")
    if t["started_at"]:
        say(f"  {'started':<10} {t['started_at']}  {out(ago(t['started_at']), 'gray')}")
    if t["completed_at"]:
        say(f"  {'done':<10} {t['completed_at']}  {out(ago(t['completed_at']), 'gray')}")
    if t["someday"]:
        say(f"  {'someday':<10} yes")
    say()


def context_text(store: Store) -> tuple[str, str]:
    """Plain-text summary of this folder's tasks plus a one-line headline.

    Both are empty when the folder is not a project and no daily tasks are pending.
    """
    lines: list[str] = []
    headline: list[str] = []
    path, known = folder_key(store)
    p = store.project_by_path(path) if path and known else None
    if p and not p["archived_at"]:
        tasks = store.tasks(p["id"])
        s = store.summary(p, tasks)
        open_ = [t for t in tasks if not t["daily"] and not t["completed_at"] and not t["someday"]]
        lines.append(f'Project "{s["name"]}" ({short_path(s["path"])}): {s["status"]}, '
                     f'{s["open"]} open, {s["in_progress"]} in progress, {s["done"]} done.')
        for t in open_:
            state = f"started {ago(t['started_at'])}, {t['percent']}%" if t["started_at"] else "not started"
            lines.append(f"  #{t['id']} {t['title']} ({state}, logged {ago(t['created_at'])})")
        if s["someday"]:
            lines.append(f"  plus {s['someday']} parked in Someday")
        if open_:
            hl = f"{s['name']}: {s['open']} open"
            if s["in_progress"]:
                hl += f", {s['in_progress']} in progress"
            headline.append(hl)
    pending = [t for t in store.today_list() if not t["done_today"]]
    if pending:
        lines.append("Daily items not done yet today: " + ", ".join(f"#{t['id']} {t['title']}" for t in pending))
        headline.append(f"{len(pending)} daily {plural(len(pending), 'item')} left today")
    if lines:
        lines.append("Commands: stash add TEXT | stash start ID | stash ID PERCENT | stash done ID | stash someday ID")
    return "\n".join(lines), "; ".join(headline)


def cmd_context(store: Store, as_hook: bool) -> int:
    text, headline = context_text(store)
    if not text:
        return 0
    if not as_hook:
        print(text)
        return 0
    data: dict = {"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": "Open tasks (from stash):\n" + text}}
    if headline:
        data["systemMessage"] = f"Tasks | {headline}  (run stash to see them)"
    print(json.dumps(data))
    return 0


# ---- dashboard ---------------------------------------------------------------

def server_info(port: int) -> dict | None:
    """Details from a running dashboard on this port, or None if there is none."""
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/ping", timeout=0.5) as r:
            data = json.load(r)
    except (OSError, ValueError, http.client.HTTPException):
        return None
    return data if isinstance(data, dict) and data.get("app") == "brainstash" else None


def port_busy(port: int) -> bool:
    """True if something (anything) is listening on this port."""
    import socket
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.5):
            return True
    except OSError:
        return False


def ping(port: int) -> bool:
    return server_info(port) is not None


def port_flag(port: int) -> str:
    """" --port N" when N is not the default, so a printed hint acts on the same dashboard."""
    return "" if port == DEFAULT_PORT else f" --port {port}"


ROW_WIDTH = len("Dashboard log ")


def row(label: str, value) -> None:
    say(f"  {out(f'{label:<{ROW_WIDTH}}', 'gray')}{value}")


def python_text(version: str | None, path: str | None) -> str | None:
    if not version:
        return None
    return f"{version}  {out('(' + short_path(path) + ')', 'gray')}" if path else version


def dashboard_report(port: int) -> bool:
    """Print what is known about the dashboard on this port. True if one is running."""
    info = server_info(port)
    if not info:
        if port_busy(port):
            say(out(f"Port {port} is in use by another program, not a dashboard.", "yellow")
                + out("  Pick another port with: stash ui --port N", "gray"))
        else:
            say(out(f"No dashboard is running on port {port}.", "yellow")
                + out(f"  Start it with: stash ui{port_flag(port)}", "gray"))
        return False
    ok(f"Dashboard is running at http://127.0.0.1:{port}/")
    for label, val in (
        ("Process id", info.get("pid")),
        ("Started", info.get("started_at")),
        ("Version", info.get("version")),
        # Older dashboards do not report their Python, so the row is left out for them.
        ("Python", python_text(info.get("python"), info.get("python_path"))),
        ("Data file", short_path(info["db"]) if info.get("db") else None),
    ):
        if val is not None:
            row(label, val)
    row("Stop it with:", f"stash ui --stop{port_flag(port)}")
    if info.get("version") != VERSION:
        warn(f"this dashboard runs {info.get('version') or 'an unknown version'} but stash is {VERSION}; "
             f"run: stash ui{port_flag(port)}  (it restarts the dashboard on the new version)")
    return True


def ui_status(port: int) -> int:
    say()
    return 0 if dashboard_report(port) else 1


def install_source() -> str:
    """How this copy of stash was installed, from the package's install record."""
    import importlib.metadata
    try:
        raw = importlib.metadata.distribution("brainstash").read_text("direct_url.json")
    except importlib.metadata.PackageNotFoundError:
        return "not installed as a package (running from a source folder)"
    if not raw:
        return "from a package index"
    try:
        data = json.loads(raw)
    except ValueError:
        data = None
    # Read defensively: status must never fail because of an odd install record.
    url = data.get("url") if isinstance(data, dict) else None
    if not isinstance(url, str) or not url:
        return "unknown (unreadable install record)"
    dir_info = data.get("dir_info") if isinstance(data.get("dir_info"), dict) else {}
    vcs = data.get("vcs_info") if isinstance(data.get("vcs_info"), dict) else {}
    if url.startswith("file://"):
        where = short_path(urllib.parse.unquote(urllib.parse.urlparse(url).path))
        if dir_info.get("editable") is True:
            return f"editable, from {where} (edits take effect right away)"
        return f"from {where}"
    commit = vcs.get("commit_id")
    if isinstance(commit, str) and commit:
        ref = vcs.get("requested_revision")
        if isinstance(ref, str) and ref and not commit.startswith(ref):
            # A branch or tag name: it moves, so it is a tracked ref, not a pin.
            return f"from {url} at commit {commit[:7]} (tracking {ref})"
        pinned = f", pinned to {ref}" if isinstance(ref, str) and ref else ""
        return f"from {url} at commit {commit[:7]}{pinned}"
    return f"from {url}"


def data_summary(path: Path) -> str:
    """Counts from the data file, opened read-only so status never creates or changes it."""
    if not path.exists():
        return "not created yet; the first stash add creates it"
    try:
        con = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=2)
        try:
            projects = con.execute("SELECT count(*) FROM projects WHERE archived_at IS NULL").fetchone()[0]
            # Tasks in archived projects are left out, like the projects themselves.
            live = "project_id IN (SELECT id FROM projects WHERE archived_at IS NULL)"
            open_ = con.execute(
                "SELECT count(*) FROM tasks WHERE completed_at IS NULL AND repeat IS NULL AND someday = 0"
                f" AND {live}"
            ).fetchone()[0]
            daily = con.execute(f"SELECT count(*) FROM tasks WHERE repeat = 'daily' AND {live}").fetchone()[0]
        finally:
            con.close()
    except sqlite3.Error as e:
        return f"cannot be read ({e})"
    return (f"{projects} {plural(projects, 'project')}, {open_} open {plural(open_, 'task')}, "
            f"{daily} daily")


def schema_text(path: Path) -> str:
    """The data file's schema version, read-only, and how it compares with this stash's."""
    if not path.exists():
        return f"none yet; this version writes schema {SCHEMA_VERSION}"
    try:
        con = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=2)
        try:
            v = con.execute("PRAGMA user_version").fetchone()[0]
        finally:
            con.close()
    except sqlite3.Error as e:
        return out(f"unknown ({e})", "red")
    if v > SCHEMA_VERSION:
        return out(f"{v}, newer than this version reads ({SCHEMA_VERSION}); upgrade brainstash", "red")
    if v < SCHEMA_VERSION:
        return f"{v}  {out(f'(upgraded to {SCHEMA_VERSION} the next time stash opens it)', 'gray')}"
    return str(v)


def cmd_status(port: int) -> int:
    """stash itself, its data, and the dashboard. Always exits 0: a stopped dashboard is not an error."""
    db = default_db_path()
    say()
    say(f"{out('stash', 'bold')} {out(VERSION, 'green')}")
    row("Python", python_text(platform.python_version(), sys.executable))
    row("Installed", install_source())
    row("Data file", f"{short_path(str(db))}  {out('(' + data_summary(db) + ')', 'gray')}")
    row("Schema", schema_text(db))
    row("Dashboard log", short_path(str(db.parent / "dashboard.log")))
    say()
    dashboard_report(port)
    say()
    return 0


def open_browser(url: str) -> None:
    """Open the URL without letting the browser write its startup chatter to this terminal."""
    for opener in (["xdg-open", url], ["open", url]):
        if shutil.which(opener[0]):
            try:
                subprocess.Popen(
                    opener, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL, start_new_session=True,
                )
                return
            except OSError:
                continue
    webbrowser.open(url)


def stop_dashboard(port: int) -> bool:
    """Ask the dashboard on this port to shut down; True once it no longer answers."""
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}/api/shutdown", data=b"{}", method="POST",
        headers={"Content-Type": "application/json", "X-Brainstash": "1"},
    )
    try:
        urllib.request.urlopen(req, timeout=2).read()
    except OSError:
        pass  # the server may close the connection as it exits; the ping below decides
    for _ in range(30):
        if not ping(port):
            return True
        time.sleep(0.1)
    return False


def cmd_ui(opts: dict) -> int:
    port = opts["port"]
    url = f"http://127.0.0.1:{port}/"
    if opts["restart"] and (opts["stop"] or opts["status"] or opts["foreground"]):
        return fail("--restart cannot be combined with --stop, --status, or --foreground")
    if opts["status"]:
        return ui_status(port)
    if opts["stop"]:
        if not ping(port):
            if port_busy(port):
                warn(f"port {port} is in use by another program, not a dashboard; nothing was stopped")
            else:
                warn(f"no dashboard is running on port {port}")
            return 0
        if not stop_dashboard(port):
            pid = (server_info(port) or {}).get("pid", "unknown")
            return fail(f"the dashboard on port {port} is still running (process id {pid})")
        ok("Dashboard stopped.")
        return 0
    if opts["foreground"]:
        from .server import bind, serve
        try:
            httpd = bind(port)  # claim the port before saying anything
        except SystemExit as e:
            return fail(str(e).removeprefix("brainstash: "))
        say(out(f"\n  Dashboard at {url}  (Ctrl+C to stop)\n", "green"))
        if opts["open"]:
            open_browser(url)
        serve(port, httpd)
        return 0
    if not ping(port) and port_busy(port):
        return fail(f"port {port} is in use by another program. Pick another port with: stash ui --port N")
    restarted_from = None
    info = server_info(port)
    if info and info.get("version") != VERSION:
        # Left running from before an upgrade: it would keep serving the old code.
        restarted_from = info.get("version") or "an unknown version"
        if not stop_dashboard(port):
            return fail(f"the dashboard on port {port} runs {restarted_from}, not {VERSION}, "
                        f"and could not be stopped (process id {info.get('pid', 'unknown')})")
    elif opts["restart"] and ping(port):
        # Same version, but it may be running code from before an edit (an editable install).
        restarted_from = VERSION
        if not stop_dashboard(port):
            pid = (info or {}).get("pid", "unknown")
            return fail(f"the dashboard on port {port} could not be stopped (process id {pid})")
    elif opts["restart"]:
        warn(f"no dashboard was running on port {port}; starting one")
    if not ping(port):
        log = default_db_path().parent / "dashboard.log"
        log.parent.mkdir(parents=True, exist_ok=True)
        with open(log, "ab") as fh:
            subprocess.Popen(
                [sys.executable, "-m", "brainstash.server", "--port", str(port)],
                stdout=fh, stderr=fh, stdin=subprocess.DEVNULL, start_new_session=True,
                env={**os.environ, "BRAINSTASH_SERVER_LAUNCH": "1"},
            )
        for _ in range(30):
            if ping(port):
                break
            time.sleep(0.1)
        else:
            return fail(f"the dashboard did not start; see {log}")
    if opts["open"]:
        open_browser(url)
    if restarted_from == VERSION:
        ok("Restarted the dashboard.")
    elif restarted_from:
        ok(f"Restarted the dashboard: it was running {restarted_from}, now {VERSION}")
    ok(f"Dashboard running at {url}")
    say(out(f"  It keeps running in the background. Stop it with: stash ui --stop{port_flag(port)}", "gray"))
    return 0


# ---- help and argument parsing -----------------------------------------------

QUOTING_EXAMPLES = [
    ("stash add 'why is it slow?'", "single quotes keep everything as typed"),
    ('stash add "fix the user\'s login"', "double quotes allow an apostrophe; $ and ! still expand"),
    ("stash add -- -v flag is broken", "-- when the text starts with a dash"),
]


def help_text() -> str:
    h = lambda s: out(s, "bold", "cyan")  # noqa: E731
    c = lambda s: out(s, "green")  # noqa: E731
    o = lambda s: out(s, "yellow")  # noqa: E731
    g = lambda s: out(s, "gray")  # noqa: E731
    cmds = [
        ("(no command)", "Show open tasks for this folder's project (or an overview elsewhere)"),
        ("add TEXT", "Add a task; TEXT is required (see Quoting below; options go before TEXT)"),
        ("start ID [ID...]", "Mark tasks as started"),
        ("unstart ID [ID...]", "Set started tasks back to not started (clears start time and percent)"),
        ("ID PERCENT", "Set percent complete, 0-100; 100 marks it done"),
        ("done ID [ID...]", "Finish tasks; for a daily task, check it off for today (alias: finish, x)"),
        ("reopen ID [ID...]", "Undo done: back to its state before done; daily: unchecked (alias: undo)"),
        ("ID", "Show every timestamp for one task"),
        ("edit ID TEXT", "Change a task's text (everything after ID is text)"),
        ("mv ID PROJECT", "Move a task to another project or area (alias: move)"),
        ("someday ID [ID...]", "Park tasks in Someday, or bring them back (not daily tasks)"),
        ("rm ID [ID...]", "Delete tasks for good (alias: delete)"),
        ("today", "Daily tasks across every project and area"),
        ("projects", "List projects and areas with status (alias: p, ls)"),
        ("rename [OLD] NEW", "Rename a project; OLD (or -p NAME) is exact; a near miss stops"),
        ("link NAME", "Point an existing project (NAME is exact) at the current folder"),
        ("archive [NAME]", "Hide a project (NAME or -p NAME is exact) from the list; run again to restore"),
        ("wins [DAYS]", "What you finished lately (DAYS optional, default: 7)"),
        ("ui", "Open the dashboard; its background server is restarted if on another version"),
        ("ui --status", "Show whether the background dashboard is running, with its version and Python"),
        ("ui --restart", "Stop the background dashboard and start it again"),
        ("ui --stop", "Stop the background dashboard"),
        ("status", "Version, Python, install, data file and schema, and the dashboard if running"),
        ("context", "Plain summary of this folder's tasks, for scripts and editor hooks"),
        ("help", "Show this help (same as --help)"),
    ]
    # Each description line fits in 67 characters, so no help line is wider than 100 columns.
    options = [
        ("-p, --project NAME", "optional", ["Use this project or area instead of the current folder.",
                                            "Partial names work, except archived projects and with rename",
                                            "and archive. With add, a new area is created if none matches.",
                                            "Default: current folder"]),
        ("-d, --daily", "optional", ["With add: a daily task that resets every day. Default: off"]),
        ("-a, --all", "optional", ["Include done, someday, and archived items. Default: off"]),
        ("    --port N", "optional", ["With ui, --restart, --status, --stop, or status: the port.",
                                      "If another program holds it, ui says so and exits;",
                                      "--stop leaves it alone.",
                                      f"Default: {DEFAULT_PORT}"]),
        ("    --no-open", "optional", ["With ui: do not open a browser. Default: off"]),
        ("    --restart", "optional", ["With ui: stop the dashboard and start it again, even if it is",
                                       "already on this version; starts one if none is running.",
                                       "Not with --stop, --status, or --foreground. Default: off"]),
        ("    --stop", "optional", ["With ui: stop the background dashboard. Default: off"]),
        ("    --status", "optional", ["With ui: show whether the dashboard is running (exit 0 if it is,",
                                      "1 if not). Default: off"]),
        ("    --foreground", "optional", ["With ui: run the dashboard in this terminal instead. Default: off"]),
        ("    --hook", "optional", ["With context: print JSON for a session-start hook. Default: off"]),
        ("    --color WHEN", "optional", ["auto, always, or never; honors NO_COLOR and FORCE_COLOR.",
                                          "Default: auto"]),
        ("    --", "optional", ["End of options: everything after it is task text.",
                                "Example: stash add -- -v is broken"]),
        ("-h, --help", "optional", ["Show this help"]),
        ("-v, --version", "optional", ["Show the version"]),
    ]
    lines = [
        "",
        f"{out('stash', 'bold')} {VERSION}  {g('|')}  a place to put things so your brain doesn't have to hold them",
        "",
        h("Usage"),
        f"  stash {c('[command]')} {g('[arguments]')} {o('[options]')}",
        f"  {g('t is installed as a short alias: t add ... works the same as stash add ...')}",
        "",
        h("Commands"),
    ]
    lines += [f"  {c(f'{a:<19}')} {b}" for a, b in cmds]
    lines += ["", h("Options")]
    for flag, req, desc in options:
        lines.append(f"  {o(f'{flag:<20}')} {g(f'{req:<9}')} {desc[0]}")
        lines += [f"  {'':<20} {'':<9} {more}" for more in desc[1:]]
    lines += [
        "",
        h("Getting started (in order)"),
        f"  1. {c('cd ~/code/my-project'):<40}  {g('the folder (or git repo) becomes the project;')}",
        f"     {'':<40}  {g('from home, /, or a non-UTF-8 new folder: Inbox')}",
        f"  2. {c('stash add fix the login bug'):<40}  {g('log a task; it is timestamped')}",
        f"  3. {c('stash start 1')}  then  {c('stash 1 50')}  then  {c('stash done 1')}",
        f"  4. {c('stash add -p self-care -d Take meds'):<40}  {g('an area plus a daily task')}",
        f"  5. {c('stash ui'):<40}  {g('see everything in the browser')}",
        "",
        h("Quoting task text"),
        "  Plain words need no quotes. The shell acts on some characters before stash",
        "  sees them, so wrap the text in single quotes when it has any of these:",
        "    ? * [ ] ' \" ` \\ > < | & ; $ ! # ( ) ~",
    ]
    lines += [f"  {c(f'{ex:<34}')}  {g(note)}" for ex, note in QUOTING_EXAMPLES]
    lines += [
        "",
        h("Where things live"),
        f"  Data: {short_path(str(default_db_path()))}  {g('(override with BRAINSTASH_DB)')}",
        f"  Log:  {short_path(str(default_db_path().parent / 'dashboard.log'))}  {g('(background dashboard output)')}",
        "",
    ]
    return "\n".join(lines)


VALUE_OPTS = {"-p": "project", "--project": "project", "--port": "port", "--color": "color"}
FLAG_OPTS = {
    "-d": "daily", "--daily": "daily", "-a": "all", "--all": "all", "-h": "help", "--help": "help",
    "-v": "version", "--version": "version", "--stop": "stop", "--restart": "restart", "--status": "status", "--hook": "hook", "--foreground": "foreground",
}


def parse_args(argv: list[str]) -> tuple[dict, list[str]]:
    opts = {
        "project": None, "port": DEFAULT_PORT, "color": "auto", "daily": False, "all": False,
        "help": False, "version": False, "stop": False, "restart": False, "status": False, "hook": False, "foreground": False, "open": True,
    }
    pos: list[str] = []
    i = 0
    while i < len(argv):
        a = argv[i]
        if a == "--":
            pos += argv[i + 1:]
            break
        if text_started(pos):
            # Once task text has begun, words like -p or -h are part of the text.
            pos += argv[i:]
            break
        key, val = (a.split("=", 1) + [None])[:2] if a.startswith("--") else (a, None)
        if key in VALUE_OPTS:
            if val is None:
                i += 1
                if i >= len(argv):
                    raise TaskError(f"{key} needs a value")
                val = argv[i]
            if not val.strip():
                raise TaskError(f"{key} needs a value")
            opts[VALUE_OPTS[key]] = val
        elif a in FLAG_OPTS:
            opts[FLAG_OPTS[a]] = True
        elif a == "--no-open":
            opts["open"] = False
        elif a.startswith("-") and len(a) > 1 and not a[1:].isdigit():
            raise TaskError(f"unknown option {a} (see stash --help)")
        else:
            pos.append(a)
        i += 1
    if opts["color"] not in ("auto", "always", "never"):
        raise TaskError("--color must be auto, always, or never")
    try:
        opts["port"] = int(opts["port"])
        if not 0 < opts["port"] < 65536:
            raise ValueError
    except ValueError:
        raise TaskError("--port must be a number from 1 to 65535") from None
    return opts, pos


def text_started(pos: list[str]) -> bool:
    """True once the positional words include the start of TEXT for add or edit."""
    cmd = pos[0].lower() if pos else ""
    return (cmd == "add" and len(pos) >= 2) or (cmd == "edit" and len(pos) >= 2)


def pre_color(argv: list[str]) -> str:
    for i, a in enumerate(argv):
        if a.startswith("--color="):
            return a.split("=", 1)[1]
        if a == "--color" and i + 1 < len(argv):
            return argv[i + 1]
    return "auto"


def need(pos: list[str], n: int, usage: str) -> None:
    if len(pos) < n:
        raise TaskError(f"usage: stash {usage}")


def run(opts: dict, pos: list[str]) -> int:
    cmd = pos[0].lower() if pos else ""
    args = pos[1:]

    # These never touch the task list, so they work even when the data file cannot be opened.
    if cmd == "help":
        print(help_text())
        return 0
    if cmd == "ui":
        return cmd_ui(opts)
    if cmd == "status":
        return cmd_status(opts["port"])

    store = Store()

    if not cmd:
        p = resolve_project(store, opts["project"], create=False)
        if p:
            show_project(store, p, opts["all"])
        else:
            if store.today_list():
                show_today(store)
            show_projects(store, opts["all"])
        return 0

    if is_number(cmd[1:] if cmd.startswith("#") else cmd):
        tid = parse_id(cmd)
        if args:
            pct_text_ = args[0].removesuffix("%")
            if is_number(pct_text_):
                pct_text_ = pct_text_.lstrip("0") or "0"
            if len(args) > 1 or not is_number(pct_text_) or len(pct_text_) > 3:
                raise TaskError("usage: stash ID PERCENT  (for example: stash 3 50)")
            pct = int(pct_text_)
            t = store.set_percent(tid, pct)
            if t["completed_at"]:
                ok(f"Done: #{tid} {t['title']}")
            else:
                ok(f"#{tid} is {pct}% complete  {out.bar(pct)}")
        else:
            show_task(store, tid)
        return 0

    if cmd == "add":
        need(args, 1, 'add TEXT  (for example: stash add "fix the login bug")')
        # Check the text first, so a bad task never leaves a newly created area behind.
        text = clean_text(" ".join(args), "Task text", MAX_TITLE)
        p = resolve_project(store, opts["project"], create=True)
        assert p is not None
        t = store.add_task(p["id"], text, opts["daily"])
        kind = "daily task" if opts["daily"] else "task"
        ok(f"Added {kind} #{t['id']} to {p['name']}: {t['title']}")
    elif cmd == "start":
        need(args, 1, "start ID [ID...]")

        def start(tid):
            t = store.start_task(tid)
            ok(f"Started #{t['id']}: {t['title']}")
        return each_id(args, start)
    elif cmd == "unstart":
        need(args, 1, "unstart ID [ID...]")

        def unstart(tid):
            before, t = store.unstart_task(tid)
            ok(f"Set #{t['id']} back to not started: {t['title']} (cleared start {before['started_at']}, {before['percent']}%)")
        return each_id(args, unstart)
    elif cmd in ("done", "finish", "x"):
        need(args, 1, "done ID [ID...]")

        def done(tid):
            t = store.complete_task(tid)
            if t["repeat"]:
                ok(f"Checked off for today: #{t['id']} {t['title']}")
            else:
                ok(f"Done: #{t['id']} {t['title']}")
        return each_id(args, done)
    elif cmd in ("reopen", "undo"):
        need(args, 1, "reopen ID [ID...]")

        def reopen(tid):
            saved = store.task(tid)["prev_percent"] is not None
            t = store.reopen_task(tid)
            if t["repeat"]:
                ok(f"Reopened #{t['id']}: {t['title']}")
            elif saved:
                started = "started" if t["started_at"] else "not started"
                where = ", in Someday" if t["someday"] else ""
                ok(f"Reopened #{t['id']}: {t['title']} (back to {t['percent']}%, {started}{where}, as before it was done)")
            else:
                ok(f"Reopened #{t['id']}: {t['title']} (at {t['percent']}%: it was done before stash saved its earlier state)")
        return each_id(args, reopen)
    elif cmd == "edit":
        need(args, 2, "edit ID TEXT")
        t = store.edit_task(parse_id(args[0]), " ".join(args[1:]))
        ok(f"Updated #{t['id']}: {t['title']}")
    elif cmd in ("mv", "move"):
        need(args, 2, "mv ID PROJECT")
        p = store.project_by_name(" ".join(args[1:]))
        if not p:
            raise TaskError(f'No project or area named "{" ".join(args[1:])}"')
        t = store.move_task(parse_id(args[0]), p["id"])
        ok(f"Moved #{t['id']} to {p['name']}")
    elif cmd == "someday":
        need(args, 1, "someday ID [ID...]")

        def someday(tid):
            t = store.toggle_someday(tid)
            where = "Someday" if t["someday"] else "the open list"
            ok(f"Moved #{t['id']} to {where}: {t['title']}")
        return each_id(args, someday)
    elif cmd in ("rm", "delete"):
        need(args, 1, "rm ID [ID...]")

        def remove(tid):
            t = store.delete_task(tid)
            ok(f"Deleted #{t['id']}: {t['title']}")
        return each_id(args, remove)
    elif cmd == "today":
        show_today(store)
    elif cmd in ("projects", "p", "ls"):
        show_projects(store, opts["all"])
    elif cmd == "rename":
        need(args, 1, "rename [OLD] NEW")
        # OLD must be an exact name. Otherwise every word is the new name for this
        # folder's project (or -p NAME), so "stash rename self care" never renames
        # some other project that merely starts with "self".
        p, new = None, ""
        if len(args) >= 2 and not opts["project"]:
            hits = store.find_projects(args[0])
            here = resolve_project(store, None, create=False)  # this folder's project, if any
            if hits and hits[0]["name_key"] == name_key(args[0]):
                p, new = hits[0], " ".join(args[1:])
            elif close := near_matches(store, args[0], skip_id=here["id"] if here else None):
                # Probably a typo in OLD. Renaming this folder's project to all the words
                # would succeed silently and do the wrong thing, so stop and ask instead.
                names = ", ".join(f'"{n}"' for n in close)
                hint = (f' To rename this folder\'s project instead, quote all the words as one name: '
                        f'stash rename "{" ".join(args)}"') if here else ""
                raise TaskError(f'No project named exactly "{args[0]}" (did you mean {names}?).{hint}')
        if p is None:
            p = resolve_project(store, opts["project"], create=False, exact=True)
            if not p:
                if len(args) == 1:
                    raise TaskError(
                        "This folder is not a project, so there is nothing to rename here. "
                        'Use: stash rename "OLD NAME" "NEW NAME"  (or: stash rename -p NAME NEW NAME)'
                    )
                raise TaskError(
                    f'No project named exactly "{args[0]}", and this folder is not a project. '
                    'Use: stash rename "OLD NAME" "NEW NAME"'
                )
            new = " ".join(args)
        old = p["name"]
        p = store.rename_project(p["id"], new)
        ok(f"Renamed {old} -> {p['name']}" + (f"  (still linked to {short_path(p['path'])})" if p["path"] else ""))
    elif cmd == "link":
        need(args, 1, "link NAME")
        p = store.project_by_name(" ".join(args), exact=True)
        if not p:
            raise TaskError(f'No project or area named "{" ".join(args)}"')
        root = project_root(Path.cwd().resolve())
        if root is None:
            raise TaskError(
                "Run link from inside the project's folder (not your home folder, /, "
                "or a folder whose name is not valid text)"
            )
        path = str(root)
        p = store.link_project(p["id"], path)
        ok(f"{p['name']} is now linked to {short_path(path)}")
    elif cmd == "archive":
        if args:
            p = store.project_by_name(" ".join(args), exact=True)
        else:
            p = resolve_project(store, opts["project"], create=False, exact=True)
        if not p:
            raise TaskError("Which project? usage: stash archive NAME")
        p = store.set_archived(p["id"], not p["archived_at"])
        ok(f"Archived {p['name']} (stash archive {p['name']} restores it)" if p["archived_at"] else f"Restored {p['name']}")
    elif cmd == "wins":
        days = 7
        if args:
            n = args[0].lstrip("0") or "0"
            if len(args) > 1 or not is_number(args[0]) or len(n) > 4 or not 1 <= int(n) <= MAX_WINS_DAYS:
                raise TaskError(f"usage: stash wins [DAYS]  (DAYS is a whole number from 1 to {MAX_WINS_DAYS})")
            days = int(n)
        show_wins(store, days)
    elif cmd == "context":
        return cmd_context(store, opts["hook"])
    else:
        raise TaskError(f'unknown command "{pos[0]}". To add a task: stash add {" ".join(pos)}')
    return 0


class QuietPipe:
    """Wraps stdout so a reader that goes away (`stash done ... | head -1`) only ends the
    output, never the work: after the first broken pipe, writes are dropped."""

    def __init__(self, stream):
        self.stream, self.broken, self.error = stream, False, None

    def write(self, text):
        if not self.broken:
            try:
                return self.stream.write(text)
            except OSError as e:
                self._drop(e)
        return len(text)

    def flush(self):
        if not self.broken:
            try:
                self.stream.flush()
            except OSError as e:
                self._drop(e)

    def _drop(self, e: OSError):
        # A closed pipe is fine; any other write failure (a full disk) is reported by main().
        if not isinstance(e, BrokenPipeError):
            self.error = e
        self._drop_quietly()

    def _drop_quietly(self):
        self.broken = True
        try:  # also silence the final flush Python does at exit
            os.dup2(os.open(os.devnull, os.O_WRONLY), self.stream.fileno())
        except (OSError, ValueError):
            pass

    def __getattr__(self, name):
        return getattr(self.stream, name)


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if not isinstance(sys.stdout, QuietPipe) and hasattr(sys.stdout, "fileno"):
        try:
            sys.stdout.fileno()
            sys.stdout = QuietPipe(sys.stdout)
        except (OSError, ValueError):
            pass  # not a real file (for example, captured in tests)
    mode = pre_color(argv)
    setup_color(mode if mode in ("auto", "always", "never") else "auto")
    try:
        opts, pos = parse_args(argv)
        setup_color(opts["color"])
        if opts["help"]:
            print(help_text())
            code = 0
        elif opts["version"]:
            print(f"\n{out('stash', 'bold')} {out(VERSION, 'green')}\n")
            code = 0
        else:
            code = run(opts, pos)
        if sys.stdout is not None:  # None when stdout was closed (`stash ... >&-`)
            sys.stdout.flush()  # surface a closed pipe here, where it is handled, not at exit
        error = getattr(sys.stdout, "error", None)
        if error is not None:
            return fail(f"could not write the output: {error.strerror or error}")
        return code
    except BrokenPipeError:
        # The reader went away (for example `stash | head -1`). That is not an error.
        devnull = os.open(os.devnull, os.O_WRONLY)
        os.dup2(devnull, sys.stdout.fileno())
        return 0
    except TaskError as e:
        return fail(str(e))
    except sqlite3.Error as e:
        return fail(f"database problem with {short_path(str(default_db_path()))}: {e}")
    except OSError as e:
        return fail(str(e))
    except KeyboardInterrupt:
        return 130
    except Exception as e:  # noqa: BLE001 - one clear line instead of a traceback
        if os.environ.get("BRAINSTASH_DEBUG"):
            traceback.print_exc()
        return fail(f"unexpected {type(e).__name__}: {e}  (set BRAINSTASH_DEBUG=1 for details)")


if __name__ == "__main__":
    sys.exit(main())
