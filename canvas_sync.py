#!/usr/bin/env python3
"""canvas-sync: keep a local, searchable copy of your Canvas LMS courses.

Works with any Canvas instance (e.g. U of T Quercus at https://q.utoronto.ca).
It never writes to Canvas; it only reads.

Commands
  setup      ask for your Canvas address and access token, then run a first sync
  sync       refresh the file catalog plus all text pages (default command)
  fetch      download the file numbers written in request.txt; a line "grades"
             refreshes grades.txt, a line "sync" runs a full sync
  watch      keep running and fetch whenever request.txt appears
  token      replace a missing or expired access token
  install    run `sync` daily and `fetch` on request, using the OS scheduler
  uninstall  remove the scheduled tasks

Besides course text, `sync` writes grades.txt (your released marks, grading
weights and current scores) and upcoming.txt (what is due soon).

Files are big, so `sync` only *lists* them in catalog.txt. To download one,
write its file number into request.txt (by hand, or let an AI agent do it)
and run `fetch` (or let `watch` / the installed task do it automatically).
"""
import argparse
import datetime as dt
import getpass
import html
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

__version__ = "1.1.0"
APP = "canvas-sync"
SYSTEM = platform.system()  # "Darwin", "Linux" or "Windows"


# --------------------------------------------------------------------------- config

def config_dir():
    if SYSTEM == "Windows":
        return Path(os.environ.get("APPDATA", Path.home())) / APP
    if SYSTEM == "Darwin":
        return Path.home() / "Library" / "Application Support" / APP
    return Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / APP


CONFIG_FILE = config_dir() / "config.json"
LOG_FILE = config_dir() / "log.txt"


def load_config():
    try:
        cfg = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        cfg = {}
    cfg["host"] = (os.environ.get("CANVAS_HOST") or cfg.get("host") or "").rstrip("/")
    cfg["out"] = os.environ.get("CANVAS_SYNC_DIR") or cfg.get("out") or str(Path.home() / "Canvas")
    return cfg


def save_config(cfg):
    CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
    CONFIG_FILE.write_text(json.dumps({"host": cfg["host"], "out": cfg["out"]}, indent=2),
                           encoding="utf-8")


CFG = load_config()
HOST = CFG["host"]
OUT = Path(CFG["out"]).expanduser()
TOKEN = ""
NEW = []        # items that did not exist before this run
CATALOG = {}    # file id -> where it belongs
GRADES = []     # lines for grades.txt
WEIGHTS = []    # assignment group weights


# --------------------------------------------------------------------------- token
# Stored in the OS credential store via `keyring` (macOS Keychain, Windows
# Credential Manager, Linux Secret Service). Fallback: CANVAS_TOKEN env var.
# The token is never written to a plain file.

def _keyring():
    try:
        import keyring  # noqa: WPS433
        return keyring
    except ImportError:
        return None


def get_token():
    if os.environ.get("CANVAS_TOKEN"):
        return os.environ["CANVAS_TOKEN"].strip()
    kr = _keyring()
    if kr and HOST:
        try:
            return (kr.get_password(APP, HOST) or "").strip()
        except Exception:  # no usable backend
            return ""
    return ""


def new_token():
    kr = _keyring()
    print(f"\nYour Canvas token for {HOST} is missing or expired.")
    print("Make a new one in Canvas: Account > Settings > + New Access Token.")
    if not kr:
        sys.exit("Install `keyring` (pip install keyring) to store it safely,\n"
                 "or set the CANVAS_TOKEN environment variable instead.")
    token = getpass.getpass("Paste it here (nothing will show): ").strip()
    if not token:
        sys.exit("No token entered.")
    try:
        kr.set_password(APP, HOST, token)
    except Exception as e:
        sys.exit(f"Could not save the token in the system credential store: {e}\n"
                 "Set the CANVAS_TOKEN environment variable instead.")
    return token


# --------------------------------------------------------------------------- http

def open_url(url):
    req = urllib.request.Request(url, headers={"User-Agent": f"{APP}/{__version__}"})
    # Send the token only to the Canvas host, and never forward it on redirects
    # (file downloads redirect to a storage server).
    if url.startswith(HOST + "/"):
        req.add_unredirected_header("Authorization", "Bearer " + TOKEN)
    return urllib.request.urlopen(req, timeout=60)


