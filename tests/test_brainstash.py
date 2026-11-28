# SPDX-License-Identifier: GPL-3.0-or-later
import json
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

import pytest

from brainstash import cli
from brainstash.db import Store, TaskError
from brainstash.server import Handler


@pytest.fixture
def db(tmp_path, monkeypatch):
    path = tmp_path / "tasks.db"
    monkeypatch.setenv("BRAINSTASH_DB", str(path))
    monkeypatch.setenv("NO_COLOR", "1")
    store = Store(path)
    yield store
    store.close()


@pytest.fixture
def project_dir(tmp_path, monkeypatch):
    d = tmp_path / "home" / "code" / "myapp"
    (d / "src").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.chdir(d)
    return d


def run(*args):
    return cli.main(list(args))


# ---- store ---------------------------------------------------------------

def test_task_lifecycle_records_timestamps(db):
    p = db.create_project("Home")
    t = db.add_task(p["id"], "fix the door")
    assert t["created_at"] and not t["started_at"] and not t["completed_at"]

    t = db.set_percent(t["id"], 50)
    assert t["percent"] == 50 and t["started_at"], "setting a percent also starts the task"

    t = db.complete_task(t["id"])
    assert t["percent"] == 100 and t["completed_at"]

    t = db.reopen_task(t["id"])
    assert t["completed_at"] is None and t["percent"] == 50, "reopen puts back the percent from before done"


def test_percent_100_completes(db):
    p = db.create_project("Home")
    t = db.set_percent(db.add_task(p["id"], "x")["id"], 100)
    assert t["completed_at"]


def test_daily_task_checks_in_for_today_only(db, frozen):
    p = db.create_project("Self-care")
    t = db.add_task(p["id"], "Take meds", daily=True)
    db.complete_task(t["id"])
    d = db.task_dict(db.task(t["id"]))
    assert d["daily"] and d["done_today"] and d["last7"] == 1
    assert d["completed_at"] is None, "daily tasks never close"
    db.reopen_task(t["id"])
    assert not db.task_dict(db.task(t["id"]))["done_today"]
    with pytest.raises(TaskError):
        db.set_percent(t["id"], 50)


def test_rename_keeps_folder_link(db):
    p = db.project_for_folder("/work/myapp")
    p = db.rename_project(p["id"], "My App")
    assert p["path"] == "/work/myapp"
    assert db.project_by_path("/work/myapp")["name"] == "My App"


def test_duplicate_and_partial_names(db):
    db.create_project("Self-care")
    db.create_project("Home")
    with pytest.raises(TaskError):
        db.create_project("self-care")
    assert db.project_by_name("self")["name"] == "Self-care"
    db.create_project("Homelab")
    assert db.project_by_name("home")["name"] == "Home", "an exact match beats a prefix"
    with pytest.raises(TaskError):
        db.project_by_name("hom")


def test_status_is_derived(db, frozen):
    p = db.create_project("A")
    assert db.summary(p)["status"] == "New"
    t = db.add_task(p["id"], "x")
    assert db.summary(p)["status"] == "Active"
    db.complete_task(t["id"])
    assert db.summary(p)["status"] == "Done"
    db.set_archived(p["id"], True)
    assert db.summary(db.project(p["id"]))["status"] == "Archived"


def test_someday_is_left_out_of_progress(db):
    p = db.create_project("A")
    db.set_percent(db.add_task(p["id"], "half")["id"], 50)
    db.toggle_someday(db.add_task(p["id"], "later")["id"])
    s = db.summary(p)
    assert s["progress"] == 50 and s["open"] == 1 and s["someday"] == 1


def test_link_moves_an_empty_folder_project(db):
    keep = db.create_project("Keeper")
    db.project_for_folder("/new/place")
    db.link_project(keep["id"], "/new/place")
    assert db.project_by_path("/new/place")["id"] == keep["id"]


# ---- cli -----------------------------------------------------------------

def test_folder_becomes_project_and_subfolders_find_it(db, project_dir, monkeypatch, capsys):
    assert run("add", "write", "tests") == 0
    assert "Added task #1 to myapp" in capsys.readouterr().out
    monkeypatch.chdir(project_dir / "src")
    assert run() == 0
    assert "write tests" in capsys.readouterr().out


def test_home_folder_goes_to_inbox(db, project_dir, monkeypatch, capsys):
    monkeypatch.chdir(project_dir.parent.parent)
    run("add", "call the dentist")
    assert "to Inbox" in capsys.readouterr().out


def test_cli_errors_exit_nonzero(db, project_dir, capsys):
    assert run("done", "42") == 1
    assert "No task #42" in capsys.readouterr().err
    assert run("--bogus") == 1


def test_version_and_help(db, capsys):
    assert run("-v") == 0
    assert capsys.readouterr().out.startswith("\nstash ")
    assert run("-h") == 0
    out = capsys.readouterr().out
    assert out.startswith("\n") and "Getting started (in order)" in out and "optional" in out


def test_context_hook_json(db, project_dir, capsys):
    run("add", "ship it")
    capsys.readouterr()
    run("context", "--hook")
    data = json.loads(capsys.readouterr().out)
    assert "ship it" in data["hookSpecificOutput"]["additionalContext"]
    assert "1 open" in data["systemMessage"]


def test_context_is_silent_with_nothing_to_report(db, project_dir, capsys):
    run("context", "--hook")
    assert capsys.readouterr().out == ""


# ---- server --------------------------------------------------------------

@pytest.fixture
def server(db):
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{httpd.server_address[1]}"
    httpd.shutdown()
    httpd.server_close()


def post(url, body, header=True):
    headers = {"Content-Type": "application/json"}
    if header:
        headers["X-Brainstash"] = "1"
    req = urllib.request.Request(url, data=json.dumps(body).encode(), headers=headers, method="POST")
    with urllib.request.urlopen(req) as r:
        return json.load(r)


def test_server_actions(server, db):
    p = db.create_project("Home")
    state = post(server + "/api/action", {"op": "add", "project_id": p["id"], "title": "mow"})
    home = next(x for x in state["projects"] if x["name"] == "Home")
    assert home["open"] == 1 and home["tasks"][0]["title"] == "mow"


def test_server_rejects_posts_without_header(server):
    with pytest.raises(urllib.error.HTTPError) as e:
        post(server + "/api/action", {"op": "create_area", "name": "x"}, header=False)
    assert e.value.code == 403


def test_server_refuses_to_run_directly(db, monkeypatch, capsys):
    from brainstash import server as srv
    monkeypatch.delenv("BRAINSTASH_SERVER_LAUNCH", raising=False)
    assert srv.main([]) == 2
    err = capsys.readouterr().err
    assert "stash ui" in err and "\033[" not in err, "no color when stderr is not a terminal"
    assert srv.main(["--color", "always"]) == 2
    assert "\033[" in capsys.readouterr().err, "--color always forces color"


def test_ui_status_when_running(server, capsys):
    port = server.rsplit(":", 1)[1]
    assert run("ui", "--status", "--port", port) == 0
    out = capsys.readouterr().out
    assert "Dashboard is running" in out and "  Process id    " in out and "  Stop it with: stash ui --stop" in out


def test_ui_status_when_not_running(db, capsys, monkeypatch):
    monkeypatch.setattr(cli, "server_info", lambda port: None)  # no real port, so no race
    monkeypatch.setattr(cli, "port_busy", lambda port: False)
    assert run("ui", "--status", "--port", "8765") == 1
    assert "No dashboard is running" in capsys.readouterr().out


# ---- regressions ---------------------------------------------------------

def raw(url, data: bytes | None = None, headers: dict | None = None, method="POST"):
    """Send a request as-is; return (status, parsed JSON body)."""
    h = {"X-Brainstash": "1", "Content-Type": "application/json", **(headers or {})}
    req = urllib.request.Request(url, data=data, headers=h, method=method)
    try:
        with urllib.request.urlopen(req, timeout=3) as r:
            return r.status, json.load(r)
    except urllib.error.HTTPError as e:
        return e.code, json.load(e)


