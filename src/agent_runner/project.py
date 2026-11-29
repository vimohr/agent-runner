"""Local project folders that describe a run on a remote host."""

import io
import json
from pathlib import Path
import tarfile
from typing import Mapping, Optional

from .config import CONFIG_FILENAME, ConfigurationError, default_config_text
from .documents import find_task


REMOTE_KEY = "remote"
# Settings mirror the command-line options of the same name.
REMOTE_SETTINGS: Mapping[str, tuple[type, ...]] = {
    "ssh": (str,),
    "folder": (str,),
    "email": (str,),
    "paper": (bool,),
    "status_gist": (str,),
    "status_log_tail": (bool,),
    "timeout": (int, float),
    "heartbeat": (int, float),
    "verbose": (bool,),
    "attach": (bool,),
}
TASK_FILENAMES = ("TASK.md", "task.md")
EXCLUDED_NAMES = {".agent-run", ".git", ".venv", "__pycache__", ".DS_Store"}


def _read_config(folder: Path) -> Optional[dict]:
    path = folder / CONFIG_FILENAME
    if not path.is_file():
        return None
    try:
        contents = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise ConfigurationError(f"could not read {path}: {error}") from error
    if not isinstance(contents, dict):
        raise ConfigurationError(f"{path} must contain a JSON object")
    return contents


def remote_settings(folder: Path) -> Optional[dict]:
    """Return the validated ``remote`` section of a local project, if any."""
    contents = _read_config(folder)
    if contents is None or REMOTE_KEY not in contents:
        return None
    settings = contents[REMOTE_KEY]
    if not isinstance(settings, dict):
        raise ConfigurationError(f"'{REMOTE_KEY}' in {CONFIG_FILENAME} must be an object")
    for key, value in settings.items():
        if key not in REMOTE_SETTINGS:
            known = ", ".join(REMOTE_SETTINGS)
            raise ConfigurationError(f"unknown setting '{REMOTE_KEY}.{key}' (known: {known})")
        if not isinstance(value, REMOTE_SETTINGS[key]) or (
            isinstance(value, bool) and bool not in REMOTE_SETTINGS[key]
        ):
            raise ConfigurationError(f"'{REMOTE_KEY}.{key}' has the wrong type")
    for key in ("ssh", "folder"):
        if not settings.get(key, "").strip():
            raise ConfigurationError(
                f"set '{REMOTE_KEY}.{key}' in {folder / CONFIG_FILENAME}"
            )
    return settings


def init_project(folder: Path, *, ssh: str, remote_folder: str, email: str) -> list[str]:
    """Create a local project folder with run settings; never overwrite files.

    The task brief is written in the editor, so no placeholder can be uploaded
    as a real brief.
    """
    folder.mkdir(parents=True, exist_ok=True)
    created = []

    config = folder / CONFIG_FILENAME
    contents = _read_config(folder)
    if contents is not None and REMOTE_KEY in contents:
        return created
    settings = {"ssh": ssh, "folder": remote_folder, "email": email, "paper": False}
    if not email:
        del settings["email"]
    section = json.dumps({REMOTE_KEY: settings}, indent=2)[2:-2]
    # Insert textually to keep the packaged file's compact layout.
    text = config.read_text(encoding="utf-8") if contents is not None else default_config_text()
    opening = text.index("{") + 1
    rest = text[opening:].lstrip("\n")
    separator = ",\n" if rest.strip() != "}" else "\n"
    config.write_text(text[:opening] + "\n" + section + separator + rest, encoding="utf-8")
    created.append(CONFIG_FILENAME)
    return created


def upload_files(folder: Path, *, new: bool) -> list[Path]:
    """Specs go up on every launch; other inputs only to a new remote project."""
    task = find_task(folder)
    specs = [path for path in (task, folder / CONFIG_FILENAME) if path and path.is_file()]
    if not new:
        return specs
    inputs = [
        path for path in sorted(folder.rglob("*"))
        if (path.is_file() or path.is_symlink())
        and not EXCLUDED_NAMES.intersection(path.relative_to(folder).parts)
        and path.name not in TASK_FILENAMES + (CONFIG_FILENAME,)
    ]
    return specs + inputs


def archive(folder: Path, files: list[Path], *, strip_remote: bool = True) -> bytes:
    """Pack ``files`` relative to ``folder``, by default without host-only settings."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as tar:
        for path in files:
            name = path.relative_to(folder).as_posix()
            if name == CONFIG_FILENAME and strip_remote:
                contents = _read_config(folder) or {}
                contents.pop(REMOTE_KEY, None)
                data = (json.dumps(contents, indent=2) + "\n").encode("utf-8")
                info = tarfile.TarInfo(name)
                info.size = len(data)
                info.mtime = int(path.stat().st_mtime)
                info.mode = 0o644
                tar.addfile(info, io.BytesIO(data))
            else:
                tar.add(path, arcname=name, recursive=False, filter=_anonymous)
    return buffer.getvalue()


def _anonymous(info: tarfile.TarInfo) -> tarfile.TarInfo:
    info.uid = info.gid = 0
    info.uname = info.gname = ""
    return info