def token_works():
    try:
        with open_url(HOST + "/api/v1/users/self"):
            return True
    except urllib.error.HTTPError as e:
        if e.code == 401:
            return False
        sys.exit(f"Canvas returned error {e.code}. Try again later.")
    except (urllib.error.URLError, OSError) as e:
        sys.exit(f"Could not reach {HOST}: {e}")


def api(path):
    """GET an API path, following pagination for lists. None if unavailable."""
    url = HOST + "/api/v1" + path
    items = []
    while url:
        try:
            with open_url(url) as r:
                data = json.load(r)
                link = r.headers.get("Link", "")
        except urllib.error.HTTPError:
            return None  # tab hidden, no permission, etc.
        except (urllib.error.URLError, OSError, ValueError) as e:
            print("  ! request failed:", path, e)
            return None
        if not isinstance(data, list):
            return data
        items += data
        m = re.search(r'<([^>]+)>;\s*rel="next"', link)
        url = m.group(1) if m else None
    return items


def ensure_token(interactive):
    global TOKEN
    if not HOST:
        sys.exit(f"No Canvas address set. Run: {APP} setup")
    TOKEN = get_token()
    if TOKEN and token_works():
        return
    if not interactive:
        notify("Canvas token expired. Run: canvas-sync token")
        sys.exit("Token missing or expired.")
    TOKEN = new_token()
    if not token_works():
        sys.exit("Canvas rejected that token. Run again and paste the whole token.")


# --------------------------------------------------------------------------- saving

def safe(name):
    name = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', "-", name or "").strip(" .")
    return name[:120] or "untitled"


def local_time(iso):
    if not iso:
        return "no date"
    try:
        t = dt.datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone()
    except ValueError:
        return iso
    return t.strftime("%Y-%m-%d %H:%M %Z")


def save_html(folder, title, body, ident):
    folder.mkdir(parents=True, exist_ok=True)
    page = f"<meta charset='utf-8'><h1>{html.escape(title)}</h1>\n{body or ''}"
    dest = folder / f"{safe(title)} ({ident}).html"
    if not dest.exists():
        NEW.append(dest.name)
    dest.write_text(page, encoding="utf-8")


def file_path(f, folder):
    name = safe(f.get("display_name") or f.get("filename"))
    return folder / f"{Path(name).stem} ({f['id']}){Path(name).suffix}"


def download(f, folder):
    if not f.get("url"):
        return False  # locked or hidden
    dest = file_path(f, folder)
    if dest.exists() and dest.stat().st_size == f.get("size"):
        return True
    folder.mkdir(parents=True, exist_ok=True)
    part = folder / (dest.name + ".part")
    try:
        with open_url(f["url"]) as r, open(part, "wb") as out:
            shutil.copyfileobj(r, out)
        part.replace(dest)
        print("  +", dest.name)
        return True
    except (urllib.error.URLError, OSError) as e:
        part.unlink(missing_ok=True)
        print("  ! could not download", dest.name, e)
        return False