def test_option_words_inside_task_text_are_text(db, project_dir, capsys):
    assert run("add", "use", "the", "-p", "flag", "-d", "in", "docs") == 0
    assert run("add", "try", "-h") == 0
    assert run("add", "-p", "self-care", "-d", "Take", "meds") == 0, "options before the text still work"
    titles = {t["title"]: t for p in db.projects() for t in db.tasks(p["id"])}
    assert "use the -p flag -d in docs" in titles and "try -h" in titles
    assert titles["Take meds"]["daily"]
    assert [p["name"] for p in db.projects() if p["name"].lower() == "flag"] == []
    assert run("edit", "1", "mention", "-x") == 0
    assert db.task(1)["title"] == "mention -x"


def test_rename_never_hits_a_partial_match(db, project_dir, capsys):
    db.create_project("self-care")
    run("add", "x")
    # "self" looks like the start of "self-care": stop and ask, rename nothing.
    assert run("rename", "self", "care") == 1
    assert 'did you mean "self-care"' in capsys.readouterr().err
    assert db.project_by_name("self-care", exact=True) is not None, "the other area is untouched"
    assert db.project_by_path(str(project_dir.resolve()))["name"] == "myapp"
    # Quoting makes it one new name for this folder's project.
    assert run("rename", "self care") == 0
    assert db.project_by_path(str(project_dir.resolve()))["name"] == "self care"
    assert run("rename", "self-care", "Self", "Care", "Area") == 0
    assert db.project_by_name("Self Care Area", exact=True)


def test_destructive_project_commands_need_exact_names(db, project_dir, capsys):
    db.create_project("Homelab")
    assert run("archive", "home") == 1
    assert "did you mean" in capsys.readouterr().err
    assert not db.project_by_name("Homelab")["archived_at"]
    assert run("link", "home") == 1
    assert run("archive", "homelab") == 0
    assert run("mv", "1", "") == 1


def test_bad_numbers_are_clean_errors(db, project_dir, capsys):
    run("add", "x")
    for args in (["\u00b2"], ["99999999999999999999"], ["wins", "99999999999"], ["wins", "-3"],
                 ["wins", "abc"], ["1", "50", "extra"], ["1", "\u00b2"]):
        assert run(*args) == 1, args
        assert "Traceback" not in capsys.readouterr().err
    assert run("1", "50%") == 0


def test_multi_id_commands_keep_going(db, project_dir, capsys):
    for w in "abc":
        run("add", w)
    capsys.readouterr()
    assert run("done", "1", "999", "3") == 1
    err = capsys.readouterr().err
    assert "No task #999" in err and "1 of 3 tasks failed" in err
    assert db.task(1)["completed_at"] and db.task(3)["completed_at"]


def test_reopen_on_open_task_is_an_error(db):
    p = db.create_project("A")
    t = db.add_task(p["id"], "x")
    with pytest.raises(TaskError, match="not done"):
        db.reopen_task(t["id"])
    d = db.add_task(p["id"], "daily", daily=True)
    with pytest.raises(TaskError, match="not checked off"):
        db.reopen_task(d["id"])


def test_help_does_not_create_the_data_file(tmp_path, monkeypatch, capsys):
    path = tmp_path / "nowhere" / "tasks.db"
    monkeypatch.setenv("BRAINSTASH_DB", str(path))
    assert run("--help") == 0
    assert not path.parent.exists()


