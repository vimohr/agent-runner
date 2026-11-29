"""Run the local dashboard as a macOS LaunchAgent that starts at login."""

import os
from pathlib import Path
import plistlib
import shutil
import subprocess
import sys


LABEL = "io.github.agent-runner.dashboard"
LOG_PATH = Path("Library/Logs/agent-run-dashboard.log")
# launchd starts agents with a minimal PATH; gh usually lives in one of these.
SEARCH_PATH = ("/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin", "/usr/sbin", "/sbin")


def plist_path() -> Path:
    return Path.home() / "Library/LaunchAgents" / f"{LABEL}.plist"


def _domain() -> str:
    return f"gui/{os.getuid()}"


def agent_definition(port: int) -> dict:
    gh = shutil.which("gh")
    path = list(SEARCH_PATH)
    if gh and os.path.dirname(gh) not in path:
        path.insert(0, os.path.dirname(gh))
    log = str(Path.home() / LOG_PATH)
    return {
        "Label": LABEL,
        # The tool's own interpreter keeps working across `uv tool upgrade`.
        "ProgramArguments": [
            sys.executable, "-m", "agent_runner", "dashboard",
            "--no-browser", "--port", str(port),
        ],
        "EnvironmentVariables": {"PATH": ":".join(path)},
        "RunAtLoad": True,
        "KeepAlive": {"SuccessfulExit": False},
        "StandardOutPath": log,
        "StandardErrorPath": log,
    }


def _launchctl(*args: str, check: bool = True) -> subprocess.CompletedProcess:
    result = subprocess.run(["launchctl", *args], capture_output=True, text=True, check=False)
    if check and result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()
        raise RuntimeError(f"launchctl {args[0]} failed: {detail or result.returncode}")
    return result


def _loaded() -> bool:
    return _launchctl("print", f"{_domain()}/{LABEL}", check=False).returncode == 0


def install(port: int) -> None:
    if sys.platform != "darwin":
        raise RuntimeError("starting the dashboard at login is supported on macOS only")
    if shutil.which("gh") is None:
        raise RuntimeError("the dashboard reads status Gists with gh; install and log in to gh")
    path = plist_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    (Path.home() / LOG_PATH).parent.mkdir(parents=True, exist_ok=True)
    if _loaded():
        _launchctl("bootout", f"{_domain()}/{LABEL}")
    with path.open("wb") as handle:
        plistlib.dump(agent_definition(port), handle)
    _launchctl("bootstrap", _domain(), str(path))
    print(f"The dashboard now starts at login: http://127.0.0.1:{port}/")
    print(f"Log: ~/{LOG_PATH}. Remove with: agent-run dashboard --uninstall")


def uninstall() -> None:
    path = plist_path()
    if _loaded():
        _launchctl("bootout", f"{_domain()}/{LABEL}")
    if path.exists():
        path.unlink()
        print("The dashboard no longer starts at login.")
    else:
        print("The dashboard was not set to start at login.")