def sync_course(c):
    cid = c["id"]
    root = OUT / safe(c.get("course_code") or c.get("name"))
    print("\n==", c.get("name"))
    files, linked, links, seen_pages = {}, set(), [], set()

    def scan(body):
        linked.update(re.findall(r"/files/(\d+)", body or ""))

    for f in api(f"/courses/{cid}/files?per_page=100") or []:
        files[str(f["id"])] = f

    modules = api(f"/courses/{cid}/modules?per_page=100") or []
    for m in modules:
        m["_items"] = api(f"/courses/{cid}/modules/{m['id']}/items?per_page=100") or []
        for it in m["_items"]:
            kind = it.get("type")
            if kind == "File":
                linked.add(str(it["content_id"]))
            elif kind == "Page":
                p = api(f"/courses/{cid}/pages/{urllib.parse.quote(it['page_url'])}")
                if p:
                    seen_pages.add(it["page_url"])
                    save_html(root / "pages", p["title"], p.get("body"), it["id"])
                    scan(p.get("body"))
            elif kind in ("ExternalUrl", "ExternalTool"):
                href = it.get("external_url") or it.get("html_url") or ""
                links.append(f"{m['name']} | {it['title']} | {href}")

    for a in api(f"/courses/{cid}/assignments?per_page=100&include[]=submission"
                 f"&include[]=submission_comments") or []:
        add_grade(root.name, a)
        due = a.get("due_at")
        body = (f"<p>Due: {local_time(due)} (UTC: {due or 'none'})</p>"
                f"<p>Points possible: {a.get('points_possible')}</p>"
                f"{submission_html(a.get('submission'))}{a.get('description') or ''}")
        save_html(root / "assignments", a["name"], body, a["id"])
        scan(body)

    for n in api(f"/courses/{cid}/discussion_topics?only_announcements=true&per_page=100") or []:
        save_html(root / "announcements", n["title"], n.get("message"), n["id"])
        scan(n.get("message"))

    # every wiki page, not only those linked from modules
    for p in api(f"/courses/{cid}/pages?per_page=100") or []:
        if p.get("url") in seen_pages:
            continue  # already saved from the modules
        full = api(f"/courses/{cid}/pages/{urllib.parse.quote(p['url'])}")
        if full:
            save_html(root / "pages", full["title"], full.get("body"),
                      full.get("page_id") or p.get("page_id"))
            scan(full.get("body"))

    for q in api(f"/courses/{cid}/quizzes?per_page=100") or []:
        due = q.get("due_at")
        body = (f"<p>Due: {local_time(due)} (UTC: {due or 'none'})</p>"
                f"<p>Points possible: {q.get('points_possible')} | "
                f"Time limit: {q.get('time_limit') or 'none'} min | "
                f"Attempts: {q.get('allowed_attempts')}</p>{q.get('description') or ''}")
        save_html(root / "quizzes", q["title"], body, q["id"])
        scan(q.get("description"))

    for d in api(f"/courses/{cid}/discussion_topics?per_page=100") or []:
        save_html(root / "discussions", d["title"], d.get("message"), d["id"])
        scan(d.get("message"))

    outline = []
    for m in modules:
        outline.append(f"# {m['name']}")
        outline += [f"  - [{it.get('type')}] {it.get('title')}" for it in m["_items"]]
    if outline:
        root.mkdir(parents=True, exist_ok=True)
        (root / "modules.txt").write_text("\n".join(outline) + "\n", encoding="utf-8")

    for g in api(f"/courses/{cid}/assignment_groups?per_page=100") or []:
        WEIGHTS.append(f"{root.name} | {g['name']} | {g.get('group_weight')}")

    front = api(f"/courses/{cid}?include[]=syllabus_body")
    if front and front.get("syllabus_body"):
        save_html(root, "Syllabus", front["syllabus_body"], cid)
        scan(front["syllabus_body"])

    for fid in linked - set(files):
        f = api(f"/files/{fid}")
        if f:
            files[fid] = f

    for fid, f in files.items():
        if not f.get("url"):
            continue
        CATALOG[str(fid)] = {"course": root.name,
                             "name": safe(f.get("display_name") or f.get("filename")),
                             "size": f.get("size") or 0,
                             "updated": (f.get("updated_at") or "")[:10]}

    if links:
        root.mkdir(parents=True, exist_ok=True)
        (root / "external links.txt").write_text("\n".join(links) + "\n", encoding="utf-8")


def submission_html(s):
    """Your submission state, score and comments, as a line on the assignment page."""
    if not s:
        return ""
    parts = [f"state: {s.get('workflow_state')}"]
    for k in ("submitted_at", "late", "missing", "excused", "score", "grade"):
        if s.get(k) not in (None, False):
            parts.append(f"{k}: {s.get(k)}")
    out = "<p>Your submission: " + html.escape(" | ".join(map(str, parts))) + "</p>"
    for c in s.get("submission_comments") or []:
        out += (f"<p>Comment ({html.escape(c.get('author_name') or '')}): "
                f"{html.escape(c.get('comment') or '')}</p>")
    return out


def add_grade(course_name, a):
    """Keep a mark only if it is graded and released to you."""
    s = a.get("submission") or {}
    if s.get("score") is None or s.get("workflow_state") != "graded" or s.get("excused"):
        return
    GRADES.append(f"{course_name} | {a['name']} | {s['score']} | {a.get('points_possible')} | "
                  f"{(s.get('graded_at') or '')[:10]}")


