"""Ask an agent whether a task brief will lead the workflow where the user intends."""

from dataclasses import dataclass
from functools import partial
from pathlib import Path
import re
import shutil
import subprocess
from typing import Callable, Optional, Sequence

from . import editing
from .config import CONFIG_FILENAME, default_command, load_agent_commands
from .documents import find_task


VERDICTS = ("GOOD", "NEEDS CHANGES", "UNCLEAR")

CHECK_PROMPT = """\
You are an experienced research supervisor. Before an autonomous research run
starts, judge whether its task brief will produce what its author intends.

How the brief will be used: a researcher agent and a supervisor agent work on
it for many turns without asking the author anything. The supervisor first
turns the brief into a research plan of questions and milestones. The
researcher works through the plan one validated step per turn, with long
calculations allowed. Writing starts only when every plan item is done or
judged not achievable. A paper for a journal is then written, checked by the
supervisor, and refereed. Agents in such runs tend to retreat to a narrow
sub-question they can finish, or to settle for quick results, when a brief
leaves the goal, scope, or deliverables open.

The brief is in {task_name} in the current directory and is repeated below.
Other files in the directory are the project's inputs. Read them if the brief
refers to them. Do not modify any file.

----- {task_name} -----
{brief}
----- end of brief -----

Assess, concisely and concretely:

1. Intended outcome: what the author most likely wants, in one or two sentences.
2. Likely outcome: what this workflow will probably produce from the brief as
   written, and where it is likely to diverge from the intended outcome.
3. Gaps: missing or ambiguous goal, research questions, deliverables, success
   criteria, scope and out-of-scope, methods, benchmarks, data or inputs, and
   resource limits. Point out anything that invites drifting to a narrow
   sub-question.
4. Feasibility: whether the goal is realistic with the stated resources, and
   what to cut or stage if not.

Then give a revised brief that keeps the author's intent and fixes the gaps,
under the heading "## Suggested brief", as a single fenced ```markdown block.
Do not invent requirements the author did not imply. Mark choices the author
must confirm with "(confirm)".

End with exactly one line: VERDICT: GOOD, VERDICT: NEEDS CHANGES, or VERDICT: UNCLEAR.
"""

SUGGESTION = re.compile(r"## Suggested brief\s*```(?:markdown|md)?\n(.*?)\n```", re.DOTALL)
VERDICT = re.compile(r"^VERDICT: (GOOD|NEEDS CHANGES|UNCLEAR)\s*$", re.MULTILINE)


@dataclass(frozen=True)
class Assessment:
    text: str
    verdict: Optional[str]
    suggestion: Optional[str]


def check_command(folder: Path) -> tuple[str, ...]:
    """The project's supervisor command, or the standard one without a config."""
    if (folder / CONFIG_FILENAME).is_file():
        return load_agent_commands(folder).supervisor
    return default_command("supervisor")


def check_invocation(command: Sequence[str]) -> list[str]:
    """Adapt the command to run in a folder that may not be a Git repository."""
    command = list(command)
    if Path(command[0]).name == "codex" and "exec" in command and "--skip-git-repo-check" not in command:
        # Codex refuses untrusted folders, such as a fresh project or a fetched copy.
        command.insert(command.index("exec") + 1, "--skip-git-repo-check")
    return command


def parse_assessment(text: str) -> Assessment:
    verdicts = VERDICT.findall(text)
    suggestion = SUGGESTION.search(text)
    return Assessment(
        text=text.strip(),
        verdict=verdicts[-1] if verdicts else None,
        suggestion=suggestion.group(1).strip() if suggestion else None,
    )


def assess(folder: Path, command: Sequence[str]) -> Assessment:
    task = find_task(folder)
    if task is None:
        raise RuntimeError(f"{folder} has no TASK.md to check")
    if shutil.which(command[0]) is None:
        raise RuntimeError(
            f"the brief check runs the supervisor command on this machine, "
            f"but {command[0]!r} is not installed here"
        )
    prompt = CHECK_PROMPT.format(task_name=task.name, brief=task.read_text(encoding="utf-8").strip())
    print(f"Checking {task.name} with {command[0]}. This can take a few minutes.", flush=True)
    result = subprocess.run(
        [*check_invocation(command), prompt], cwd=folder, text=True,
        stdin=subprocess.DEVNULL, capture_output=True, check=False,
    )
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip().splitlines()[-5:]
        raise RuntimeError(
            f"the brief check failed with exit code {result.returncode}: " + " | ".join(detail)
        )
    if not result.stdout.strip():
        raise RuntimeError("the brief check returned no assessment")
    return parse_assessment(result.stdout)


def _choose(options: dict[str, str]) -> str:
    menu = ", ".join(f"[{key}] {label}" for key, label in options.items())
    while True:
        try:
            answer = input(f"{menu}: ").strip().lower()
        except EOFError:
            return "a"
        if answer in options:
            return answer
        print(f"Please answer one of: {', '.join(options)}.")


def review_brief(
    folder: Path, *, run_check: Optional[Callable[[Path], Assessment]] = None,
) -> bool:
    """Check the brief and let the user revise it; return whether to start the run.

    Without a brief, the user first writes one in the editor.
    """
    if find_task(folder) is None:
        if not editing.interactive():
            raise RuntimeError(f"{folder} has no TASK.md to check")
        print("No TASK.md yet. Opening your editor to write one; it is checked next.")
        editing.edit_task(folder)
    if run_check is None:
        run_check = partial(assess, command=check_command(folder))
    assessment = run_check(folder)
    fresh = True
    while True:
        if fresh:
            print("\n" + assessment.text + "\n")
            fresh = False
        if not editing.interactive():
            # Nobody can answer, so only a clean verdict lets the run start.
            if assessment.verdict == "GOOD":
                return True
            print(f"agent-run: the brief check gave {assessment.verdict or 'no verdict'}; "
                  "not starting. Revise TASK.md or run without --checkprompt.")
            return False
        print(f"Verdict: {assessment.verdict or 'none given'}")
        options = {"c": "continue", "e": "edit TASK.md"}
        if assessment.suggestion:
            options["s"] = "start from the suggested brief"
        options.update({"r": "check again", "a": "abort"})
        choice = _choose(options)
        if choice == "c":
            return True
        if choice == "a":
            return False
        if choice == "r":
            assessment = run_check(folder)
            fresh = True
            continue
        if choice == "s":
            task = find_task(folder) or folder / "TASK.md"
            task.write_text(assessment.suggestion + "\n", encoding="utf-8")
            print(f"Wrote the suggested brief to {task.name}. Opening it to adjust the (confirm) items.")
        try:
            editing.edit_task(folder, reference=assessment.text)
        except editing.EditCancelled as error:
            print(f"agent-run: {error}")
        print("Brief updated. Choose [r] to check it again or [c] to continue.")
