"""Start or resume a runner inside a named screen session on an SSH host."""

from datetime import datetime, timezone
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
# Local settings; "status_gists" lists reusable dashboard Gists.
SETTINGS_PATH = ".config/agent-run/settings.json"
# A live feed this quiet belongs to a run that was killed.
STALE_SECONDS = 30 * 60
# Statuses the runner writes when it exits. Any other status, such as
# "Waiting for jobs", belongs to a live run.
FINAL_STATUSES = frozenset({"Accepted", "Concluded", "Interrupted", "Stopped"})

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


def _settings_file() -> Path:
    return Path.home() / SETTINGS_PATH


def load_settings() -> dict:
    path = _settings_file()
    if not path.is_file():
        return {}
    try:
        settings = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise RuntimeError(f"could not read {path}: {error}") from error
    if not isinstance(settings, dict):
        raise RuntimeError(f"{path} must contain a JSON object")
    return settings


def status_gist_pool() -> list[str]:
    """Read the reusable status Gist IDs from the local settings file."""
    pool = load_settings().get("status_gists", [])
    if not isinstance(pool, list) or not all(
        isinstance(gist, str) and re.fullmatch(r"[0-9a-fA-F]{5,64}", gist) for gist in pool
    ):
        raise RuntimeError(f"'status_gists' in {_settings_file()} must be a list of Gist IDs")
    return pool


def add_to_pool(gist: str) -> None:
    """Append ``gist`` to the pool so that later runs can recycle it."""
    settings = load_settings()
    pool = status_gist_pool()
    if gist in pool:
        return
    settings["status_gists"] = [*pool, gist]
    path = _settings_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(settings, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)
    print(f"Added status Gist {gist} to ~/{SETTINGS_PATH}.")


def _read_slot(gist: str) -> tuple[str, dict]:
    raw = _gh("api", f"gists/{gist}", "--jq",
              '[.description, (.files["status.json"].content // "")]')
    description, content = json.loads(raw)
    try:
        snapshot = json.loads(content) if content.strip() else {}
    except json.JSONDecodeError:
        snapshot = {}
    return description or "", snapshot if isinstance(snapshot, dict) else {}


def slot_is_free(snapshot: dict, now: Optional[datetime] = None) -> bool:
    """A feed is free once its run has ended or its updates have gone stale."""
    events = snapshot.get("events") or []
    if not events or events[-1].get("status") in FINAL_STATUSES:
        return True
    try:
        updated = datetime.fromisoformat(snapshot["updated"])
        heartbeat = float(snapshot.get("heartbeat_seconds", 0))
    except (KeyError, TypeError, ValueError):
        return True
    age = ((now or datetime.now(timezone.utc)) - updated).total_seconds()
    return age > max(STALE_SECONDS, 3 * heartbeat)


def choose_pool_gist(pool: Sequence[str], host: str, folder: str) -> Optional[str]:
    """Pick this project's slot, else a free one, and label it for this project."""
    description = f"{GIST_DESCRIPTION_PREFIX}{host}:{folder}"
    project_name = folder.rstrip("/").rsplit("/", 1)[-1]
    slots = [(gist, *_read_slot(gist)) for gist in pool]

    def owned(slot_description: str, snapshot: dict) -> bool:
        if slot_description == description:
            return True
        # Gists made by hand carry no runner description; match the project name.
        return (not slot_description.startswith(GIST_DESCRIPTION_PREFIX)
                and snapshot.get("project_name") == project_name)

    chosen = next((slot for slot in slots if owned(slot[1], slot[2])), None)
    chosen = chosen or next((slot for slot in slots if slot_is_free(slot[2])), None)
    if chosen is None:
        busy = ", ".join(f"{gist[:8]} ({snapshot.get('project_name', '?')})"
                         for gist, _, snapshot in slots)
        print(f"agent-run: all status Gists in {SETTINGS_PATH} are in use: {busy}.")
        return None
    gist, slot_description, _ = chosen
    if slot_description != description:
        _gh("api", "--method", "PATCH", f"gists/{gist}", "-f", f"description={description}")
    return gist


def ensure_status_gist(host: str, folder: str) -> str:
    """Return a status Gist for this host and folder.

    Prefers the Gist pool from the local settings; otherwise, or when every
    pool Gist is busy, reuses or creates a secret Gist for this project and
    adds it to the pool.
    """
    pool = status_gist_pool()
    if pool:
        chosen = choose_pool_gist(pool, host, folder)
        if chosen:
            return chosen
        print("agent-run: using a separate status Gist for this project.")
    description = f"{GIST_DESCRIPTION_PREFIX}{host}:{folder}"
    listing = _gh("api", "--paginate", "gists", "--jq", ".[] | {id, description}")
    gist = next(
        (entry["id"] for entry in map(json.loads, listing.splitlines())
         if entry["description"] == description),
        None,
    )
    if gist is None:
        url = _gh(
            "gist", "create", "--desc", description, "--filename", "status.json", "-",
            input_text="{}\n",
        )
        gist = url.rstrip("/").rsplit("/", 1)[-1]
    add_to_pool(gist)
    return gist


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


def _resolve(host: str, folder: str, *, create: bool = False) -> Optional[str]:
    """The remote folder's physical path, or None when it does not exist."""
    resolved = _ssh(host, RESOLVE_FOLDER, folder, "", "create" if create else "")
    if resolved.returncode == 3 and not create:
        return None
    if resolved.returncode != 0:
        raise RuntimeError(resolved.stderr.strip() or f"ssh exit {resolved.returncode}")
    return resolved.stdout.strip().splitlines()[-1]


def edit_remote_specs(host: str, folder: str, edit: Callable[[Path], None], *,
                      create: bool = False) -> list[str]:
    """Edit a remote project's task and settings locally; return uploaded names.

    With ``create``, a missing folder or brief is fine: ``edit`` starts from
    an empty directory, and the folder is created only when something changed.
    """
    remote_folder = _resolve(host, folder)
    if remote_folder is None and not create:
        raise RuntimeError(f"no folder {folder} on {host}")
    with tempfile.TemporaryDirectory(prefix="agent-run-") as temporary:
        directory = Path(temporary)
        if remote_folder is not None:
            fetched = _ssh(host, FETCH_SPECS, remote_folder, binary=True)
            if fetched.returncode == 6 and not create:
                raise RuntimeError(f"{host}:{remote_folder} has no TASK.md or agent-run.json")
            if fetched.returncode not in (0, 6):
                raise RuntimeError(f"could not read the project files: {fetched.stderr.strip()}")
            if fetched.returncode == 0:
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
            if remote_folder is None:
                remote_folder = _resolve(host, folder, create=True)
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
        print("Watch all runs locally with: agent-run dashboard")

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
