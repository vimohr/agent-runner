"""Start or resume a runner inside a named screen session on an SSH host."""

import json
import os
import re
import shlex
import shutil
import subprocess
from pathlib import Path
from typing import Optional, Sequence

from . import project
from .dashboard import GIST_TOKEN_PATH


DASHBOARD_URL_ENV = "AGENT_RUN_DASHBOARD_URL"
GIST_DESCRIPTION_PREFIX = "agent-run status: "

# Expands a leading "~/" remotely, then prints whether the runner has used
# the folder before and its absolute path.
RESOLVE_FOLDER = r'''
folder=$1
case $folder in "~") folder=$HOME ;; "~/"*) folder=$HOME/${folder#"~/"} ;; esac
if [ "$3" = create ]; then mkdir -p -- "$folder" || exit 3; fi
cd -- "$folder" || exit 3
command -v agent-run >/dev/null || { echo "agent-run is not installed on $(hostname)" >&2; exit 4; }
if [ -n "$2" ]; then
    umask 077
    mkdir -p -- "$(dirname -- "$HOME/$2")"
    cat > "$HOME/$2"
fi
if [ -d .agent-run ]; then echo existing; else echo new; fi
pwd -P
'''

EXTRACT = 'cd -- "$1" && tar -xf -'

# Attaches to a live runner, otherwise starts one in a new window of the
# project's screen session (or a new session). Never types into a window
# that may be running something else.
LAUNCH = r'''
cd -- "$1" || exit 3
name=$2
command=$3
mkdir -p .agent-run
if screen -ls "$name" | grep -q "[0-9][.]$name[[:space:]]"; then
    if flock -n .agent-run/workflow.lock true; then
        screen -S "$name" -X screen bash -lc "$command; exec bash"
    else
        echo "A runner is already active in $1; attaching."
    fi
else
    screen -dmS "$name" bash -lc "$command; exec bash"
fi
exec screen -d -r "$name"
'''


def session_name(folder: str) -> str:
    """Name the screen session after the project folder, as for manual runs."""
    base = folder.rstrip("/").rsplit("/", 1)[-1]
    name = re.sub(r"[^A-Za-z0-9_.-]", "_", base)
    if not name.strip("._"):
        raise RuntimeError(f"cannot derive a screen session name from {folder!r}")
    return name


def _ssh(host: str, script: str, *args: str, tty: bool = False,
         input_data: Optional[bytes] = None) -> subprocess.CompletedProcess:
    # ssh joins its arguments into one string for the remote shell.
    remote = shlex.join(["bash", "-lc", script, "agent-run-remote", *args])
    command = ["ssh", *(["-t"] if tty else []), host, remote]
    if tty:
        return subprocess.run(command, check=False)
    result = subprocess.run(command, input=input_data, capture_output=True, check=False)
    result.stdout = result.stdout.decode(errors="replace")
    result.stderr = result.stderr.decode(errors="replace")
    return result


def _gh(*args: str, input_text: Optional[str] = None) -> str:
    try:
        result = subprocess.run(
            ["gh", *args], input=input_text, text=True,
            capture_output=True, check=True, timeout=60,
        )
    except subprocess.CalledProcessError as error:
        raise RuntimeError(f"gh {args[0]} failed: {error.stderr.strip()}") from error
    return result.stdout.strip()


def ensure_status_gist(host: str, folder: str) -> str:
    """Return the secret status Gist for this host and folder, creating it once."""
    description = f"{GIST_DESCRIPTION_PREFIX}{host}:{folder}"
    listing = _gh("api", "--paginate", "gists", "--jq", ".[] | {id, description}")
    for line in listing.splitlines():
        gist = json.loads(line)
        if gist["description"] == description:
            return gist["id"]
    url = _gh(
        "gist", "create", "--desc", description, "--filename", "status.json", "-",
        input_text="{}\n",
    )
    return url.rstrip("/").rsplit("/", 1)[-1]


def _upload(host: str, remote_folder: str, local_project: Path, *, new: bool) -> list[Path]:
    files = project.upload_files(local_project, new=new)
    uploaded = _ssh(
        host, EXTRACT, remote_folder, input_data=project.archive(local_project, files),
    )
    if uploaded.returncode != 0:
        raise RuntimeError(f"upload to {host}:{remote_folder} failed: {uploaded.stderr.strip()}")
    return files


def push_specs(host: str, folder: str, local_project: Path) -> bool:
    """Upload the task and agent settings; False if the remote folder is missing."""
    resolved = _ssh(host, RESOLVE_FOLDER, folder, "", "")
    if resolved.returncode == 3:
        return False
    if resolved.returncode != 0:
        raise RuntimeError(resolved.stderr.strip() or f"ssh exit {resolved.returncode}")
    remote_folder = resolved.stdout.strip().splitlines()[-1]
    _upload(host, remote_folder, local_project, new=False)
    return True


def launch(host: str, folder: str, runner_arguments: Sequence[str], *,
           status_gist: Optional[str], local_project: Optional[Path] = None) -> int:
    """Start or resume ``agent-run`` for ``folder`` on ``host`` and attach to it.

    With ``local_project``, the remote folder is created if needed and the
    project's files are uploaded first.
    """
    has_gh = shutil.which("gh") is not None
    publish = status_gist is None and has_gh
    if status_gist is None and not has_gh:
        print("agent-run: gh not found; starting without a status Gist.")
    # Forward the token for explicit Gists too, so the host can publish to them.
    token = _gh("auth", "token") + "\n" if has_gh else None

    resolved = _ssh(
        host, RESOLVE_FOLDER, folder, GIST_TOKEN_PATH if token else "",
        "create" if local_project else "",
        input_data=token.encode() if token else None,
    )
    if resolved.returncode != 0:
        detail = resolved.stderr.strip() or f"ssh exit {resolved.returncode}"
        if resolved.returncode == 3:
            detail = f"no folder {folder} on {host}"
        raise RuntimeError(detail)
    state, remote_folder = resolved.stdout.strip().splitlines()[-2:]

    if local_project:
        files = _upload(host, remote_folder, local_project, new=state == "new")
        names = ", ".join(path.relative_to(local_project).as_posix() for path in files)
        print(f"Uploaded to {host}:{remote_folder}: {names or 'nothing'}")

    if publish:
        status_gist = ensure_status_gist(host, remote_folder)
    arguments = list(runner_arguments)
    if status_gist:
        arguments += ["--status-gist", status_gist]
        print(f"Status Gist: https://gist.github.com/{status_gist}")
        if os.environ.get(DASHBOARD_URL_ENV):
            print(f"Dashboard: {os.environ[DASHBOARD_URL_ENV]}?gist={status_gist}")

    name = session_name(remote_folder)
    command = shlex.join(["agent-run", ".", *arguments])
    print(f"Attaching to screen session {name!r} on {host}. Detach with Ctrl-A D.")
    return _ssh(host, LAUNCH, remote_folder, name, command, tty=True).returncode
