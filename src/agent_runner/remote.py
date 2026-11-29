"""Start or resume a runner inside a named screen session on an SSH host."""

import io
import json
import os
import re
import shlex
import shutil
import subprocess
import tarfile
import tempfile
from pathlib import Path
from typing import Callable, Optional, Sequence

from . import install, project
from .dashboard import GIST_TOKEN_PATH


DASHBOARD_URL_ENV = "AGENT_RUN_DASHBOARD_URL"
GIST_DESCRIPTION_PREFIX = "agent-run status: "

# Expands a leading "~/" remotely, then prints the installed runner version,
# whether the runner has used the folder before, and the absolute path.
RESOLVE_FOLDER = r'''
folder=$1
case $folder in "~") folder=$HOME ;; "~/"*) folder=$HOME/${folder#"~/"} ;; esac
if [ "$3" = create ]; then mkdir -p -- "$folder" || exit 3; fi
cd -- "$folder" || exit 3
if [ -n "$2" ]; then
    umask 077
    mkdir -p -- "$(dirname -- "$HOME/$2")"
    cat > "$HOME/$2"
fi
if command -v agent-run >/dev/null; then agent-run --version | head -n 1; else echo missing; fi
if [ -d .agent-run ]; then echo existing; else echo new; fi
pwd -P
'''

EXTRACT = 'cd -- "$1" && tar -xf -'

# Same precedence as find_task: TASK.md before task.md.
FETCH_SPECS = r'''
cd -- "$1" || exit 3
set --
if [ -f TASK.md ]; then set -- TASK.md; elif [ -f task.md ]; then set -- task.md; fi
if [ -f agent-run.json ]; then set -- "$@" agent-run.json; fi
[ $# -gt 0 ] || exit 6
# Keeps macOS tar from adding ._ metadata entries.
COPYFILE_DISABLE=1 tar -cf - "$@"
'''
SPEC_NAMES = {"TASK.md", "task.md", project.CONFIG_FILENAME}

INSTALL = r'''
command -v uv >/dev/null || { echo "uv is not installed on $(hostname)" >&2; exit 5; }
uv tool install --force "$1"
'''

# Starts a runner in a new window of the project's screen session (or a new
# session) unless one is active, then leaves it detached or attaches to it.
# Never types into a window that may be running something else. Attaching
# shows the session's previous window unless one is named with -p, so the
# runner's window gets a title of at most 20 characters (screen truncates
# longer ones), recorded for later attaches. A detached start waits until the
# runner holds the project lock, or shows the window's last output.
LAUNCH = r'''
cd -- "$1" || exit 3
name=$2
command=$3
attach=$4
mode=$5
wait_seconds=${6:-20}
mkdir -p .agent-run
lock=.agent-run/workflow.lock
window_file=.agent-run/screen-window
title=agent-run-$(date +%H%M%S)
started=
if screen -ls "$name" | grep -q "[0-9][.]$name[[:space:]]"; then
    if flock -n "$lock" true; then
        screen -S "$name" -X screen -t "$title" bash -lc "$command; exec bash"
        echo "$title" > "$window_file"
        started=1
    else
        echo "A runner is already active in $1."
        title=$(cat "$window_file" 2>/dev/null)
    fi
else
    screen -dmS "$name" -t "$title" bash -lc "$command; exec bash"
    echo "$title" > "$window_file"
    started=1
fi
# The runner asks in its window for a missing brief or agent settings.
if [ -n "$started" ] && [ "$attach" != attach ]; then
    if [ ! -f agent-run.json ] || { [ "$mode" = research ] && [ ! -f TASK.md ] && [ ! -f task.md ]; }; then
        echo "The runner needs your input; attaching."
        attach=attach
    fi
fi
if [ "$attach" = attach ]; then
    if [ -n "$title" ]; then exec screen -d -r "$name" -p "$title"; fi
    exec screen -d -r "$name"
fi
[ -n "$started" ] || exit 0
waited=0
while [ "$waited" -lt "$wait_seconds" ]; do
    if ! flock -n "$lock" true; then
        echo "The runner is running in screen session $name, window $title."
        exit 0
    fi
    sleep 1
    waited=$((waited + 1))
done
echo "The runner did not start within $wait_seconds seconds. Last output in window $title:" >&2
rm -f .agent-run/screen-output.txt
screen -S "$name" -p "$title" -X hardcopy "$PWD/.agent-run/screen-output.txt"
sleep 0.5
if [ -f .agent-run/screen-output.txt ]; then
    grep -v '^[[:space:]]*$' .agent-run/screen-output.txt | tail -n 15 >&2
else
    echo "(the window has closed; see .agent-run/agent-run.log)" >&2
fi
exit 7
'''


