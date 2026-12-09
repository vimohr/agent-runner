"""Serve a local dashboard for the runs in the status Gist pool."""

import errno
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
import json
import shutil
import threading
import time
from typing import Callable
from urllib.error import URLError
from urllib.request import urlopen
import webbrowser

from . import remote


CACHE_SECONDS = 15
SERVER_MARKER = '<meta name="agent-run-server" content="1">'


class GistCache:
    """Read Gists through gh, at most once per ``CACHE_SECONDS`` each."""

    def __init__(self, read: Callable[[str], tuple[str, dict]] = remote._read_slot):
        self._read = read
        self._entries: dict[str, tuple[float, tuple[str, dict]]] = {}
        self._lock = threading.Lock()

    def slot(self, gist: str) -> tuple[str, dict]:
        with self._lock:
            cached = self._entries.get(gist)
        if cached and time.monotonic() - cached[0] < CACHE_SECONDS:
            return cached[1]
        value = self._read(gist)
        with self._lock:
            self._entries[gist] = (time.monotonic(), value)
        return value


def list_runs(cache: GistCache) -> list[dict]:
    """Summarize every pool Gist; a Gist that cannot be read reports its error."""
    runs = []
    for gist in remote.status_gist_pool():
        try:
            description, snapshot = cache.slot(gist)
        except RuntimeError as error:
            runs.append({"id": gist, "error": str(error)})
            continue
        events = snapshot.get("events") or []
        summary = snapshot.get("summary") or {}
        location = (description[len(remote.GIST_DESCRIPTION_PREFIX):]
                    if description.startswith(remote.GIST_DESCRIPTION_PREFIX) else "")
        runs.append({
            "id": gist,
            "project": snapshot.get("project_name", ""),
            "location": location,
            "status": events[-1].get("status", "") if events else "",
            "updated": snapshot.get("updated", ""),
            "verdict": summary.get("verdict") or "",
        })
    return runs


def page() -> str:
    template = resources.files("agent_runner").joinpath("index.html").read_text(encoding="utf-8")
    return template.replace("</head>", SERVER_MARKER + "\n</head>", 1)


def make_handler(cache: GistCache) -> type[BaseHTTPRequestHandler]:
    class DashboardHandler(BaseHTTPRequestHandler):
        def send_body(self, status: int, body: str, content_type: str) -> None:
            data = body.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", f"{content_type}; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def send_json(self, status: int, value: object) -> None:
            self.send_body(status, json.dumps(value), "application/json")

        def do_GET(self) -> None:
            path = self.path.split("?", 1)[0]
            try:
                if path in ("/", "/index.html"):
                    self.send_body(200, page(), "text/html")
                elif path == "/api/runs":
                    self.send_json(200, list_runs(cache))
                elif path.startswith("/api/status/"):
                    gist = path.rsplit("/", 1)[-1]
                    # Serve only pool Gists, not arbitrary ones through your gh login.
                    if gist not in remote.status_gist_pool():
                        self.send_json(404, {"error": "not a status Gist in the pool"})
                    else:
                        self.send_json(200, cache.slot(gist)[1])
                else:
                    self.send_json(404, {"error": "not found"})
            except RuntimeError as error:
                self.send_json(502, {"error": str(error)})

        def log_message(self, format: str, *args: object) -> None:
            # Page polls would flood the terminal; errors reach the page instead.
            pass

    return DashboardHandler


def _dashboard_running(url: str) -> bool:
    try:
        with urlopen(url, timeout=2) as response:
            return SERVER_MARKER in response.read().decode("utf-8", "replace")
    except (URLError, OSError):
        return False


def serve(port: int, *, open_browser: bool = True) -> int:
    if shutil.which("gh") is None:
        raise RuntimeError("the dashboard reads status Gists with gh; install and log in to gh")
    try:
        server = ThreadingHTTPServer(("127.0.0.1", port), make_handler(GistCache()))
    except OSError as error:
        url = f"http://127.0.0.1:{port}/"
        # Typically the login service; reuse it instead of failing.
        if error.errno == errno.EADDRINUSE and _dashboard_running(url):
            print(f"The dashboard is already running: {url}")
            if open_browser:
                webbrowser.open(url)
            return 0
        raise
    url = f"http://127.0.0.1:{server.server_address[1]}/"
    print(f"Dashboard: {url}  (Ctrl-C to stop)")
    if open_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nDashboard stopped.")
    finally:
        server.server_close()
    return 0
