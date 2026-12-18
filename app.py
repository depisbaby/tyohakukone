"""
Työnhakukone app – a local web UI for browsing Finnish software developer jobs.

Start:   python app.py          (or double-click Tyonhakukone.bat)
Opens http://127.0.0.1:8765 in your browser. Data is stored in ./data/.
The server only listens on this computer (127.0.0.1).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import socket
import sys
import threading
import time
import urllib.error
import urllib.request
import webbrowser
from datetime import datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import tyonhakukone as core

BASE = Path(__file__).resolve().parent
STATIC = BASE / "static"
DATA = BASE / "data"
CACHE_FILE = DATA / "jobs_cache.json"
STATE_FILE = DATA / "state.json"

HOST = "127.0.0.1"
PORT = int(os.environ.get("TYONHAKUKONE_PORT", "8765"))

# Changes whenever the server code changes, so a newer start can tell an older copy is running.
VERSION = hashlib.sha1(
    b"".join((BASE / f).read_bytes() for f in ("app.py", "tyonhakukone.py"))).hexdigest()[:12]

VALID_STATUSES = {"", "saved", "applied", "hidden"}
SLUG_RE = re.compile(r"^[A-Za-z0-9_-]{1,300}$")

lock = threading.Lock()
search_status = {"running": False, "step": 0, "total": 0, "term": "", "errors": [], "finished": None}


# --------------------------------------------------------------------------- storage

def read_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def write_json(path: Path, data) -> None:
    DATA.mkdir(exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(path)


def load_state() -> dict:
    state = read_json(STATE_FILE, {})
    state.setdefault("jobs", {})          # slug -> {status, note, updated}
    state.setdefault("seen", [])          # every slug ever found
    state.setdefault("settings", {})
    state["settings"].setdefault("terms", core.DEFAULT_TERMS)
    state["settings"].setdefault("pages", core.DEFAULT_PAGES)
    # cover letter blocks: [{id, name, text}]; older versions stored a single letter string
    if "cover_letters" not in state:
        old = state.pop("cover_letter", "")
        state["cover_letters"] = [{"id": "default", "name": "My cover letter", "text": old}] if old.strip() else []
    return state


def clean_letters(value) -> list[dict] | str:
    """Validate cover letter blocks sent by the UI. Returns the cleaned list or an error message."""
    if not isinstance(value, list) or len(value) > 100:
        return "Expected a list of at most 100 blocks."
    letters, ids = [], set()
    for item in value:
        if not isinstance(item, dict):
            return "Bad block."
        lid = str(item.get("id", ""))[:40]
        name = " ".join(str(item.get("name", "")).split())[:100] or "Untitled"
        text = str(item.get("text", ""))
        if not lid or lid in ids:
            return "Bad block id."
        if len(text) > 50_000:
            return f"“{name}” is too long (max 50 000 characters)."
        ids.add(lid)
        letters.append({"id": lid, "name": name, "text": text})
    return letters


# --------------------------------------------------------------------------- search worker

def run_search() -> None:
    with lock:
        settings = load_state()["settings"]
    errors: list[str] = []

    def progress(i: int, n: int, term: str) -> None:
        with lock:
            search_status.update(step=i, total=n, term=term)

    try:
        jobs = core.collect_jobs(settings["terms"], settings["pages"], progress, errors)
        with lock:
            state = load_state()
            seen = set(state["seen"])
            for job in jobs:
                job.new = bool(seen) and job.slug not in seen
            # A search where every request failed should not wipe the previous results.
            if jobs or not errors:
                write_json(CACHE_FILE, {
                    "updated": datetime.now().isoformat(timespec="seconds"),
                    "jobs": [j.to_dict() for j in jobs],
                })
                state["seen"] = sorted(seen | {j.slug for j in jobs})
                write_json(STATE_FILE, state)
    except Exception as exc:  # report anything unexpected to the UI
        errors.append(f"Search failed: {exc}")
    finally:
        with lock:
            search_status.update(running=False, errors=errors[-10:],
                                 finished=datetime.now().isoformat(timespec="seconds"))


def start_search() -> bool:
    with lock:
        if search_status["running"]:
            return False
        search_status.update(running=True, step=0, total=0, term="", errors=[])
    threading.Thread(target=run_search, daemon=True).start()
    return True


# --------------------------------------------------------------------------- HTTP

class Handler(BaseHTTPRequestHandler):
    server_version = "Tyonhakukone/1.0"

    def log_message(self, fmt, *args):  # keep the console quiet
        pass

    def send_json(self, data, status: int = 200) -> None:
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def read_body(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0 or length > 1_000_000:
            return {}
        try:
            data = json.loads(self.rfile.read(length).decode("utf-8"))
            return data if isinstance(data, dict) else {}
        except ValueError:
            return {}

    def same_origin(self) -> bool:
        """Reject cross-site POSTs from other web pages open in the browser."""
        origin = self.headers.get("Origin")
        return origin is None or origin in (f"http://{HOST}:{PORT}", f"http://localhost:{PORT}")

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path in ("/", "/index.html"):
            body = (STATIC / "index.html").read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
        elif path == "/api/jobs":
            with lock:
                cache = read_json(CACHE_FILE, {"updated": None, "jobs": []})
                state = load_state()
            # Recomputed on every load so rule changes apply without a new search.
            for job in cache["jobs"]:
                job["work_mode"], job["work_mode_evidence"] = core.detect_work_mode(
                    job.get("title", ""), job.get("description", ""))
            self.send_json({"updated": cache["updated"], "jobs": cache["jobs"], "user": state["jobs"]})
        elif path == "/api/status":
            with lock:
                self.send_json(dict(search_status))
        elif path == "/api/settings":
            with lock:
                settings = load_state()["settings"]
            self.send_json({**settings, "default_terms": core.DEFAULT_TERMS})
        elif path == "/api/cover-letters":
            with lock:
                self.send_json({"letters": load_state()["cover_letters"]})
        elif path == "/api/version":
            self.send_json({"version": VERSION})
        else:
            self.send_json({"error": "not found"}, HTTPStatus.NOT_FOUND)

    def do_POST(self):
        if not self.same_origin():
            return self.send_json({"error": "forbidden"}, HTTPStatus.FORBIDDEN)
        path = self.path.split("?", 1)[0]
        body = self.read_body()

        if path == "/api/shutdown":
            # Used by a newer copy of the app starting up, so it can take over the port.
            self.send_json({"ok": True})
            threading.Thread(target=self.server.shutdown, daemon=True).start()
            return None

        if path == "/api/search":
            started = start_search()
            return self.send_json({"started": started}, 202 if started else HTTPStatus.CONFLICT)

        if path == "/api/settings":
            terms = [str(t).strip()[:100] for t in body.get("terms", []) if str(t).strip()]
            try:
                pages = max(1, min(10, int(body.get("pages", core.DEFAULT_PAGES))))
            except (TypeError, ValueError):
                pages = core.DEFAULT_PAGES
            if not terms:
                return self.send_json({"error": "Add at least one search term."}, HTTPStatus.BAD_REQUEST)
            with lock:
                state = load_state()
                state["settings"] = {"terms": terms[:50], "pages": pages}
                write_json(STATE_FILE, state)
            return self.send_json(state["settings"])

        if path == "/api/cover-letters":
            letters = clean_letters(body.get("letters"))
            if isinstance(letters, str):
                return self.send_json({"error": letters}, HTTPStatus.BAD_REQUEST)
            with lock:
                state = load_state()
                state["cover_letters"] = letters
                write_json(STATE_FILE, state)
            return self.send_json({"letters": letters})

        if path.startswith("/api/job/"):
            slug = path[len("/api/job/"):]
            if not SLUG_RE.match(slug):
                return self.send_json({"error": "bad id"}, HTTPStatus.BAD_REQUEST)
            with lock:
                state = load_state()
                entry = state["jobs"].get(slug, {"status": "", "note": ""})
                if "status" in body:
                    if body["status"] not in VALID_STATUSES:
                        return self.send_json({"error": "bad status"}, HTTPStatus.BAD_REQUEST)
                    entry["status"] = body["status"]
                if "note" in body:
                    entry["note"] = str(body["note"])[:5000]
                entry["updated"] = datetime.now().isoformat(timespec="seconds")
                if entry["status"] or entry["note"]:
                    state["jobs"][slug] = entry
                else:
                    state["jobs"].pop(slug, None)
                write_json(STATE_FILE, state)
            return self.send_json(entry)

        self.send_json({"error": "not found"}, HTTPStatus.NOT_FOUND)


class AppServer(ThreadingHTTPServer):
    # Python's HTTP server sets SO_REUSEADDR. On Windows that lets a second copy of the app
    # bind the same port silently, and requests keep going to the old copy. Bind exclusively.
    allow_reuse_address = sys.platform != "win32"

    def server_bind(self):
        if sys.platform == "win32":
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


def try_bind() -> AppServer | None:
    try:
        return AppServer((HOST, PORT), Handler)
    except OSError:
        return None


def running_version() -> str | None:
    """Version of the copy already on the port: 'old' if it predates versioning, None if it isn't this app."""
    try:
        with urllib.request.urlopen(f"http://{HOST}:{PORT}/api/version", timeout=3) as r:
            return json.loads(r.read().decode("utf-8")).get("version") or "old"
    except urllib.error.HTTPError as e:
        try:
            return "old" if e.code == 404 and "not found" in e.read().decode("utf-8") else None
        except OSError:
            return None
    except (OSError, ValueError):
        return None


def ask_to_stop() -> bool:
    req = urllib.request.Request(f"http://{HOST}:{PORT}/api/shutdown", data=b"{}", method="POST",
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=3):
            return True
    except OSError:
        return False


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    DATA.mkdir(exist_ok=True)
    url = f"http://{HOST}:{PORT}/"

    server = try_bind()
    if server is None:
        version = running_version()
        if version == VERSION:
            print(f"Työnhakukone is already running. Opening {url}")
            webbrowser.open(url)
            return 0
        if version is None:
            print(f"Port {PORT} is used by another program. Close it, or start the app on another port:\n"
                  f"  set TYONHAKUKONE_PORT=8766 && python app.py")
            return 1
        print("An older version of Työnhakukone is running. Replacing it…")
        if not ask_to_stop():
            print("The older version could not be stopped automatically.\n"
                  "Close its window (or end 'python app.py' in Task Manager) and start the app again.")
            return 1
        for _ in range(40):
            time.sleep(0.25)
            if server := try_bind():
                break
        else:
            print("The older version did not stop in time. Close its window and start the app again.")
            return 1

    print(f"Työnhakukone is running at {url}\nClose this window (or press Ctrl+C) to stop it.")
    threading.Timer(0.5, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    print("Stopped.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