def write_grades(courses):
    lines = ["course | item | score | out of | graded on"] + sorted(GRADES)
    if WEIGHTS:
        lines += ["", "course | assignment group | weight (%) on Canvas"] + WEIGHTS
    lines += ["", "course | current overall score (%) as Canvas shows it"]
    for c in courses or []:
        for e in c.get("enrollments") or []:
            if e.get("computed_current_score") is not None:
                lines.append(f"{safe(c.get('course_code') or c.get('name'))} | "
                             f"{e['computed_current_score']}")
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "grades.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")


def refresh_grades():
    """Grades only: much lighter than a full sync."""
    courses = api("/courses?enrollment_state=active&include[]=total_scores&per_page=100")
    if courses is None:
        return False
    for c in courses:
        if c.get("name"):
            name = safe(c.get("course_code") or c.get("name"))
            for a in api(f"/courses/{c['id']}/assignments?per_page=100&include[]=submission") or []:
                add_grade(name, a)
            for g in api(f"/courses/{c['id']}/assignment_groups?per_page=100") or []:
                WEIGHTS.append(f"{name} | {g['name']} | {g.get('group_weight')}")
    write_grades(courses)
    return True


def write_upcoming():
    lines = ["when (UTC) | course | title"]
    for ev in api("/users/self/upcoming_events") or []:
        when = ev.get("start_at") or (ev.get("assignment") or {}).get("due_at") or ""
        lines.append(f"{when} | {ev.get('context_name') or ''} | {ev.get('title')}")
    (OUT / "upcoming.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")


