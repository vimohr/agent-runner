"""Render a local status page and optionally update a GitHub Gist feed."""

from collections import deque
from datetime import datetime, timezone
from http.client import HTTPException
from importlib import resources
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from typing import Optional
from urllib.request import Request, urlopen


GIST_TOKEN_ENV = "AGENT_RUN_GIST_TOKEN"
# Relative to the home directory; written by `agent-run --ssh`.
GIST_TOKEN_PATH = ".config/agent-run/gist-token"
LOG_TAIL_LINES = 10
LOG_LINE_CHARS = 1000
TURNS = {
    "investigate": ("Investigation", "Researcher"),
    "assess": ("Investigation", "Supervisor"),
    "write": ("Manuscript", "Researcher"),
    "supervise": ("Manuscript", "Supervisor"),
    "edit": ("Manuscript", "Editor"),
    "review": ("Independent review", "Reviewer"),
}


def gist_token() -> Optional[str]:
    token = os.environ.get(GIST_TOKEN_ENV)
    if token:
        return token
    path = Path.home() / GIST_TOKEN_PATH
    if not path.is_file():
        return None
    return path.read_text(encoding="utf-8").strip() or None


def publish_gist(gist: str, snapshot: str) -> None:
    payload = json.dumps({"files": {"status.json": {"content": snapshot}}})
    token = gist_token()
    if token:
        if not token.isascii() or not token.isprintable() or " " in token:
            raise ValueError(f"{GIST_TOKEN_ENV} contains whitespace or an invalid character")
        request = Request(
            f"https://api.github.com/gists/{gist}", method="PATCH",
            data=payload.encode("utf-8"),
            headers={"Accept": "application/vnd.github+json", "Content-Type": "application/json"},
        )
        request.add_unredirected_header("Authorization", f"Bearer {token}")
        with urlopen(request, timeout=10):
            return

    subprocess.run(
        ["gh", "api", "--method", "PATCH", f"gists/{gist}", "--input", "-"],
        input=payload, text=True, capture_output=True, check=True, timeout=10,
    )


class RunDashboard:
    def __init__(
        self, directory: Path, mode: str, gist: Optional[str], *,
        status_log_tail: bool = False, heartbeat_seconds: float = 30.0,
        summary: Optional[dict] = None,
    ):
        self.path = directory / "dashboard.html"
        self.project_name = directory.absolute().parent.name
        self.mode = mode
        self.gist = gist
        self.heartbeat_seconds = heartbeat_seconds
        self.log_tail: Optional[deque[str]] = (
            deque(maxlen=LOG_TAIL_LINES) if status_log_tail else None
        )
        self.events: list[dict] = []
        # The monitor's latest round summary, shown until the next one arrives.
        self.summary = summary
        self.last_publish = 0.0
        self.template = resources.files("agent_runner").joinpath("index.html").read_text(
            encoding="utf-8",
        )

    def record_log(self, message: str) -> None:
        if self.log_tail is None:
            return
        for line in message.splitlines():
            if len(line) > LOG_LINE_CHARS:
                line = "…" + line[-(LOG_LINE_CHARS - 1):]
            self.log_tail.append(line)

    def update(self, step: str, iteration: int, status: str, *, agent: Optional[str] = None) -> None:
        """Record a turn; ``agent`` names an agent other than the step's own."""
        phase, step_agent = TURNS[step]
        event = {
            "time": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "phase": phase, "agent": agent or step_agent, "round": iteration, "status": status,
        }
        self.events.append(event)
        self.write(publish=True)

    def record_summary(self, summary: dict) -> None:
        self.summary = summary
        self.write(publish=True)

    def heartbeat(self) -> None:
        self.write(publish=time.monotonic() - self.last_publish >= 300)

    def write(self, *, publish: bool) -> None:
        data = {
            "project_name": self.project_name,
            "mode": self.mode, "events": self.events[-20:],
            "updated": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "heartbeat_seconds": self.heartbeat_seconds,
        }
        if self.log_tail is not None:
            data["log_tail"] = list(self.log_tail)
        if self.summary is not None:
            data["summary"] = self.summary
        # Keep literal closing script tags from log output out of the embedded JSON.
        snapshot = json.dumps(data).replace("<", r"\u003c")
        try:
            temp = self.path.with_suffix(".tmp.html")
            temp.write_text(
                self.template.replace('id="snapshot">null', 'id="snapshot">' + snapshot),
                encoding="utf-8",
            )
            temp.replace(self.path)
        except OSError as error:
            print(f"Could not update local dashboard: {error}", file=sys.stderr)
        if self.gist and publish:
            self.last_publish = time.monotonic()
            try:
                publish_gist(self.gist, snapshot)
            except (OSError, ValueError, HTTPException, subprocess.SubprocessError) as error:
                print(f"Could not update dashboard Gist: {error}", file=sys.stderr)