def session_name(folder: str) -> str:
    """Name the screen session after the project folder, as for manual runs."""
    base = folder.rstrip("/").rsplit("/", 1)[-1]
    name = re.sub(r"[^A-Za-z0-9_.-]", "_", base)
    if not name.strip("._"):
        raise RuntimeError(f"cannot derive a screen session name from {folder!r}")
    return name


def _ssh(host: str, script: str, *args: str, tty: bool = False,
         input_data: Optional[bytes] = None, binary: bool = False) -> subprocess.CompletedProcess:
    # ssh joins its arguments into one string for the remote shell.
    remote = shlex.join(["bash", "-lc", script, "agent-run-remote", *args])
    command = ["ssh", *(["-t"] if tty else []), host, remote]
    if tty:
        return subprocess.run(command, check=False)
    result = subprocess.run(command, input=input_data, capture_output=True, check=False)
    if not binary:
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


def sync_install(host: str, remote_version: str) -> None:
    """Install this runner's exact commit on ``host`` when it differs."""
    source = install.git_source()
    if source is None:
        if remote_version == "missing":
            raise RuntimeError(
                f"agent-run is not installed on {host}, and this copy is not installed "
                "from Git, so it cannot be copied there. Install it on the host with: "
                "uv tool install git+https://github.com/vimohr/agent-runner.git"
            )
        print(f"agent-run: local copy is not a Git install; using {remote_version} on {host}.")
        return
    url, commit = source
    remote_commit = install.reported_commit(remote_version)
    if remote_commit and commit.startswith(remote_commit):
        return
    print(f"Installing agent-run {commit[:install.COMMIT_LENGTH]} on {host} "
          f"(found: {remote_version}).")
    result = _ssh(host, INSTALL, f"git+{url}@{commit}")
    if result.returncode != 0:
        raise RuntimeError(f"installing agent-run on {host} failed: {result.stderr.strip()}")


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


def _resolve_existing(host: str, folder: str) -> str:
    resolved = _ssh(host, RESOLVE_FOLDER, folder, "", "")
    if resolved.returncode == 3:
        raise RuntimeError(f"no folder {folder} on {host}")
    if resolved.returncode != 0:
        raise RuntimeError(resolved.stderr.strip() or f"ssh exit {resolved.returncode}")
    return resolved.stdout.strip().splitlines()[-1]


def edit_remote_specs(host: str, folder: str, edit: Callable[[Path], None]) -> list[str]:
    """Edit a remote project's task and settings locally; return uploaded names."""
    remote_folder = _resolve_existing(host, folder)
    fetched = _ssh(host, FETCH_SPECS, remote_folder, binary=True)
    if fetched.returncode == 6:
        raise RuntimeError(f"{host}:{remote_folder} has no TASK.md or agent-run.json")
    if fetched.returncode != 0:
        raise RuntimeError(f"could not read the project files: {fetched.stderr.strip()}")
    with tempfile.TemporaryDirectory(prefix="agent-run-") as temporary:
        directory = Path(temporary)
        with tarfile.open(fileobj=io.BytesIO(fetched.stdout)) as tar:
            for member in tar.getmembers():
                if member.name not in SPEC_NAMES or not member.isfile():
                    raise RuntimeError(f"unexpected file {member.name!r} from {host}")
                (directory / member.name).write_bytes(tar.extractfile(member).read())
        before = {path.name: path.read_bytes() for path in directory.iterdir()}
        edit(directory)
        changed = [
            path for path in sorted(directory.iterdir())
            if before.get(path.name) != path.read_bytes()
        ]
        if changed:
            uploaded = _ssh(
                host, EXTRACT, remote_folder,
                input_data=project.archive(directory, changed, strip_remote=False),
            )
            if uploaded.returncode != 0:
                raise RuntimeError(f"upload to {host}:{remote_folder} failed: {uploaded.stderr.strip()}")
        return [path.name for path in changed]


def launch(host: str, folder: str, runner_arguments: Sequence[str], *,
           status_gist: Optional[str], local_project: Optional[Path] = None,
           attach: bool = False) -> int:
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
    remote_version, state, remote_folder = resolved.stdout.strip().splitlines()[-3:]
    sync_install(host, remote_version)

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
    mode = "paper" if "--paper" in arguments else "research"
    if attach:
        print(f"Attaching to screen session {name!r} on {host}. Detach with Ctrl-A D.")
    returncode = _ssh(
        host, LAUNCH, remote_folder, name, command,
        "attach" if attach else "detach", mode, tty=True,
    ).returncode
    if returncode == 0 and not attach:
        print(f"Watch it with: ssh -t {host} screen -r {name}  (detach with Ctrl-A D)")
    return returncode