def test_database_errors_are_clean(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("BRAINSTASH_DB", str(tmp_path))  # a directory, not a file
    assert run("today") == 1
    err = capsys.readouterr().err
    assert "database problem" in err and "Traceback" not in err


def test_force_color_zero_means_off(monkeypatch):
    import io
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setenv("FORCE_COLOR", "0")
    assert not cli.color_enabled("auto", io.StringIO())
    monkeypatch.setenv("FORCE_COLOR", "1")
    assert cli.color_enabled("auto", io.StringIO())


def test_concurrent_adds_in_a_new_folder(tmp_path, project_dir):
    path = tmp_path / "race.db"
    Store(path).close()
    errors = []

    def worker():
        s = Store(path)
        try:
            s.project_for_folder(str(project_dir))
            s.area("Inbox")
        except Exception as e:  # noqa: BLE001
            errors.append(e)
        finally:
            s.close()

    threads = [threading.Thread(target=worker) for _ in range(20)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    s = Store(path)
    assert len(s.db.execute("SELECT * FROM projects").fetchall()) == 2
    s.close()


def test_schema_upgrade_dedupes_names_and_sets_version(tmp_path):
    import sqlite3
    from brainstash.db import SCHEMA, SCHEMA_VERSION
    path = tmp_path / "old.db"
    old = sqlite3.connect(path)
    old.executescript(SCHEMA)
    old.execute("INSERT INTO projects (name, created_at) VALUES ('Home', '2026-01-01 00:00:00')")
    old.execute("INSERT INTO projects (name, created_at) VALUES ('home', '2026-01-01 00:00:00')")
    old.commit()
    old.close()
    s = Store(path)
    assert s.db.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    assert sorted(r["name"] for r in s.db.execute("SELECT name FROM projects")) == ["Home", "home-2"]
    with pytest.raises(sqlite3.IntegrityError):
        s.db.execute("INSERT INTO projects (name, name_key, created_at) VALUES ('HOME', 'home', 'x')")
    s.close()


def test_newer_schema_is_refused(tmp_path):
    import sqlite3
    path = tmp_path / "new.db"
    c = sqlite3.connect(path)
    c.execute("PRAGMA user_version = 99")
    c.close()
    with pytest.raises(TaskError, match="newer brainstash"):
        Store(path)


def test_text_length_limits(db):
    p = db.create_project("A")
    with pytest.raises(TaskError, match="too long"):
        db.add_task(p["id"], "x" * 5000)
    with pytest.raises(TaskError, match="too long"):
        db.create_project("y" * 500)


def test_server_serves_the_page(server):
    with urllib.request.urlopen(server + "/") as r:
        assert r.status == 200 and b"<html" in r.read().lower()


def test_server_rejects_foreign_host(server):
    status, body = raw(server + "/api/state", headers={"Host": "evil.example"}, method="GET")
    assert status == 403


def test_server_malformed_requests_get_json_errors(server, db):
    url = server + "/api/action"
    assert raw(url, b"[]")[0] == 400
    assert raw(url, b"null")[0] == 400
    assert raw(url, b"{not json")[0] == 400
    assert raw(url, b"{}", headers={"Content-Length": "abc"})[0] == 400
    assert raw(url, b"{}", headers={"Content-Length": "-1"})[0] == 400
    assert raw(url, b"x" * 70000)[0] == 413
    status, body = raw(url, json.dumps({"op": "add", "project_id": 999, "title": "x"}).encode())
    assert status == 400 and "No project" in body["error"]
    status, body = raw(server + "/api/action", None, method="PUT")
    assert status == 501 and "error" in body


def test_server_is_strict_about_types(server, db):
    p = db.create_project("Home")
    url = server + "/api/action"
    status, _ = raw(url, json.dumps({"op": "add", "project_id": p["id"], "title": "x", "daily": "false"}).encode())
    assert status == 400 and db.tasks(p["id"]) == []
    status, _ = raw(url, json.dumps({"op": "archive_project", "project_id": p["id"], "archived": "false"}).encode())
    assert status == 400 and not db.project(p["id"])["archived_at"]
    status, _ = raw(url, json.dumps({"op": "add", "project_id": str(p["id"]), "title": "x"}).encode())
    assert status == 400


def test_ui_stop_stops_the_server(db, capsys):
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)

    def serve():
        httpd.serve_forever()
        httpd.server_close()  # close the socket as soon as shutdown runs, like the real server

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    port = str(httpd.server_address[1])
    assert run("ui", "--stop", "--port", port) == 0
    assert "Dashboard stopped." in capsys.readouterr().out
    thread.join(2)
    assert not thread.is_alive()


def test_ui_stop_reports_failure(db, capsys, monkeypatch):
    monkeypatch.setattr(cli, "ping", lambda port: True)
    monkeypatch.setattr(cli, "server_info", lambda port: {"pid": 4242})
    monkeypatch.setattr(cli.time, "sleep", lambda s: None)
    assert run("ui", "--stop", "--port", "1") == 1
    assert "still running" in capsys.readouterr().err


# ---- regressions: names, text, server limits ------------------------------

def test_names_are_unique_across_unicode_case(db):
    db.create_project("\u00fcber")
    with pytest.raises(TaskError, match="already exists"):
        db.create_project("\u00dcBER")
    db.create_project("Stra\u00dfe")
    with pytest.raises(TaskError, match="already exists"):
        db.create_project("STRASSE")
    other = db.create_project("foo")
    with pytest.raises(TaskError, match="already exists"):
        db.rename_project(other["id"], "\u00dcBER")
    assert db.project_by_name("\u00dcBER", exact=True)["name"] == "\u00fcber"


def test_undecodable_text_is_rejected_before_any_write(db, project_dir, capsys):
    assert run("add", "-p", "x", "caf\udcff") == 1
    err = capsys.readouterr().err
    assert "not valid text" in err and "Traceback" not in err
    assert db.project_by_name("x") is None, "the area must not be created when the text is bad"


def test_control_characters_and_newlines_are_folded(db):
    p = db.create_project("A")
    assert db.add_task(p["id"], "line one\nline two\t\x07end")["title"] == "line one line two end"


def test_writes_nest_inside_one_transaction(db):
    p = db.create_project("A")
    t = db.add_task(p["id"], "x")
    assert db.set_percent(t["id"], 100)["completed_at"], "set_percent(100) calls complete_task inside its lock"
    assert not db.db.in_transaction


def test_link_refuses_a_folder_whose_project_has_tasks(db):
    keep = db.create_project("Keeper")
    other = db.project_for_folder("/busy")
    db.add_task(other["id"], "real work")
    with pytest.raises(TaskError, match="has tasks"):
        db.link_project(keep["id"], "/busy")
    assert db.tasks(other["id"]), "nothing was deleted"


def test_wins_counts_calendar_days(db, frozen):
    from datetime import timedelta
    p = db.create_project("A")
    for i in range(8):
        t = db.add_task(p["id"], f"t{i}")
        day = (frozen.date() - timedelta(days=i)).isoformat()
        db.db.execute("UPDATE tasks SET completed_at = ?, started_at = ?, created_at = ? WHERE id = ?",
                      (day + " 00:00:01", day + " 00:00:01", day + " 00:00:01", t["id"]))
    db.db.commit()
    w = db.wins(7)
    assert w["active_days"] == 7 and len(w["tasks"]) == 7


def test_empty_project_option_is_an_error(db, project_dir, capsys):
    assert run("add", "-p", "", "hello") == 1
    assert run("add", "--project=  ", "hello") == 1
    assert "needs a value" in capsys.readouterr().err
    assert db.projects() == []


def test_edit_text_may_look_like_an_option(db, project_dir, capsys):
    run("add", "x")
    assert run("edit", "1", "-v") == 0
    assert db.task(1)["title"] == "-v"


def test_blank_folder_name_gets_a_usable_project_name(db):
    assert db.project_for_folder("/tmp/   ")["name"] == "folder"


def test_help_and_ui_work_without_a_data_file(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("BRAINSTASH_DB", "/proc/nope/x.db")
    assert run("help") == 0
    monkeypatch.setattr(cli, "server_info", lambda port: None)
    monkeypatch.setattr(cli, "port_busy", lambda port: False)
    assert run("ui", "--status") == 1
    assert "No dashboard is running" in capsys.readouterr().out


def test_partial_names_skip_archived_projects(db, project_dir, capsys):
    hidden = db.create_project("foobar")
    db.set_archived(hidden["id"], True)
    assert run("add", "-p", "foo", "new work") == 0
    assert db.tasks(hidden["id"]) == []
    assert db.project_by_name("foo", exact=True) is not None
    assert db.project_by_name("foobar", exact=True)["id"] == hidden["id"], "exact names still find archived ones"


def test_unexpected_errors_are_one_line(db, monkeypatch, capsys):
    def boom(opts, pos):
        raise RuntimeError("kaboom")
    monkeypatch.setattr(cli, "run", boom)
    assert run("today") == 1
    err = capsys.readouterr().err
    assert "unexpected RuntimeError: kaboom" in err and "Traceback" not in err


def test_server_more_malformed_requests(server, db):
    url = server + "/api/action"
    assert raw(url, b"[" * 60000 + b"]" * 60000)[0] in (400, 413)
    assert raw(url, b"[" * 30000)[0] == 400, "deep nesting under the size cap"
    status, body = raw(url, json.dumps({"op": "done", "id": 10**30}).encode())
    assert status == 400 and "whole number" in body["error"]
    status, body = raw(url, json.dumps({"op": "bogus"}).encode())
    assert status == 400 and "Unknown action" in body["error"]


def test_server_frees_a_stalled_request(server, monkeypatch):
    import socket
    import time
    monkeypatch.setattr(Handler, "timeout", 1)
    host, port = server.removeprefix("http://").split(":")
    with socket.create_connection((host, int(port)), timeout=5) as s:
        s.sendall(b"POST /api/action HTTP/1.1\r\nHost: 127.0.0.1\r\nX-Brainstash: 1\r\nContent-Length: 100\r\n\r\n{")
        start = time.monotonic()
        reply = b""
        while chunk := s.recv(4096):  # the server closes the connection after its reply
            reply += chunk
        assert time.monotonic() - start < 8
    assert reply.startswith(b"HTTP/1.0 408"), reply
    assert b'"error"' in reply, "the 408 has a JSON body"


def test_server_forbids_framing(server):
    with urllib.request.urlopen(server + "/") as r:
        assert r.headers["X-Frame-Options"] == "DENY"
        assert "frame-ancestors 'none'" in r.headers["Content-Security-Policy"]


def test_server_main_rejects_a_bad_port(monkeypatch, capsys):
    from brainstash import server as srv
    monkeypatch.setenv("BRAINSTASH_SERVER_LAUNCH", "1")
    assert srv.main(["--port"]) == 2
    assert srv.main(["--port", "abc"]) == 2
    assert "--port needs a number" in capsys.readouterr().err


# ---- regressions: folders, ports, numbers, pipes --------------------------

def test_project_option_is_exact_for_archive_and_rename(db, project_dir, capsys):
    db.create_project("Homelab")
    assert run("archive", "-p", "home") == 1
    assert run("rename", "-p", "home", "Lab") == 1
    assert "did you mean" in capsys.readouterr().err
    p = db.project_by_name("Homelab", exact=True)
    assert p["name"] == "Homelab" and not p["archived_at"]
    assert run("archive", "-p", "homelab") == 0


def test_folder_with_undecodable_name_uses_inbox(db, tmp_path, monkeypatch, capsys):
    import os
    bad = os.path.join(os.fsencode(str(tmp_path)), b"bad\xff")
    os.mkdir(bad)
    monkeypatch.chdir(bad)
    assert run("add", "x") == 0
    assert "to Inbox" in capsys.readouterr().out
    assert run() == 0
    assert run("context", "--hook") == 0
    assert run("link", "Inbox") == 1
    assert "not valid text" in capsys.readouterr().err


def test_git_repo_at_home_does_not_swallow_folders(db, project_dir, capsys):
    import shutil
    import subprocess
    if not shutil.which("git"):
        pytest.skip("git is not installed")
    home = project_dir.parent.parent
    subprocess.run(["git", "init", "-q", str(home)], check=True)
    assert run("add", "hello") == 0
    assert "to myapp" in capsys.readouterr().out


def test_restore_puts_a_task_back_exactly(db):
    p = db.create_project("A")
    fresh = db.add_task(p["id"], "never started")
    db.complete_task(fresh["id"])
    t = db.restore_task(fresh["id"], 0, None, False)
    assert t["percent"] == 0 and t["started_at"] is None and t["completed_at"] is None
    half = db.set_percent(db.add_task(p["id"], "half")["id"], 40)
    db.complete_task(half["id"])
    t = db.restore_task(half["id"], 40, half["started_at"], False)
    assert t["percent"] == 40 and t["started_at"] == half["started_at"]
    with pytest.raises(TaskError):
        db.restore_task(half["id"], 100, None, False)
    with pytest.raises(TaskError):
        db.restore_task(half["id"], 10, "yesterday", False)


def test_server_restore_action(server, db):
    p = db.create_project("A")
    t = db.add_task(p["id"], "x")
    db.complete_task(t["id"])
    status, state = raw(server + "/api/action", json.dumps(
        {"op": "restore", "id": t["id"], "value": 0, "started_at": None, "someday": False}).encode())
    assert status == 200
    task = state["projects"][0]["tasks"][0]
    assert task["percent"] == 0 and task["started_at"] is None and task["completed_at"] is None
    status, _ = raw(server + "/api/action", json.dumps(
        {"op": "restore", "id": t["id"], "value": 0, "started_at": 5, "someday": False}).encode())
    assert status == 400


@pytest.fixture
def junk_port():
    """A port held by something that is not a dashboard: it answers with garbage."""
    import socket
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen()
    stop = threading.Event()

    def answer():
        srv.settimeout(0.2)
        while not stop.is_set():
            try:
                c, _ = srv.accept()
            except OSError:
                continue
            with c:
                c.sendall(b"garbage\r\n\r\n")
    thread = threading.Thread(target=answer, daemon=True)
    thread.start()
    yield str(srv.getsockname()[1])
    stop.set()
    thread.join(1)
    srv.close()


def test_ui_commands_on_a_port_used_by_another_program(db, junk_port, capsys):
    assert run("ui", "--status", "--port", junk_port) == 1
    assert "in use by another program" in capsys.readouterr().out
    assert run("ui", "--stop", "--port", junk_port) == 0
    assert "nothing was stopped" in capsys.readouterr().err
    assert run("ui", "--no-open", "--port", junk_port) == 1
    err = capsys.readouterr().err
    assert "in use by another program" in err and "unexpected" not in err


def test_very_long_numbers_get_normal_errors(db, project_dir, capsys):
    long = "9" * 5000
    for args in ([long], ["wins", long], ["1", long]):
        assert run(*args) == 1
        err = capsys.readouterr().err
        assert "unexpected" not in err and "Traceback" not in err


def test_daily_tasks_cannot_go_to_someday(db):
    p = db.create_project("A")
    d = db.add_task(p["id"], "pills", daily=True)
    with pytest.raises(TaskError, match="daily"):
        db.toggle_someday(d["id"])


def test_closed_pipe_is_quiet(tmp_path):
    import os
    import subprocess
    import sys
    path = tmp_path / "pipe.db"
    store = Store(path)
    p = store.create_project("A")
    # Several hundred KB of output, far more than a pipe holds; one transaction keeps it fast.
    store.db.executemany(
        "INSERT INTO tasks (project_id, title, created_at) VALUES (?, ?, '2026-01-01 00:00:00')",
        [(p["id"], f"task {i} " + "x" * 80) for i in range(3000)],
    )
    store.db.commit()
    store.close()
    env = {**os.environ, "BRAINSTASH_DB": str(path), "NO_COLOR": "1", "COLUMNS": "200"}
    r = subprocess.run(f"{sys.executable} -m brainstash.cli -p A | head -1", shell=True, env=env,
                       capture_output=True, text=True, timeout=60)
    assert r.returncode == 0
    assert "Broken pipe" not in r.stderr and "Traceback" not in r.stderr and "error" not in r.stderr, r.stderr


# ---- regressions: rename -p, git paths, restore, closed output -----------

def test_rename_with_project_option_ignores_other_project_names(db, project_dir, capsys):
    db.create_project("Gardening")
    db.create_project("Alpha")
    assert run("rename", "-p", "Gardening", "Alpha", "Beta") == 0
    assert db.project_by_name("Alpha Beta", exact=True) is not None
    assert db.project_by_name("Alpha", exact=True) is not None, "the other project is untouched"


def test_git_repo_with_undecodable_path_uses_inbox(db, tmp_path, monkeypatch, capsys):
    import os
    import shutil
    import subprocess
    if not shutil.which("git"):
        pytest.skip("git is not installed")
    repo = os.path.join(os.fsencode(str(tmp_path)), b"repo\xfe")
    inner = os.path.join(repo, b"inner")
    os.makedirs(inner)
    subprocess.run([b"git", b"init", b"-q", repo], check=True)
    monkeypatch.chdir(inner)
    assert run("add", "x") == 0
    assert "to Inbox" in capsys.readouterr().out
    assert run("context", "--hook") == 0
    err = capsys.readouterr().err
    assert "unexpected" not in err


def test_leading_zeros_in_numbers(db, project_dir, capsys):
    run("add", "x")
    assert run("0" * 5000 + "1") == 0, "a very long but small id is still task #1"
    assert run("1", "0050") == 0 and db.task(1)["percent"] == 50
    assert run("wins", "0007") == 0
    assert run("done", "9" * 30, "0" * 5000 + "1") == 1
    err = capsys.readouterr().err
    assert "unexpected" not in err and "1 of 2 tasks failed" in err
    assert db.task(1)["completed_at"], "the good id is still done"


def test_daily_task_parked_by_old_data_can_come_back(db):
    p = db.create_project("A")
    d = db.add_task(p["id"], "pills", daily=True)
    db.db.execute("UPDATE tasks SET someday = 1 WHERE id = ?", (d["id"],))
    db.db.commit()
    assert not db.toggle_someday(d["id"])["someday"]
    with pytest.raises(TaskError):
        db.toggle_someday(d["id"])


def test_closed_pipe_does_not_stop_the_work(tmp_path):
    import os
    import subprocess
    import sys
    path = tmp_path / "pipe.db"
    store = Store(path)
    p = store.create_project("A")
    store.db.executemany(
        "INSERT INTO tasks (project_id, title, created_at) VALUES (?, ?, '2026-01-01 00:00:00')",
        [(p["id"], f"task {i} " + "x" * 1900) for i in range(150)],  # about 300 KB of "Done:" lines
    )
    store.db.commit()
    store.close()
    env = {**os.environ, "BRAINSTASH_DB": str(path), "NO_COLOR": "1"}
    ids = " ".join(str(i) for i in range(1, 151))
    r = subprocess.run(f"{sys.executable} -m brainstash.cli done {ids} | head -1", shell=True, env=env,
                       capture_output=True, text=True, timeout=120)
    assert r.returncode == 0 and r.stderr == "", r.stderr
    check = Store(path)
    left = check.db.execute("SELECT count(*) FROM tasks WHERE completed_at IS NULL").fetchone()[0]
    check.close()
    assert left == 0, f"{left} tasks were left undone after the reader went away"


def test_restore_rejects_bad_input(db, frozen):
    p = db.create_project("A")
    t = db.add_task(p["id"], "x")
    db.complete_task(t["id"])
    for args in ((50.5, "2026-06-15 10:00:00", False), (True, None, False), (0, "", False),
                 (10, None, False), (10, "2026-06-16 10:00:00", False), (0, None, "yes"), ("5", None, False)):
        with pytest.raises(TaskError):
            db.restore_task(t["id"], *args)
    open_task = db.add_task(p["id"], "still open")
    with pytest.raises(TaskError, match="not done"):
        db.restore_task(open_task["id"], 0, None, False)
    assert db.restore_task(t["id"], 10, "2026-06-15 10:00:00", True)["someday"] == 1


def test_restore_requires_the_exact_time_layout(db, frozen):
    p = db.create_project("A")
    t = db.add_task(p["id"], "x")
    db.complete_task(t["id"])
    for ts in ("2026-1-1 0:0:0", "2026-01-01   00:00:00", "2026-01-01\t00:00:00", "0001-01-01 00:00:00"):
        with pytest.raises(TaskError, match="must look like"):
            db.restore_task(t["id"], 10, ts, False)
    d = db.add_task(p["id"], "pills", daily=True)
    db.complete_task(d["id"])
    with pytest.raises(TaskError, match="daily"):
        db.restore_task(d["id"], 0, None, False)


def test_wins_with_thousands_of_leading_zeros(db, project_dir, capsys):
    assert run("wins", "0" * 5000 + "7") == 0
    assert "Last 7 days" in capsys.readouterr().out


def test_closed_stdout_is_not_an_error(tmp_path):
    import os
    import subprocess
    import sys
    # No NO_COLOR here: color detection itself must cope with a closed stdout.
    env = {k: v for k, v in os.environ.items() if k not in ("NO_COLOR", "FORCE_COLOR")}
    env["BRAINSTASH_DB"] = str(tmp_path / "c.db")
    r = subprocess.run(f"{sys.executable} -m brainstash.cli add -p A hello >&-", shell=True, env=env,
                       capture_output=True, text=True, timeout=60)
    assert r.returncode == 0 and "unexpected" not in r.stderr and "Traceback" not in r.stderr, r.stderr
    store = Store(tmp_path / "c.db")
    assert store.db.execute("SELECT title FROM tasks").fetchone()[0] == "hello"
    store.close()


def test_parked_daily_task_is_not_counted_as_hidden(db):
    p = db.create_project("A")
    d = db.add_task(p["id"], "pills", daily=True)
    db.db.execute("UPDATE tasks SET someday = 1 WHERE id = ?", (d["id"],))
    db.db.commit()
    assert db.summary(p)["someday"] == 0


def test_full_disk_on_stdout_is_one_clean_error(tmp_path):
    import os
    import subprocess
    import sys
    if not os.path.exists("/dev/full"):
        pytest.skip("no /dev/full on this system")
    env = {**os.environ, "BRAINSTASH_DB": str(tmp_path / "f.db"), "NO_COLOR": "1"}
    r = subprocess.run(f"{sys.executable} -m brainstash.cli add -p A hello >/dev/full", shell=True, env=env,
                       capture_output=True, text=True, timeout=60)
    assert r.returncode == 1
    assert "could not write the output" in r.stderr and "Traceback" not in r.stderr and "Exception ignored" not in r.stderr



# ---- regressions: rename typos, port hints ----------------------------------

def test_rename_typo_in_old_name_stops(db, project_dir, capsys):
    db.create_project("Home")
    db.create_project("House")
    run("add", "x")
    here = str(project_dir.resolve())
    for typo in ("Hom", "Hmoe", "hous"):
        assert run("rename", typo, "Home and garden") == 1, typo
        err = capsys.readouterr().err
        assert "did you mean" in err and "quote all the words as one name" in err, err
    assert db.project_by_path(here)["name"] == "myapp", "nothing was renamed"
    assert {r["name"] for r in db.db.execute("SELECT name FROM projects")} == {"Home", "House", "myapp"}


def test_rename_with_unrelated_first_word_still_renames_this_project(db, project_dir, capsys):
    db.create_project("Home")
    run("add", "x")
    assert run("rename", "My", "App") == 0
    assert db.project_by_path(str(project_dir.resolve()))["name"] == "My App"


def test_rename_exact_old_name_still_works(db, project_dir, capsys):
    db.create_project("Home")
    assert run("rename", "home", "Home", "and", "garden") == 0
    assert db.project_by_name("Home and garden", exact=True) is not None


def test_ui_hints_keep_a_non_default_port(db, capsys, monkeypatch):
    monkeypatch.setattr(cli, "port_busy", lambda port: False)
    monkeypatch.setattr(cli, "server_info", lambda port: None)
    assert run("ui", "--status", "--port", "18999") == 1
    assert "Start it with: stash ui --port 18999" in capsys.readouterr().out
    assert run("ui", "--status") == 1
    out = capsys.readouterr().out
    assert "Start it with: stash ui" in out and "--port" not in out, "no --port for the default"
    info = {"app": "brainstash", "pid": 1, "started_at": "x", "version": cli.VERSION, "db": "/tmp/t.db"}
    monkeypatch.setattr(cli, "server_info", lambda port: info)
    assert run("ui", "--status", "--port", "18999") == 0
    assert "stash ui --stop --port 18999" in capsys.readouterr().out
    monkeypatch.setattr(cli, "ping", lambda port: True)
    assert run("ui", "--no-open", "--port", "18999") == 0
    assert "Stop it with: stash ui --stop --port 18999" in capsys.readouterr().out


def test_rename_typo_of_a_word_inside_a_longer_name_stops(db, project_dir, capsys):
    db.create_project("Home and garden")
    db.create_project("Side project")
    run("add", "x")
    for args in (("Hoem", "Yard"), ("Sdie", "project", "Yard"), ("project", "Yard")):
        assert run("rename", *args) == 1, args
        assert "did you mean" in capsys.readouterr().err
    assert db.project_by_path(str(project_dir.resolve()))["name"] == "myapp"


def test_rename_short_or_unrelated_words_are_not_near_misses(db, project_dir, capsys):
    for name in ("Me", "Go", "X", "AI", "Newsletter"):
        db.create_project(name)
    run("add", "x")
    here = str(project_dir.resolve())
    for args, expected in ((("My", "App"), "My App"), (("A", "Thing"), "A Thing"),
                           (("To", "Do"), "To Do"), (("New", "Thing"), "New Thing")):
        assert run("rename", *args) == 0, args
        assert db.project_by_path(here)["name"] == expected


def test_rename_near_miss_outside_a_project_has_no_quote_hint(db, project_dir, monkeypatch, capsys):
    db.create_project("Home")
    monkeypatch.chdir(project_dir.parent.parent)  # the home folder: not a project
    assert run("rename", "Hom", "Garden") == 1
    err = capsys.readouterr().err
    assert 'did you mean "Home"' in err and "quote" not in err



# ---- regressions: dashboard version ----------------------------------------

def test_dashboard_header_shows_the_running_version(server):
    from brainstash import __version__
    with urllib.request.urlopen(server + "/") as r:
        page = r.read().decode()
    assert f'<span class="ver" title="Version of the running dashboard">(v{__version__})</span>' in page
    assert "__BRAINSTASH_VERSION__" not in page


def old_dashboard(monkeypatch, version):
    """Pretend a dashboard from `version` runs until it is asked to stop."""
    state = {"running": True, "stopped": 0, "started": 0}
    info = {"app": "brainstash", "pid": 4242, "started_at": "x", "version": version, "db": "/tmp/t.db"}
    monkeypatch.setattr(cli, "server_info", lambda port: dict(info, version=version if state["started"] == 0 else cli.VERSION)
                        if state["running"] else None)
    monkeypatch.setattr(cli, "ping", lambda port: state["running"])
    monkeypatch.setattr(cli, "port_busy", lambda port: state["running"])

    def stop(port):
        state["running"] = False
        state["stopped"] += 1
        return True

    class FakePopen:
        def __init__(self, *a, **k):
            state["running"] = True
            state["started"] += 1
    monkeypatch.setattr(cli, "stop_dashboard", stop)
    monkeypatch.setattr(cli.subprocess, "Popen", FakePopen)
    return state


def test_ui_restarts_a_dashboard_from_another_version(db, monkeypatch, capsys):
    state = old_dashboard(monkeypatch, "26.1.1")
    assert run("ui", "--no-open", "--port", "18999") == 0
    out = capsys.readouterr().out
    assert state["stopped"] == 1 and state["started"] == 1
    assert f"Restarted the dashboard: it was running 26.1.1, now {cli.VERSION}" in out


def test_ui_leaves_a_current_dashboard_alone(db, monkeypatch, capsys):
    state = old_dashboard(monkeypatch, cli.VERSION)
    assert run("ui", "--no-open", "--port", "18999") == 0
    assert state["stopped"] == 0 and state["started"] == 0
    assert "Restarted" not in capsys.readouterr().out


def test_ui_reports_a_dashboard_that_will_not_stop(db, monkeypatch, capsys):
    old_dashboard(monkeypatch, "26.1.1")
    monkeypatch.setattr(cli, "stop_dashboard", lambda port: False)
    assert run("ui", "--no-open", "--port", "18999") == 1
    assert "runs 26.1.1" in capsys.readouterr().err


def test_ui_status_warns_about_a_version_mismatch(db, monkeypatch, capsys):
    old_dashboard(monkeypatch, "26.1.1")
    assert run("ui", "--status", "--port", "18999") == 0
    err = capsys.readouterr().err
    assert f"this dashboard runs 26.1.1 but stash is {cli.VERSION}" in err and "stash ui --port 18999" in err


# ---- status ------------------------------------------------------------------

def no_dashboard(monkeypatch):
    monkeypatch.setattr(cli, "server_info", lambda port: None)
    monkeypatch.setattr(cli, "port_busy", lambda port: False)


def test_ping_reports_the_server_python(server):
    import platform
    with urllib.request.urlopen(server + "/api/ping") as r:
        info = json.load(r)
    assert info["python"] == platform.python_version() and info["python_path"]


def test_ui_status_shows_the_dashboard_python(db, monkeypatch, capsys):
    info = {"app": "brainstash", "pid": 7, "started_at": "x", "version": cli.VERSION, "db": "/tmp/t.db",
            "python": "3.14.10", "python_path": "/opt/py/bin/python"}
    monkeypatch.setattr(cli, "server_info", lambda port: info)
    assert run("ui", "--status", "--port", "18999") == 0
    assert "Python        3.14.10  (/opt/py/bin/python)" in capsys.readouterr().out
    del info["python"]  # a dashboard from before this field existed
    assert run("ui", "--status", "--port", "18999") == 0
    assert "Python" not in capsys.readouterr().out


def test_status_without_data_or_dashboard(tmp_path, monkeypatch, capsys):
    import platform
    no_dashboard(monkeypatch)
    path = tmp_path / "none" / "tasks.db"
    monkeypatch.setenv("BRAINSTASH_DB", str(path))
    assert run("status") == 0, "a stopped dashboard is not an error"
    out = capsys.readouterr().out
    assert out.startswith("\n") and f"stash {cli.VERSION}" in out
    assert f"Python        {platform.python_version()}" in out
    assert "not created yet" in out and "No dashboard is running on port 8765" in out
    assert not path.parent.exists(), "status never creates the data file"


def test_status_counts_and_running_dashboard(db, monkeypatch, capsys):
    p = db.create_project("Home")
    db.add_task(p["id"], "water")
    db.add_task(p["id"], "pills", daily=True)
    db.complete_task(db.add_task(p["id"], "done one")["id"])
    info = {"app": "brainstash", "pid": 7, "started_at": "x", "version": cli.VERSION, "db": str(db.path),
            "python": "3.14.10", "python_path": "/opt/py/bin/python"}
    monkeypatch.setattr(cli, "server_info", lambda port: info)
    assert run("status", "--port", "18999") == 0
    out = capsys.readouterr().out
    assert "(1 project, 1 open task, 1 daily)" in out
    assert "Dashboard is running at http://127.0.0.1:18999/" in out and "Process id    7" in out


def test_status_describes_how_stash_was_installed(monkeypatch):
    import importlib.metadata

    class Dist:
        def __init__(self, raw):
            self.raw = raw

        def read_text(self, name):
            return self.raw

    cases = [
        ('{"url": "file:///home/x/code/brainstash", "dir_info": {"editable": true}}', "editable, from /home/x/code/brainstash"),
        ('{"url": "https://github.com/tlzkite/brainstash", "vcs_info": {"vcs": "git", "commit_id": "839a32f0123"}}',
         "from https://github.com/tlzkite/brainstash at commit 839a32f"),
        ('{"url": "https://github.com/tlzkite/brainstash", "vcs_info": {"vcs": "git", "commit_id": "0eb27c7aa", '
         '"requested_revision": "0eb27c7"}}', "pinned to 0eb27c7"),
        (None, "from a package index"),
    ]
    for raw, expected in cases:
        monkeypatch.setattr(importlib.metadata, "distribution", lambda name, raw=raw: Dist(raw))
        assert expected in cli.install_source(), raw

    def missing(name):
        raise importlib.metadata.PackageNotFoundError(name)
    monkeypatch.setattr(importlib.metadata, "distribution", missing)
    assert "source folder" in cli.install_source()



def test_status_counts_skip_someday_and_archived(db, monkeypatch, capsys):
    no_dashboard(monkeypatch)
    live = db.create_project("Live")
    db.add_task(live["id"], "open one")
    db.toggle_someday(db.add_task(live["id"], "parked")["id"])
    gone = db.create_project("Gone")
    db.add_task(gone["id"], "in an archived project")
    db.add_task(gone["id"], "archived daily", daily=True)
    db.set_archived(gone["id"], True)
    assert run("status") == 0
    assert "(1 project, 1 open task, 0 daily)" in capsys.readouterr().out


def test_status_opens_the_data_file_read_only(db, monkeypatch, capsys):
    import sqlite3
    no_dashboard(monkeypatch)
    db.create_project("Home")
    before = (db.path.stat().st_mtime_ns, db.path.read_bytes())
    opened = []
    real_connect = sqlite3.connect

    def spy(target, *a, **k):
        opened.append((str(target), k.get("uri")))
        return real_connect(target, *a, **k)
    monkeypatch.setattr(cli.sqlite3, "connect", spy)
    assert run("status") == 0
    assert "(1 project, 0 open tasks, 0 daily)" in capsys.readouterr().out
    # SQLite quietly falls back to read-only on a protected file, so check the open itself.
    assert opened and all(uri and t.endswith("?mode=ro") for t, uri in opened), opened
    assert (db.path.stat().st_mtime_ns, db.path.read_bytes()) == before, "the data file was not touched"


def test_status_survives_odd_install_records(monkeypatch):
    import importlib.metadata

    class Dist:
        def __init__(self, raw):
            self.raw = raw

        def read_text(self, name):
            return self.raw

    for raw in ("[1, 2]", '{"url": 5}', '{"url": "file:///x", "dir_info": "no"}',
                '{"url": "https://h/r", "vcs_info": {"commit_id": 7}}', "not json", '"just a string"'):
        monkeypatch.setattr(importlib.metadata, "distribution", lambda name, raw=raw: Dist(raw))
        assert isinstance(cli.install_source(), str), raw
    tracked = '{"url": "https://h/r", "vcs_info": {"commit_id": "839a32f0", "requested_revision": "main"}}'
    monkeypatch.setattr(importlib.metadata, "distribution", lambda name: Dist(tracked))
    assert cli.install_source() == "from https://h/r at commit 839a32f (tracking main)"


# ---- regressions: Undo after done uses the server's record ------------------

def action(server, **payload):
    return raw(server + "/api/action", json.dumps(payload).encode())


def test_undo_keeps_a_terminal_change_the_page_had_not_seen(server, db):
    from brainstash import server as srv
    srv.UNDO.clear()
    p = db.create_project("Home")
    t = db.add_task(p["id"], "paint the fence")
    page_copy = {"value": 0, "started_at": None, "someday": False}  # what the page drew earlier
    db.set_percent(t["id"], 50)  # a change from the terminal the page has not shown yet
    started = db.task(t["id"])["started_at"]
    assert action(server, op="done", id=t["id"])[0] == 200
    status, _ = action(server, op="restore", id=t["id"], **page_copy)
    assert status == 200
    after = db.task(t["id"])
    assert after["percent"] == 50 and after["started_at"] == started and after["completed_at"] is None


def test_undo_refuses_when_the_task_changed_after_done(server, db):
    from brainstash import server as srv
    srv.UNDO.clear()
    p = db.create_project("Home")
    t = db.add_task(p["id"], "x")
    action(server, op="done", id=t["id"])
    db.reopen_task(t["id"])
    db.complete_task(t["id"])  # finished again from the terminal, within the same second
    status, body = action(server, op="restore", id=t["id"], value=0, started_at=None, someday=False)
    assert status == 400 and "changed after it was marked done" in body["error"]
    assert db.task(t["id"])["completed_at"], "the newer done stands"


def test_undo_without_a_server_record_uses_the_page_values(server, db):
    from brainstash import server as srv
    p = db.create_project("Home")
    t = db.add_task(p["id"], "x")
    action(server, op="done", id=t["id"])
    srv.UNDO.clear()  # as after a dashboard restart
    status, _ = action(server, op="restore", id=t["id"], value=0, started_at=None, someday=True)
    assert status == 200 and db.task(t["id"])["someday"] == 1


def test_daily_check_in_and_repeat_done_leave_no_record(server, db):
    from brainstash import server as srv
    srv.UNDO.clear()
    p = db.create_project("Home")
    d = db.add_task(p["id"], "pills", daily=True)
    action(server, op="done", id=d["id"])
    t = db.add_task(p["id"], "x")
    db.complete_task(t["id"])
    action(server, op="done", id=t["id"])  # already done: nothing to undo to
    assert d["id"] not in srv.UNDO and t["id"] not in srv.UNDO



def test_help_lines_fit_in_100_columns(monkeypatch, capsys):
    # The default data location (shown as ~/.local/share/...), since a long custom path
    # in BRAINSTASH_DB is the user's own choice and can be any length.
    monkeypatch.delenv("BRAINSTASH_DB")
    monkeypatch.delenv("XDG_DATA_HOME")
    assert run("--help") == 0
    wide = [line for line in capsys.readouterr().out.splitlines() if len(line) > 100]
    assert wide == [], wide


def test_context_is_silent_in_an_archived_project_folder(db, project_dir, capsys):
    run("add", "x")
    p = db.project_by_path(str(project_dir.resolve()))
    db.set_archived(p["id"], True)
    capsys.readouterr()
    assert run("context", "--hook") == 0
    assert capsys.readouterr().out == ""


def test_undo_record_moves_to_newest_when_marked_again(server, db):
    from brainstash import server as srv
    srv.UNDO.clear()
    p = db.create_project("Home")
    a, b = db.add_task(p["id"], "a"), db.add_task(p["id"], "b")
    action(server, op="done", id=a["id"])
    action(server, op="done", id=b["id"])
    action(server, op="restore", id=a["id"], value=0, started_at=None, someday=False)
    action(server, op="done", id=a["id"])
    assert list(srv.UNDO) == [b["id"], a["id"]]


def count(db, sql, *args):
    return db.db.execute(sql, args).fetchone()[0]


def test_a_retried_add_with_the_same_id_is_saved_once(server, db):
    p = db.create_project("Home")
    for _ in range(2):  # the reply to the first try was lost, so the page sends it again
        assert action(server, op="add", project_id=p["id"], title="buy milk", request_id="r-1")[0] == 200
    assert count(db, "SELECT COUNT(*) FROM tasks WHERE title = ?", "buy milk") == 1
    # A new add of the same text has a new id, so it is a second task on purpose.
    assert action(server, op="add", project_id=p["id"], title="buy milk", request_id="r-2")[0] == 200
    assert action(server, op="add", project_id=p["id"], title="buy milk")[0] == 200  # no id: as before
    assert count(db, "SELECT COUNT(*) FROM tasks WHERE title = ?", "buy milk") == 3


def test_a_failed_add_does_not_use_up_its_id(server, db):
    p = db.create_project("Home")
    status, body = action(server, op="add", project_id=p["id"], title="x" * 5000, request_id="r-3")
    assert status == 400 and "too long" in body["error"]
    assert action(server, op="add", project_id=p["id"], title="short", request_id="r-3")[0] == 200
    assert count(db, "SELECT COUNT(*) FROM tasks WHERE title = ?", "short") == 1


def test_a_retried_area_with_the_same_id_is_created_once(server, db):
    for _ in range(2):
        assert action(server, op="create_area", name="Errands", request_id="a-1")[0] == 200
    assert count(db, "SELECT COUNT(*) FROM projects WHERE name = ?", "Errands") == 1


@pytest.mark.parametrize("rid", ["", 5, "x" * 101])
def test_a_bad_request_id_is_refused(server, db, rid):
    p = db.create_project("Home")
    status, body = action(server, op="add", project_id=p["id"], title="t", request_id=rid)
    assert status == 400 and "request_id" in body["error"]
    assert count(db, "SELECT COUNT(*) FROM tasks") == 0


def test_a_request_id_counts_only_for_its_own_op_and_for_a_while(server, db, monkeypatch):
    from brainstash import server as srv
    p = db.create_project("Home")
    assert action(server, op="add", project_id=p["id"], title="t1", request_id="same")[0] == 200
    assert action(server, op="create_area", name="Garden", request_id="same")[0] == 200
    assert count(db, "SELECT COUNT(*) FROM projects WHERE name = ?", "Garden") == 1
    clock = [srv.time.monotonic() + srv.ADDED_TTL + 1]
    monkeypatch.setattr(srv.time, "monotonic", lambda: clock[0])
    assert action(server, op="add", project_id=p["id"], title="t1", request_id="same")[0] == 200
    assert count(db, "SELECT COUNT(*) FROM tasks WHERE title = ?", "t1") == 2


def test_unstart_clears_the_start_and_progress(db, capsys):
    p = db.create_project("Home")
    t = db.add_task(p["id"], "paint")
    db.set_percent(t["id"], 50)
    assert cli.main(["unstart", str(t["id"])]) == 0
    out = capsys.readouterr().out
    assert "back to not started" in out and "50%" in out
    row = db.task(t["id"])
    assert row["started_at"] is None and row["percent"] == 0 and row["completed_at"] is None


def test_unstart_refuses_daily_done_and_unstarted_tasks(db, capsys):
    p = db.create_project("Home")
    daily = db.add_task(p["id"], "pills", daily=True)
    done = db.add_task(p["id"], "done one")
    db.complete_task(done["id"])
    fresh = db.add_task(p["id"], "fresh")
    for tid, msg in [(daily["id"], "daily"), (done["id"], "reopen it first"), (fresh["id"], "not started")]:
        assert cli.main(["unstart", str(tid)]) == 1
        assert msg in capsys.readouterr().err
    assert db.task(done["id"])["completed_at"] is not None


def test_dashboard_unstart_undo_puts_the_exact_start_back(server, db):
    from brainstash import server as srv
    srv.UNSTARTED.clear()
    p = db.create_project("Home")
    t = db.add_task(p["id"], "paint")
    db.set_percent(t["id"], 25)
    before = db.task(t["id"])
    assert action(server, op="unstart", id=t["id"])[0] == 200
    assert db.task(t["id"])["started_at"] is None
    assert action(server, op="undo_unstart", id=t["id"])[0] == 200
    row = db.task(t["id"])
    assert row["started_at"] == before["started_at"] and row["percent"] == 25
    status, body = action(server, op="undo_unstart", id=t["id"])  # the record is used up
    assert status == 400 and body["error"] == f"Nothing to undo for #{t['id']}"


def test_dashboard_unstart_undo_leaves_a_newer_start_alone(server, db):
    from brainstash import server as srv
    srv.UNSTARTED.clear()
    p = db.create_project("Home")
    t = db.add_task(p["id"], "paint")
    db.start_task(t["id"])
    action(server, op="unstart", id=t["id"])
    db.set_percent(t["id"], 50)  # started again from the terminal meanwhile
    status, body = action(server, op="undo_unstart", id=t["id"])
    assert status == 400 and "changed after" in body["error"]
    assert db.task(t["id"])["percent"] == 50


def test_ui_restart_restarts_a_current_dashboard(db, monkeypatch, capsys):
    state = old_dashboard(monkeypatch, cli.VERSION)
    assert run("ui", "--restart", "--no-open", "--port", "18999") == 0
    out = capsys.readouterr().out
    assert state["stopped"] == 1 and state["started"] == 1
    assert "Restarted the dashboard.\n" in out


def test_ui_restart_with_nothing_running_starts_one(db, monkeypatch, capsys):
    state = old_dashboard(monkeypatch, cli.VERSION)
    state["running"] = False
    assert run("ui", "--restart", "--no-open", "--port", "18999") == 0
    cap = capsys.readouterr()
    assert state["stopped"] == 0 and state["started"] == 1
    assert "no dashboard was running" in cap.err and "Restarted" not in cap.out


@pytest.mark.parametrize("other", ["--stop", "--status", "--foreground"])
def test_ui_restart_refuses_other_modes(db, monkeypatch, capsys, other):
    state = old_dashboard(monkeypatch, cli.VERSION)
    assert run("ui", "--restart", other, "--port", "18999") == 1
    assert "cannot be combined" in capsys.readouterr().err
    assert state["stopped"] == 0 and state["started"] == 0


def test_schema_3_adds_a_change_counter_to_existing_tasks(tmp_path):
    import sqlite3
    from brainstash.db import SCHEMA, MIGRATIONS, SCHEMA_VERSION
    path = tmp_path / "v2.db"
    old = sqlite3.connect(path)
    old.executescript(SCHEMA)
    for v in (1, 2):
        MIGRATIONS[v](old)
    old.execute("PRAGMA user_version = 2")
    old.execute("INSERT INTO projects (name, name_key, created_at) VALUES ('Home', 'home', '2026-01-01 00:00:00')")
    old.execute("INSERT INTO tasks (project_id, title, created_at) VALUES (1, 'old task', '2026-01-01 00:00:00')")
    old.commit()
    old.close()
    s = Store(path)
    assert s.db.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    assert s.task(1)["rev"] == 0 and s.task(1)["title"] == "old task"
    s.start_task(1)
    assert s.task(1)["rev"] == 1
    s.close()


def test_rev_counts_state_changes_only(db):
    p = db.create_project("Home")
    q = db.create_project("Work")
    t = db.add_task(p["id"], "x")
    assert db.task(t["id"])["rev"] == 0
    db.edit_task(t["id"], "renamed")
    db.move_task(t["id"], q["id"])
    assert db.task(t["id"])["rev"] == 0  # text and project are not state
    db.set_percent(t["id"], 50)
    rev = db.task(t["id"])["rev"]
    assert rev > 0
    db.start_task(t["id"])  # already started: nothing changes
    db.set_percent(t["id"], 50)
    assert db.task(t["id"])["rev"] == rev
    db.complete_task(t["id"])
    db.complete_task(t["id"])  # already done: nothing changes
    assert db.task(t["id"])["rev"] == rev + 1


def test_undo_still_works_after_a_title_edit(server, db):
    from brainstash import server as srv
    srv.UNDO.clear()
    p = db.create_project("Home")
    t = db.add_task(p["id"], "x")
    db.set_percent(t["id"], 25)
    action(server, op="done", id=t["id"])
    db.edit_task(t["id"], "x, reworded")
    status, _ = action(server, op="restore", id=t["id"], value=0, started_at=None, someday=False)
    row = db.task(t["id"])
    assert status == 200 and row["completed_at"] is None and row["percent"] == 25


def test_unstart_undo_refuses_after_a_start_and_unstart_from_the_terminal(server, db):
    from brainstash import server as srv
    srv.UNSTARTED.clear()
    p = db.create_project("Home")
    t = db.add_task(p["id"], "paint")
    db.set_percent(t["id"], 75)
    action(server, op="unstart", id=t["id"])
    db.start_task(t["id"])
    db.set_percent(t["id"], 60)
    db.unstart_task(t["id"])  # looks the same as after the dashboard's unstart
    status, body = action(server, op="undo_unstart", id=t["id"])
    assert status == 400 and "changed after" in body["error"]
    assert db.task(t["id"])["started_at"] is None


def test_undo_refuses_when_the_task_number_went_to_a_new_task(server, db, monkeypatch):
    from datetime import datetime
    from brainstash import db as dbmod
    from brainstash import server as srv
    srv.UNDO.clear()
    moment = [datetime(2026, 6, 15, 12, 0, 0)]
    monkeypatch.setattr(dbmod, "clock", lambda: moment[0])
    p = db.create_project("Home")
    t = db.add_task(p["id"], "old")
    action(server, op="done", id=t["id"])
    db.delete_task(t["id"])
    moment[0] = datetime(2026, 6, 15, 12, 0, 5)
    new = db.add_task(p["id"], "brand new task")
    assert new["id"] == t["id"]  # the number is reused
    db.complete_task(new["id"])
    status, body = action(server, op="restore", id=t["id"], value=0, started_at=None, someday=False)
    assert status == 400 and "changed after" in body["error"]
    assert db.task(new["id"])["completed_at"] is not None


def test_status_shows_the_schema(tmp_path, monkeypatch, capsys):
    import sqlite3
    from brainstash.db import SCHEMA_VERSION
    no_dashboard(monkeypatch)
    path = tmp_path / "tasks.db"
    monkeypatch.setenv("BRAINSTASH_DB", str(path))
    run("status")
    assert f"Schema        none yet; this version writes schema {SCHEMA_VERSION}" in capsys.readouterr().out
    Store(path).close()
    run("status")
    assert f"Schema        {SCHEMA_VERSION}\n" in capsys.readouterr().out
    for v, expected in [(SCHEMA_VERSION - 1, f"upgraded to {SCHEMA_VERSION} the next time"),
                        (SCHEMA_VERSION + 1, "newer than this version reads")]:
        c = sqlite3.connect(path)
        c.execute(f"PRAGMA user_version = {v}")
        c.close()
        run("status")
        assert expected in capsys.readouterr().out
    c = sqlite3.connect(path)
    assert c.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION + 1, "status never changes the file"
    c.close()


def test_reopen_puts_back_the_state_from_before_done(db):
    p = db.create_project("Home")
    fresh = db.add_task(p["id"], "never started")
    db.complete_task(fresh["id"])
    t = db.reopen_task(fresh["id"])
    assert t["percent"] == 0 and t["started_at"] is None and t["completed_at"] is None
    parked = db.add_task(p["id"], "parked")
    db.toggle_someday(parked["id"])
    db.set_percent(parked["id"], 100)  # 100% is done too
    t = db.reopen_task(parked["id"])
    assert t["someday"] == 1 and t["percent"] == 0
    half = db.add_task(p["id"], "half")
    db.set_percent(half["id"], 40)
    started = db.task(half["id"])["started_at"]
    db.complete_task(half["id"])
    db.complete_task(half["id"])  # already done: the saved state stays
    t = db.reopen_task(half["id"])
    assert t["percent"] == 40 and t["started_at"] == started
    assert t["prev_percent"] is None, "the saved state is used up"


def test_reopen_of_a_task_done_before_the_state_was_saved_goes_to_75(db):
    p = db.create_project("Home")
    t = db.add_task(p["id"], "old")
    db.complete_task(t["id"])
    db.db.execute("UPDATE tasks SET prev_percent = NULL, prev_started_at = NULL, prev_someday = NULL")
    db.db.commit()
    t = db.reopen_task(t["id"])
    assert t["percent"] == 75 and t["started_at"] is not None


def test_leaving_done_any_other_way_clears_the_saved_state(server, db):
    from brainstash import server as srv
    srv.UNDO.clear()
    p = db.create_project("Home")
    t = db.add_task(p["id"], "x")
    db.set_percent(t["id"], 40)
    db.complete_task(t["id"])
    db.set_percent(t["id"], 30)  # reopened by setting a percent
    assert db.task(t["id"])["prev_percent"] is None
    db.complete_task(t["id"])
    assert db.task(t["id"])["prev_percent"] == 30
    assert action(server, op="restore", id=t["id"], value=0, started_at=None, someday=False)[0] == 200
    assert db.task(t["id"])["prev_percent"] is None


def test_cli_reopen_says_what_it_put_back(db, capsys):
    p = db.create_project("Home")
    t = db.add_task(p["id"], "paint")
    db.set_percent(t["id"], 40)
    db.complete_task(t["id"])
    assert cli.main(["reopen", str(t["id"])]) == 0
    assert "back to 40%, started, as before it was done" in capsys.readouterr().out
    db.complete_task(t["id"])
    db.db.execute("UPDATE tasks SET prev_percent = NULL")
    db.db.commit()
    assert cli.main(["reopen", str(t["id"])]) == 0
    assert "at 75%: it was done before stash saved its earlier state" in capsys.readouterr().out


def test_dashboard_reopen_puts_back_the_earlier_percent(server, db):
    p = db.create_project("Home")
    t = db.add_task(p["id"], "x")
    db.set_percent(t["id"], 25)
    action(server, op="done", id=t["id"])
    assert action(server, op="reopen", id=t["id"])[0] == 200
    assert db.task(t["id"])["percent"] == 25


def test_schema_4_keeps_done_tasks_and_saves_nothing_for_them(tmp_path):
    import sqlite3
    from brainstash.db import SCHEMA, MIGRATIONS
    path = tmp_path / "v3.db"
    old = sqlite3.connect(path)
    old.executescript(SCHEMA)
    for v in (1, 2, 3):
        MIGRATIONS[v](old)
    old.execute("PRAGMA user_version = 3")
    old.execute("INSERT INTO projects (name, name_key, created_at) VALUES ('Home', 'home', '2026-01-01 00:00:00')")
    old.execute("INSERT INTO tasks (project_id, title, percent, created_at, started_at, completed_at)"
                " VALUES (1, 'done long ago', 100, '2026-01-01 00:00:00', '2026-01-01 00:00:00', '2026-01-02 00:00:00')")
    old.commit()
    old.close()
    s = Store(path)
    assert s.db.execute("PRAGMA user_version").fetchone()[0] == 4
    assert s.task(1)["prev_percent"] is None and s.task(1)["completed_at"] == "2026-01-02 00:00:00"
    assert s.reopen_task(1)["percent"] == 75
    s.close()


def test_someday_choice_made_while_done_survives_reopen(db, capsys):
    p = db.create_project("Home")
    t = db.add_task(p["id"], "x")
    db.set_percent(t["id"], 20)
    db.complete_task(t["id"])
    db.toggle_someday(t["id"])  # parked while done
    assert cli.main(["reopen", str(t["id"])]) == 0
    row = db.task(t["id"])
    assert row["someday"] == 1 and row["percent"] == 20
    assert "back to 20%, started, in Someday, as before it was done" in capsys.readouterr().out


def test_state_payload_leaves_out_bookkeeping_columns(server, db):
    p = db.create_project("Home")
    db.complete_task(db.add_task(p["id"], "x")["id"])
    status, body = raw(server + "/api/state", method="GET")
    text = json.dumps(body)
    assert status == 200 and '"title": "x"' in text
    assert "prev_percent" not in text and '"rev"' not in text
