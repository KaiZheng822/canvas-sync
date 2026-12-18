# canvas-sync

Keep a local, searchable copy of your **Canvas LMS** courses: syllabus, pages, assignments (with due dates in your time zone and your submission status), quizzes, discussions, announcements, module outlines, external links, your released grades, plus a catalog of every course file you can download on demand.

Works with any Canvas school. For example, U of T's Quercus is `https://q.utoronto.ca`. It runs on **macOS, Windows and Linux**, needs Python 3.8+ and nothing else (`keyring` is optional but recommended), and only reads from Canvas. It never submits or changes anything.

Made for feeding course material to an AI agent (any of them) or just grepping your courses offline. See [AGENTS.md](AGENTS.md) for the agent-facing protocol.

## Why "on demand"?

A full term of slides and recordings can be gigabytes. `sync` only downloads the small text content and writes a **catalog** of files. To get a file, put its number in `request.txt` and it downloads within seconds. Your disk stays small, and an agent can still pull exactly what it needs.

## Install

```bash
pip install keyring                 # stores your token in the OS credential store
git clone https://github.com/<you>/canvas-sync && cd canvas-sync
pip install .                       # optional: adds the `canvas-sync` command
```

Without `pip install .` just run `python canvas_sync.py <command>` wherever this README says `canvas-sync <command>`.

## Set up

1. In Canvas, open **Account → Settings → + New Access Token**. Give it a name and copy the token. (Some schools cap token life; Quercus allows at most 30 days.)
2. Run:
   ```bash
   canvas-sync setup
   ```
   Enter your Canvas address (e.g. `q.utoronto.ca`), pick a folder (default `~/Canvas`), and paste the token. Input is hidden. The token goes to macOS Keychain / Windows Credential Manager / Linux Secret Service, **never into a file**.
3. Optional, automatic mode:
   ```bash
   canvas-sync install            # daily sync at 20:00; --hour 7 to change
   ```
   | OS | What it sets up |
   |---|---|
   | macOS | two `launchd` agents: daily sync + instant fetch when `request.txt` appears |
   | Linux | `systemd --user` timer + path unit (prints a crontab line if no systemd) |
   | Windows | Task Scheduler: daily sync + a request watcher at login |

   Remove with `canvas-sync uninstall`.

> **macOS:** background tasks can't read Desktop, Documents or Downloads, so keep the sync folder elsewhere (the default `~/Canvas` is fine).

## Use

```bash
canvas-sync              # = sync: refresh catalog + pages
canvas-sync fetch        # download what's listed in request.txt
canvas-sync watch        # foreground watcher, if you didn't `install`
canvas-sync token        # token expired? paste a new one
```

Getting a file:
```bash
grep -i "midterm" ~/Canvas/catalog.txt
# MAT188H1 F LEC0101 | 31415926 | Midterm 2024 Solutions.pdf | 812 | 2024-11-02
echo 31415926 > ~/Canvas/request.txt
# (with install/watch it downloads by itself; otherwise run `canvas-sync fetch`)
cat ~/Canvas/status.txt
# OK: 31415926 Midterm 2024 Solutions.pdf
```

Two words also work in `request.txt`: `grades` refreshes just `grades.txt` (quick), and `sync` runs a full sync.

`grades.txt` only lists marks Canvas shows as graded and released to you. Marks kept only in Gradescope, Crowdmark or similar appear once the instructor posts them to Canvas.

## Folder layout

```
~/Canvas/
├── catalog.txt            course | file number | name | KB | updated
├── catalog.json           same, for scripts
├── request.txt            you/agent write file numbers here (deleted after fetch)
├── status.txt             result of the last fetch: OK / FAILED per file
├── grades.txt             your released marks, grading weights, current course scores
├── upcoming.txt           what is due soon, across all courses
└── <COURSE CODE>/
    ├── Syllabus (id).html
    ├── external links.txt  module | title | URL
    ├── modules.txt         module outline: every item in order
    ├── pages/              every wiki page as HTML
    ├── assignments/        "Due: <local time> (UTC: …)", points, your submission + comments
    ├── quizzes/            due date, points, time limit, attempts
    ├── discussions/
    ├── announcements/
    └── files/              downloaded files, named "<name> (<file number>).<ext>"
```

## Security notes

- Read-only: only `GET` requests.
- `grades.txt` holds your personal marks. Keep the sync folder private and out of any public repo or shared drive.
- The token is sent **only** to your Canvas host and is never forwarded on redirects (downloads redirect to a storage server).
- `fetch` only accepts numbers that are in your own catalog, so a stray `request.txt` can't make it download arbitrary URLs.
- Prefer the credential store over the `CANVAS_TOKEN` env var; env vars leak into shell history and child processes more easily.

## Settings

Stored in `config.json` in your OS config folder (`~/Library/Application Support/canvas-sync`, `%APPDATA%\canvas-sync`, or `~/.config/canvas-sync`). Environment overrides: `CANVAS_HOST`, `CANVAS_SYNC_DIR`, `CANVAS_TOKEN`.

## Troubleshooting

| Symptom | Fix |
|---|---|
| `status.txt` says token expired / desktop notification | `canvas-sync token` and paste a new one |
| Nothing happens after writing `request.txt` | run `canvas-sync fetch` by hand and read the output; check the log in the config folder |
| A course has no files | the instructor hid the Files tab; files linked from pages/modules are still found |
| `keyring` errors on headless Linux | install `gnome-keyring` / `keyrings.alt`, or use `CANVAS_TOKEN` |

## License

MIT
