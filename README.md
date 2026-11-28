# brainstash

A place to put things so your brain doesn't have to hold them.

brainstash is a task tracker for your coding projects and the rest of your life. The
`stash` command captures tasks from wherever you already are in the terminal, and
`stash ui` opens a calm browser dashboard for the big picture.

It was built for an ADHD brain, so the design rules are simple:

- Capturing a task takes seconds. The folder you are in is the project, so there is
  nothing to pick.
- Nothing nags. A project you have not touched in a while is "Resting", not overdue.
- Daily habits show "5 of the last 7 days" instead of a streak you can break.
- Wins stay visible: what you finished this week is always on screen.
- Parking a task in Someday gets it off your list without deleting it.

![Overview in light mode](docs/overview-light.png)

![A project in dark mode, with a task's menu open](docs/project-dark.png)

## Install

Requires Python 3.14 or newer and [uv](https://docs.astral.sh/uv/). There are no other
dependencies.

```
uv tool install git+https://github.com/tlzkite/brainstash
```

This puts `stash` on your PATH, plus `t` as a one-letter alias for the same
command (every example below works with either). If `stash` then gives "command not
found", uv's tool folder (usually `~/.local/bin`) is not on your PATH yet; uv prints a
warning about it during the install. Run `uv tool update-shell`, then open a new
terminal. If you already have a `t` command or
shell alias, whichever comes first on your PATH (or the alias) wins; `stash` always
works.

### Install from source (to change the code)

If you want to modify brainstash, clone it and install it in editable mode. Your
changes to the source then take effect immediately, with no reinstall:

```
git clone https://github.com/tlzkite/brainstash
cd brainstash
uv tool install --editable .
```

### Upgrade

```
uv tool upgrade brainstash
```

If you installed version 26.11.1 or earlier, that upgrade fails once with a Python
version error, because brainstash now needs Python 3.14 or newer. Upgrade that one
time with:

```
uv tool upgrade --python 3.14 brainstash
```

After that, the plain command works. `stash -v` shows the version you have. Your
tasks are kept: they live in the data file (see Data below), not in the tool's
install folder. A new version may upgrade the data file the first time it opens it;
older versions then refuse to open that file, so upgrade every install that uses it.
A dashboard that was already running keeps the old version until the next `stash ui`,
which restarts it on the new one; if the new version upgraded the data file, the old
dashboard shows an error until then.

### Uninstall

Stop the dashboard first, since it keeps running in the background after an
uninstall, then remove the tool:

```
stash ui --stop
uv tool uninstall brainstash
```

Use `stash ui --stop --port N` if you started the dashboard on another port. This
removes `stash` and `t` but keeps your tasks. To delete them too, remove the data
folder, `~/.local/share/brainstash` (or wherever `BRAINSTASH_DB` points). If you set
up the session-start hook described below, remove it from your settings as well.

## Quick start

```
cd ~/code/my-project
stash add fix the login bug     # logged, timestamped; quotes are optional
stash start 1                   # started timestamp
stash 1 50                      # 50% complete
stash done 1                    # completed timestamp
stash                           # what's open here
stash ui                        # the dashboard, at http://127.0.0.1:8765
```

Options such as `-p` or `-d` go before the task text. Once the text starts, everything
after it is text, so `stash add use the -p flag` stores exactly that. With `edit`,
everything after the ID is text.

Plain words need no quotes, but the shell acts on some characters before stash ever
sees them: `?`, `*` and `[ ]` are wildcards, `>` and `<` redirect, `|`, `&` and `;`
split the command, `$`, `!` and backticks expand, `#` can start a comment, `( )` and `~`
are shell syntax, a backslash escapes the next character, and `'` and `"` open quotes.
When the text has any of these, wrap it in single quotes:

```
stash add 'why is it slow?'
stash add "fix the user's login"   # double quotes for an apostrophe; $ and ! still expand
stash add -- -v flag is broken     # -- when the text starts with a dash
```

## Projects and areas

- Folder projects: the git repo (or folder) you are in is the project. The first
  `stash add` there creates it, named after the folder, and running `stash` from any
  subfolder finds it. A git repo at your home folder (for example, for dotfiles) is
  ignored for this, so folders under home still become their own projects.
- Renaming: `stash rename My App` (or click the name in the dashboard) changes only
  the display name of this folder's project. The folder link stays. To rename another
  project, give its exact current name first: `stash rename Home "Home and garden"`
  (quote a name that has spaces). If the first word looks like a typo or a shortened
  form of another project's name, or of a word in it (archived projects included), such
  as `stash rename Hom "Home and garden"`, stash stops and names the project it thinks
  you meant instead of guessing. To rename this folder's project to all the words,
  quote them as one name: `stash rename "Hom Home"`. Words under three letters never
  count as a near miss.
  With `-p`, every word is the new name: `stash rename -p Home Home and garden`. If you
  move the folder, run `stash link "My App"` inside the new location.
- Areas: projects with no folder, for everything that is not code, such as Home or
  Self-care. Use `-p NAME` with any command. Partial names work (they skip archived
  projects, which match only by exact name), and `stash add -p NAME` creates the area
  if it does not exist yet. Commands that change a project itself need its exact name,
  so a partial name never hits the wrong one: `rename` and `archive` (as an argument
  or with `-p`) and `link NAME`.
- Inbox: `stash add` from your home folder or `/` lands here. So does `stash add` from
  a folder that would become a new project (the git root, or the folder itself) when
  that folder's path is not valid UTF-8 text, since such a path cannot be stored.
  Subfolders of an existing project still use that project.

## Daily tasks

```
stash add -p self-care -d Take meds
stash add -p self-care -d Walk 10 minutes
stash today                     # all daily items, everywhere
stash done ID                   # checked off for today; resets tomorrow
```

Use the ID that `stash add` printed (`Added daily task #12 ...`) or that `stash today`
shows. Task numbers count across all projects and areas, so yours will differ.

## Commands

| Command | What it does |
|---|---|
| `stash` | Open tasks for this folder's project, or an overview elsewhere |
| `stash add TEXT` | Add a task (`-d` for daily, `-p NAME` for another project or area) |
| `stash start ID [ID...]` | Mark tasks as started |
| `stash unstart ID [ID...]` | Set started tasks back to not started; clears the start time and percent |
| `stash ID PERCENT` | Set percent complete; 100 marks it done |
| `stash done ID [ID...]` | Finish tasks, or check off a daily task for today (alias: `finish`, `x`) |
| `stash reopen ID [ID...]` | Undo done; the task gets back its percent, start, and someday from before it was done, and a daily task is unchecked for today (alias: `undo`) |
| `stash ID` | Every timestamp for one task |
| `stash edit ID TEXT` | Change a task's text (everything after ID is text) |
| `stash mv ID PROJECT` | Move a task to another project or area (alias: `move`) |
| `stash someday ID [ID...]` | Park a task in Someday, or bring it back (not daily tasks) |
| `stash rm ID [ID...]` | Delete a task (alias: `delete`) |
| `stash today` | Daily tasks across every project and area |
| `stash projects` | All projects and areas with status, open count, and progress (alias: `p`, `ls`) |
| `stash rename [OLD] NEW` | Rename a project; the folder link is kept |
| `stash link NAME` | Point an existing project at the current folder |
| `stash archive [NAME]` | Hide a project; run again to restore |
| `stash wins [DAYS]` | What you finished lately |
| `stash ui` | Start the dashboard in the background and open it |
| `stash ui --status` | Show whether the background dashboard is running, with its version and Python |
| `stash ui --restart` | Stop the background dashboard and start it again |
| `stash ui --stop` | Stop the background dashboard |
| `stash status` | The installed version, its Python, how it was installed, the data file and its schema version, and the dashboard if it is running |
| `stash context` | Plain summary of this folder's tasks, for scripts and hooks |
| `stash help` | Same as `stash --help` |

Commands that take several IDs keep going past a bad one and report every failure at
the end (exit code 1).

| Option | What it does |
|---|---|
| `-p, --project NAME` | Use this project or area instead of the current folder |
| `-d, --daily` | With `add`: a daily task |
| `-a, --all` | Include done, someday, and archived items |
| `--port N` | With `ui`: port for the dashboard (default 8765) |
| `--no-open` | With `ui`: start without opening a browser |
| `--foreground` | With `ui`: run the dashboard in this terminal |
| `--hook` | With `context`: print JSON for a session-start hook |
| `--color WHEN` | `auto` (default), `always`, or `never` |
| `-h, --help` / `-v, --version` | Help and version |

Output is colorized only on a terminal, and honors `NO_COLOR` and `FORCE_COLOR`
(`FORCE_COLOR=0` turns color off).

## Project status

Status is worked out from activity, never set by hand:

| Status | Meaning |
|---|---|
| New | No tasks yet |
| Active | Something happened in the last 7 days |
| Resting | Quiet for 7 days or more. Nothing is wrong; it is just resting |
| Done | Every regular task finished. Someday tasks do not count, and a project with a daily task never shows as Done |
| Archived | Hidden with `stash archive` |

## The dashboard

`stash ui` starts a small local server in the background and opens your browser. It keeps
running after the command returns; `stash ui --status` shows whether it is running
(with its process id, start time, version, and Python), and `stash ui --stop` stops
it. `stash status` shows the same dashboard details along with stash's own version,
Python, install source, data file, and its schema version, or says the dashboard is
not running. In the dashboard you can add tasks (press `n` on a project page), check
them off, set progress with one click, rename, archive, and create projects and
areas, and move or park tasks. A task started by mistake can be set back to not
started from its "..." menu (Mark not started, with Undo). Finishing a regular task
shows an Undo button for a few seconds that puts the task back exactly as it was the
moment before you clicked (same percent, started or not, someday or not), even if you
had just changed it from the terminal, so a misclick costs nothing. If the task was
reopened or finished again after you finished it, Undo leaves the newer change alone.
Reopening works any time later: `stash reopen`, or clicking the check on a finished
task in the dashboard, puts the task back on the open list with the percent, start
time, and someday setting it had just before it was done (parking or unparking it
while done counts as its newest setting). A task finished with a version of stash
older than 26.11.7 has no saved state, so it comes back at 75% and started, since it
was finished once. A daily check-off has no Undo; click it again to uncheck. Changes
made in the terminal show up within about 10 seconds.

The header shows the version of the running dashboard, for example
`brainstash (v26.11.8)`. If `stash ui` finds a dashboard from a different version
still running (say, after an upgrade), it restarts it on the installed version, and
`stash ui --status` warns about the mismatch. A dashboard already on this version is
left running; `stash ui --restart` stops it and starts it again (useful with an
editable install, where the code changes but the version does not), or starts one if
none is running. A dashboard started with `--foreground` is restarted in the
background.

If the port is taken by another program, `stash ui` says so and exits; pick another
with `--port N`. A dashboard started with `--port N` is checked and stopped with the
same flag: `stash ui --status --port N`, `stash ui --restart --port N`, and
`stash ui --stop --port N` (the hints stash prints include it). `stash ui --stop` never touches a program that is not the dashboard.

Keyboard: `n` jumps to the add box on a project page and `g` goes to the overview
(both are ignored while Cmd, Ctrl, or Alt is held). Tab reaches every control; press
Enter (or Space or F2) on a task's text to edit it, Enter to save, and Escape to
cancel. Escape also closes an open menu.

The server listens only on 127.0.0.1 and rejects requests from other web pages.

## Claude Code integration

brainstash pairs well with [Claude Code](https://claude.com/claude-code): Claude can
see a project's open tasks when a session starts, log leftover work for you, and
update tasks as you finish them, so remembering is not your job.

### 1. Show open tasks at session start

Add a `SessionStart` hook to `~/.claude/settings.json`, merging it with any hooks you
already have:

```json
{
  "hooks": {
    "SessionStart": [
      {
        "hooks": [
          {
            "type": "command",
            "command": "[ -x ~/.local/bin/stash ] && ~/.local/bin/stash context --hook --color never 2>/dev/null || true",
            "timeout": 10
          }
        ]
      }
    ]
  }
}
```

`stash context --hook` prints JSON with the folder's open tasks and any daily items
still pending today. Claude receives the full list, and you see a one-line summary
such as this one:

```
Tasks | weather-cli: 3 open, 2 in progress; 2 daily items left today  (run stash to see them)
```

It prints nothing only when the folder is not a project (an archived project's folder
counts as not a project) and no daily items are pending today. Any other project
folder always gets its summary, even with nothing open, and pending daily items show
up in every folder. If `stash` is missing or fails, the hook
does nothing, so it can never break a session.

The hook assumes `uv tool install` put `stash` in `~/.local/bin`, its default. If you
set `UV_TOOL_BIN_DIR` or `XDG_BIN_HOME`, or installed it some other way, run
`command -v stash` and use that path in both places in the command instead.

### 2. Tell Claude how to use it

Add something like this to `~/.claude/CLAUDE.md`:

```markdown
## Task tracking (the `stash` command)

I track tasks with `stash` (alias `t`). The current folder or git repo is the
project; `-p NAME` picks an area like self-care. A SessionStart hook gives you this
folder's open tasks.

- Session start: if open tasks were provided, mention them in one or two short lines
  in your first reply (the in-progress ones first). Keep it light; no guilt about
  old tasks.
- During work: when I say "add that to my tasks", run `stash add ...`. When you finish
  work that matches an open task, ask whether to mark it done or update its percent
  (`stash done ID`, `stash ID 50`) rather than doing it silently.
- Session end: when there is real leftover work, offer once to log it with `stash add`,
  listing the exact text you would add. Do not add tasks without my OK.
- Run `stash --color never` when you need to read the list yourself.
```

Restart any open sessions (or resume them with `claude --continue`) to pick up both
changes.

## Data

Everything lives in one SQLite file at `~/.local/share/brainstash/tasks.db` (or
`$XDG_DATA_HOME/brainstash/tasks.db`). Set `BRAINSTASH_DB` to use a different file.
Back it up by copying that file. The background dashboard writes its output to
`dashboard.log` in the same folder.

## Development

```
uv sync
uv run pytest
```

## License

GPL-3.0-or-later. See [LICENSE](LICENSE).
