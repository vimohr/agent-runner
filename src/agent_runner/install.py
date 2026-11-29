"""Identify this installation so that a remote host can run the same code."""

from importlib import metadata
import json
import re
from typing import Optional

from . import __version__


DISTRIBUTION = "agent-runner"
COMMIT_LENGTH = 12


def git_source() -> Optional[tuple[str, str]]:
    """Return the Git URL and commit this package was installed from.

    ``None`` for editable or local-path installs, which a remote host cannot
    fetch.
    """
    try:
        text = metadata.distribution(DISTRIBUTION).read_text("direct_url.json")
    except metadata.PackageNotFoundError:
        return None
    if not text:
        return None
    source = json.loads(text)
    vcs = source.get("vcs_info", {})
    url = source.get("url", "")
    if vcs.get("vcs") != "git" or not vcs.get("commit_id") or url.startswith("file:"):
        return None
    return url, vcs["commit_id"]


def version_string() -> str:
    source = git_source()
    return f"{__version__} ({source[1][:COMMIT_LENGTH]})" if source else __version__


def reported_commit(version_output: str) -> Optional[str]:
    """Extract the commit from ``agent-run --version`` output, if it has one."""
    match = re.search(r"\(([0-9a-f]{7,40})\)", version_output)
    return match.group(1) if match else None