def write_catalog():
    try:
        old = json.loads((OUT / "catalog.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        old = None
    if old is not None:
        NEW.extend(v["name"] for k, v in CATALOG.items() if k not in old)
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "catalog.json").write_text(json.dumps(CATALOG), encoding="utf-8")
    lines = ["course | file number | name | KB | updated"]
    for k, v in sorted(CATALOG.items(), key=lambda kv: (kv[1]["course"], kv[1]["name"])):
        lines.append(f"{v['course']} | {k} | {v['name']} | {v['size'] // 1024} | {v['updated']}")
    (OUT / "catalog.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")


# --------------------------------------------------------------------------- notify

def notify(message):
    try:
        if SYSTEM == "Darwin":
            msg = message.replace("\\", "").replace('"', "'")
            subprocess.run(["osascript", "-e", f'display notification "{msg}" with title "Canvas"'],
                           capture_output=True)
        elif SYSTEM == "Linux" and shutil.which("notify-send"):
            subprocess.run(["notify-send", "Canvas", message], capture_output=True)
    except OSError:
        pass
    print(message)


# --------------------------------------------------------------------------- commands

def cmd_sync(args):
    ensure_token(sys.stdin.isatty())
    courses = api("/courses?enrollment_state=active&include[]=total_scores&per_page=100")
    if courses is None:
        sys.exit("Could not get your course list.")
    for c in courses:
        if c.get("name"):
            sync_course(c)
    write_catalog()
    write_grades(courses)
    write_upcoming()
    print(f"\nDone. {len(CATALOG)} files listed, {len(NEW)} new item(s). See {OUT}")
    if NEW and not sys.stdin.isatty():
        notify(f"{len(NEW)} new item(s) on Canvas.")


def cmd_fetch(args=None):
    """Download the files listed in request.txt. Only numbers in the catalog are accepted."""
    global TOKEN
    request = OUT / "request.txt"
    if not request.exists():
        return
    text = request.read_text(encoding="utf-8")
    words = {w.lower() for w in re.findall(r"[A-Za-z]+", text)}
    wanted = re.findall(r"\d+", text)
    request.unlink()
    try:
        catalog = json.loads((OUT / "catalog.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        catalog = {}
    status = []
    TOKEN = get_token()
    if not HOST or not TOKEN or not token_works():
        notify("Canvas token expired. Run: canvas-sync token")
        status.append("FAILED: token missing or expired")
    else:
        for fid in wanted:
            entry = catalog.get(fid)
            f = api(f"/files/{fid}") if entry else None
            ok = bool(f) and download(f, OUT / safe(entry["course"]) / "files")
            name = entry["name"] if entry else "(not in catalog)"
            status.append(f"{'OK' if ok else 'FAILED'}: {fid} {name}")
        if "sync" in words:
            try:
                cmd_sync(None)
                status.append("OK: full sync")
            except SystemExit as e:
                status.append(f"FAILED: full sync ({e})")
        elif "grades" in words:
            status.append("OK: grades" if refresh_grades() else "FAILED: grades")
    (OUT / "status.txt").write_text("\n".join(status) + "\n", encoding="utf-8")
    print("\n".join(status))


def cmd_watch(args):
    print(f"Watching {OUT / 'request.txt'} (Ctrl+C to stop)")
    while True:
        try:
            cmd_fetch()
        except SystemExit as e:  # keep watching even if one fetch fails
            print(e)
        time.sleep(args.interval)


def cmd_token(args):
    global TOKEN
    if not HOST:
        sys.exit(f"No Canvas address set. Run: {APP} setup")
    TOKEN = new_token()
    print("Token works." if token_works() else "Canvas rejected that token.")


def cmd_setup(args):
    global HOST, OUT
    host = input(f"Canvas address [{HOST or 'e.g. https://q.utoronto.ca'}]: ").strip() or HOST
    if not host:
        sys.exit("A Canvas address is needed.")
    if not host.startswith("http"):
        host = "https://" + host
    HOST = host.rstrip("/")
    out = input(f"Folder for your course files [{OUT}]: ").strip()
    OUT = Path(out).expanduser() if out else OUT
    save_config({"host": HOST, "out": str(OUT)})
    print(f"Saved settings to {CONFIG_FILE}")
    ensure_token(True)
    cmd_sync(args)


# --------------------------------------------------------------------------- scheduling

def _run_args(*cmd):
    return [sys.executable, str(Path(__file__).resolve()), *cmd]


def _install_macos(hour):
    import plistlib
    agents = Path.home() / "Library" / "LaunchAgents"
    agents.mkdir(parents=True, exist_ok=True)
    domain = f"gui/{os.getuid()}"
    jobs = {f"local.{APP}": (["sync"], {"StartCalendarInterval": {"Hour": hour, "Minute": 0}}),
            f"local.{APP}-fetch": (["fetch"], {"WatchPaths": [str(OUT / "request.txt")]})}
    for label, (cmd, trigger) in jobs.items():
        plist = agents / f"{label}.plist"
        with open(plist, "wb") as f:
            plistlib.dump({"Label": label, "ProgramArguments": _run_args(*cmd),
                           "StandardOutPath": str(LOG_FILE), "StandardErrorPath": str(LOG_FILE),
                           **trigger}, f)
        subprocess.run(["launchctl", "bootout", f"{domain}/{label}"], capture_output=True)
        if subprocess.run(["launchctl", "bootstrap", domain, str(plist)]).returncode != 0:
            sys.exit(f"launchctl could not load {plist}")
    print("Note: macOS blocks background tasks in Desktop/Documents/Downloads;\n"
          "keep the sync folder somewhere else (the default ~/Canvas is fine).")


def _uninstall_macos():
    domain = f"gui/{os.getuid()}"
    for label in (f"local.{APP}", f"local.{APP}-fetch"):
        subprocess.run(["launchctl", "bootout", f"{domain}/{label}"], capture_output=True)
        (Path.home() / "Library" / "LaunchAgents" / f"{label}.plist").unlink(missing_ok=True)


def _systemd_dir():
    return Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "systemd" / "user"


def _install_linux(hour):
    if not shutil.which("systemctl"):
        sync = " ".join(_run_args("sync"))
        sys.exit("No systemd found. Add these with `crontab -e` instead:\n"
                 f"0 {hour} * * * {sync}\n"
                 f"* * * * * {' '.join(_run_args('fetch'))}")
    d = _systemd_dir()
    d.mkdir(parents=True, exist_ok=True)
    q = lambda args: " ".join(f'"{a}"' for a in args)  # noqa: E731
    units = {
        f"{APP}.service": f"[Unit]\nDescription=Canvas sync\n\n[Service]\nType=oneshot\n"
                          f"ExecStart={q(_run_args('sync'))}\n",
        f"{APP}.timer": f"[Unit]\nDescription=Daily Canvas sync\n\n[Timer]\n"
                        f"OnCalendar=*-*-* {hour:02d}:00:00\nPersistent=true\n\n"
                        f"[Install]\nWantedBy=timers.target\n",
        f"{APP}-fetch.service": f"[Unit]\nDescription=Canvas fetch requested files\n\n"
                                f"[Service]\nType=oneshot\nExecStart={q(_run_args('fetch'))}\n",
        f"{APP}-fetch.path": f"[Unit]\nDescription=Watch Canvas request.txt\n\n[Path]\n"
                             f"PathExists={OUT / 'request.txt'}\n\n"
                             f"[Install]\nWantedBy=default.target\n",
    }
    for name, text in units.items():
        (d / name).write_text(text, encoding="utf-8")
    subprocess.run(["systemctl", "--user", "daemon-reload"])
    r = subprocess.run(["systemctl", "--user", "enable", "--now", f"{APP}.timer", f"{APP}-fetch.path"])
    if r.returncode != 0:
        sys.exit(f"systemd could not start the units (written to {d}).\n"
                 f"Run `canvas-sync watch` in a terminal instead.")


def _uninstall_linux():
    subprocess.run(["systemctl", "--user", "disable", "--now", f"{APP}.timer", f"{APP}-fetch.path"],
                   capture_output=True)
    for name in (f"{APP}.service", f"{APP}.timer", f"{APP}-fetch.service", f"{APP}-fetch.path"):
        (_systemd_dir() / name).unlink(missing_ok=True)
    subprocess.run(["systemctl", "--user", "daemon-reload"], capture_output=True)


def _install_windows(hour):
    exe = Path(sys.executable)
    quiet = exe.with_name("pythonw.exe")  # no console window popping up
    py = str(quiet if quiet.exists() else exe)
    script = str(Path(__file__).resolve())
    tasks = [
        ["schtasks", "/Create", "/F", "/TN", APP, "/SC", "DAILY", "/ST", f"{hour:02d}:00",
         "/TR", f'"{py}" "{script}" sync'],
        ["schtasks", "/Create", "/F", "/TN", f"{APP}-watch", "/SC", "ONLOGON",
         "/TR", f'"{py}" "{script}" watch'],
    ]
    for t in tasks:
        if subprocess.run(t).returncode != 0:
            sys.exit("schtasks failed. Try running the terminal as your normal user, not admin.")
    print(f"The request watcher starts at your next login. To start it now: {APP} watch")


def _uninstall_windows():
    for name in (APP, f"{APP}-watch"):
        subprocess.run(["schtasks", "/Delete", "/F", "/TN", name], capture_output=True)


def cmd_install(args):
    if not HOST:
        sys.exit(f"Run `{APP} setup` first.")
    config_dir().mkdir(parents=True, exist_ok=True)
    OUT.mkdir(parents=True, exist_ok=True)
    {"Darwin": _install_macos, "Linux": _install_linux,
     "Windows": _install_windows}.get(SYSTEM, lambda h: sys.exit("Unsupported OS"))(args.hour)
    print(f"Installed: daily sync at {args.hour:02d}:00, and fetch whenever request.txt appears.")


def cmd_uninstall(args):
    {"Darwin": _uninstall_macos, "Linux": _uninstall_linux,
     "Windows": _uninstall_windows}.get(SYSTEM, lambda: None)()
    print("Scheduled tasks removed. Your files and token were left alone.")


def main(argv=None):
    p = argparse.ArgumentParser(prog=APP, description=__doc__.split("\n")[0])
    p.add_argument("--version", action="version", version=__version__)
    sub = p.add_subparsers(dest="cmd")
    sub.add_parser("setup", help="set Canvas address, token and folder")
    sub.add_parser("sync", help="refresh catalog and text pages (default)")
    sub.add_parser("fetch", help="download file numbers listed in request.txt")
    w = sub.add_parser("watch", help="fetch whenever request.txt appears")
    w.add_argument("--interval", type=int, default=10, help="seconds between checks")
    sub.add_parser("token", help="replace the access token")
    i = sub.add_parser("install", help="schedule sync + fetch with the OS")
    i.add_argument("--hour", type=int, default=20, help="hour of the daily sync (0-23)")
    sub.add_parser("uninstall", help="remove the scheduled tasks")
    args = p.parse_args(argv)
    handlers = {"setup": cmd_setup, "sync": cmd_sync, "fetch": cmd_fetch, "watch": cmd_watch,
                "token": cmd_token, "install": cmd_install, "uninstall": cmd_uninstall}
    try:
        handlers.get(args.cmd or "sync")(args)
    except KeyboardInterrupt:
        print()


if __name__ == "__main__":
    main()
