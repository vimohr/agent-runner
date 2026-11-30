"""Persist the next agent turn and manuscript path across runner invocations."""

from contextlib import contextmanager
import json
import os
from pathlib import Path
from typing import Iterator, Optional

from .documents import PDF_FILENAMES


# Phase budgets used so far; older checkpoints start them at zero.
COUNTERS = ("research_rounds", "revisions", "reviews")


@contextmanager
def project_checkpoint(root: Path) -> Iterator[Path]:
    directory = root / ".agent-run"
    directory.mkdir(exist_ok=True)
    # The OS releases the lock even if the runner is killed. Leave the lock
    # file in place so that all invocations lock the same inode.
    with (directory / "workflow.lock").open("a+b") as lock:
        try:
            if os.name == "nt":
                import msvcrt
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (BlockingIOError, PermissionError) as error:
            raise RuntimeError(f"Another runner is active in {root}") from error
        yield directory / "workflow.json"


def load_checkpoint(
    path: Path, mode: str, legacy_mode: str,
) -> Optional[tuple[str, Path, int, dict[str, int]]]:
    if not path.exists():
        return None
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
        step = state["step"]
        pdf = Path(state["pdf"])
        if step not in ("investigate", "assess", "write", "supervise", "edit", "review"):
            raise ValueError("unknown workflow step")
        if pdf.is_absolute() or ".." in pdf.parts or pdf.name not in PDF_FILENAMES:
            raise ValueError("invalid manuscript path")
        saved_mode = state.get("mode", legacy_mode)
        if saved_mode not in ("paper", "research"):
            raise ValueError("invalid workflow mode")
        if saved_mode == "paper" and step in ("investigate", "assess"):
            raise ValueError("invalid paper workflow step")
        if mode != saved_mode:
            flag = " --paper" if saved_mode == "paper" else ""
            raise RuntimeError(f"Pending {saved_mode} run. Resume with agent-run .{flag}")
        iteration = state.get("iteration", 1)
        if type(iteration) is not int or iteration < 1:
            raise ValueError("invalid iteration")
        counters = {name: state.get(name, 0) for name in COUNTERS}
        if any(type(value) is not int or value < 0 for value in counters.values()):
            raise ValueError("invalid phase counter")
    except (TypeError, KeyError, ValueError) as error:
        raise RuntimeError(f"Invalid workflow checkpoint {path}: {error}") from error
    return step, pdf, iteration, counters


def save_checkpoint(
    path: Path, step: str, pdf: Path, mode: str, iteration: int,
    counters: Optional[dict[str, int]] = None,
) -> None:
    temporary = path.with_suffix(".tmp")
    temporary.write_text(
        json.dumps({"step": step, "pdf": pdf.as_posix(), "mode": mode,
                    "iteration": iteration, **(counters or {})}) + "\n", encoding="utf-8",
    )
    temporary.replace(path)
