"""Edit a project's task brief and agent settings in the terminal editor."""

import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from typing import Callable, Optional

from .config import CONFIG_FILENAME, ConfigurationError, default_config_text, load_agent_commands
from .documents import find_task


TASK_HEADER = (
    "<!-- agent-run: Write the research question, the data or sources to use,\n"
    "constraints, and what a convincing answer looks like. This comment is\n"
    "removed. Save and close the editor to continue; leave the file empty to cancel. -->\n"
)


# Any agent-run comment is dropped on save, even if the user edited inside it.
RUNNER_COMMENT = re.compile(r"<!-- agent-run:.*?-->\n?", re.DOTALL)


def reference_comment(text: str) -> str:
    """Show ``text`` below the brief while editing; it is not saved."""
    return (
        "\n\n<!-- agent-run: Reference from the brief check. Copy what you need above "
        "this comment. The whole comment is removed when you save.\n\n"
        + text.replace("-->", "- ->") + "\n-->\n"
    )


class EditCancelled(RuntimeError):
    """The user left a required file empty or gave up on fixing it."""


def interactive() -> bool:
    return sys.stdin.isatty() and sys.stdout.isatty()


def editor_command() -> list[str]:
    for variable in ("VISUAL", "EDITOR"):
        if os.environ.get(variable):
            return shlex.split(os.environ[variable])
    for fallback in ("nano", "vi"):
        if shutil.which(fallback):
            return [fallback]
    raise RuntimeError("no terminal editor found; set VISUAL or EDITOR")


def open_editor(text: str, suffix: str) -> str:
    """Return ``text`` after the user edited it in their terminal editor."""
    with tempfile.TemporaryDirectory(prefix="agent-run-") as temporary:
        path = Path(temporary) / f"edit{suffix}"
        path.write_text(text, encoding="utf-8")
        result = subprocess.run([*editor_command(), str(path)], check=False)
        if result.returncode != 0:
            raise EditCancelled(f"editor exited with status {result.returncode}")
        return path.read_text(encoding="utf-8")


def _confirm(question: str) -> bool:
    try:
        return input(question).strip().lower() in ("", "y", "yes")
    except EOFError:
        return False


def edit_task(folder: Path, *, reference: Optional[str] = None) -> Path:
    """Write or revise the task brief; an empty result keeps the old file.

    ``reference``, such as a brief check, is shown in a comment that is not saved.
    """
    path = find_task(folder) or folder / "TASK.md"
    current = path.read_text(encoding="utf-8") if path.is_file() else ""
    note = reference_comment(reference) if reference else ""
    edited = open_editor(TASK_HEADER + current + note, ".md")
    brief = RUNNER_COMMENT.sub("", edited).strip()
    if not brief:
        raise EditCancelled(f"{path.name} is empty; nothing was saved")
    if brief + "\n" != current:
        path.write_text(brief + "\n", encoding="utf-8")
        print(f"Saved {path.name}")
    return path


def edit_config(folder: Path, validate: Callable[[Path], object] = load_agent_commands) -> Path:
    """Edit ``agent-run.json`` until it is valid; the old file stays on cancel."""
    path = folder / CONFIG_FILENAME
    text = path.read_text(encoding="utf-8") if path.is_file() else default_config_text()
    while True:
        text = open_editor(text, ".json")
        try:
            json.loads(text)
            with tempfile.TemporaryDirectory(prefix="agent-run-") as temporary:
                (Path(temporary) / CONFIG_FILENAME).write_text(text, encoding="utf-8")
                validate(Path(temporary))
        except (json.JSONDecodeError, ConfigurationError) as error:
            print(f"agent-run: {CONFIG_FILENAME} is invalid: {error}", file=sys.stderr)
            if not _confirm("Edit again? [Y/n]: "):
                raise EditCancelled(f"{CONFIG_FILENAME} was not saved") from error
            continue
        break
    if not path.is_file() or path.read_text(encoding="utf-8") != text:
        path.write_text(text, encoding="utf-8")
        print(f"Saved {path.name}")
    return path
