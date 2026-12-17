"""Researcher, supervisor, and independent referee orchestration loop."""

from collections import deque
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import json
from pathlib import Path
import os
import queue
import re
import shlex
import signal
import subprocess
import sys
import tempfile
import threading
import time
from typing import Optional, Sequence, TextIO

from . import __version__
from .checkpoint import load_checkpoint, project_checkpoint, save_checkpoint
from .config import (
    AgentCommands, CONFIG_FILENAME, ConfigurationError, DEFAULT_JOURNAL,
    load_agent_commands, prompt_for, reviewer_command_for,
)
from .documents import find_existing_pdf, find_task
from .dashboard import GIST_TOKEN_ENV, TURNS, RunDashboard


ROOT = Path.cwd()
PAPER = ROOT / "paper.pdf"
FEEDBACK = ROOT / "feedback.md"
REVIEWER_FEEDBACK = ROOT / "reviewer-feedback.md"
PLAN_FILENAME = "plan.md"
JOBS_FILENAME = "jobs.json"
# A recorded job that outlives this is reported to the researcher instead.
MAX_JOB_WAIT_SECONDS = 72 * 3600
JOB_POLL_SECONDS = 60
# Allows for coarse process start times and for the clock of the filesystem
# that holds jobs.json when deciding whether a PID was reused.
PID_REUSE_MARGIN_SECONDS = 60
PROC = Path("/proc")
# Waits of 2, 4, 8 and 16 seconds between commit attempts.
COMMIT_ATTEMPTS = 5
COMMIT_RETRY_SECONDS = 2.0
PLAN_ITEM =re.compile(r"^\s*[-*] \[([ xX~])\]\s*(.*)$")

# The monitor reports to the human after every turn that ends a round.
MONITOR_FILENAME = "monitor.md"
MONITOR_HISTORY_FILENAME = "monitor.jsonl"
ROUND_END_STEPS = frozenset({"assess", "supervise", "review"})
MONITOR_TIMEOUT_SECONDS = 20 * 60
MONITOR_WORDS = 150
MONITOR_TEXT_CHARS = 2000
VERDICTS = {"ON TARGET": "On target", "DRIFTING": "Drifting", "OFF TARGET": "Off target"}
VERDICT_LINE = re.compile(r"VERDICT:\s*(ON TARGET|DRIFTING|OFF TARGET)\.?", re.IGNORECASE)

COMMANDS: Optional[AgentCommands] = None
AGENT_TIMEOUT_SECONDS: Optional[float] = None
HEARTBEAT_SECONDS = 30.0
STREAM_AGENT_OUTPUT = False
DASHBOARD: Optional[RunDashboard] = None
CAPACITY_RETRY_DELAYS = (15, 30, 60)
# Target journal when agent-run.json names none and the brief does not either.
STANDARD_JOURNAL = "Physical Review Research"

LITERATURE_SEARCH_INSTRUCTION = (
    "On every turn, conduct your own thorough literature search before choosing work, "
    "drafting or revising the manuscript, or making a review decision. Search scholarly "
    "indexes or repositories relevant to the field using the question, method, and "
    "alternative terminology. Follow citations to foundational work and check recent "
    "publications and relevant preprints for the current state of the art.\n"
    "Read the closest primary sources and compare their methods, assumptions, and "
    "results with the project's proposed contribution. Cite the sources you verified "
    "using a DOI, stable URL, or other traceable reference. In your assigned output, "
    "explain what was already established and what contribution, if any, remains. "
    "If access or coverage is limited, record what you could search and qualify any "
    "novelty claims accordingly. An unsuccessful search alone cannot establish novelty."
)

SCRATCH_INSTRUCTION = (
    "Put temporary files and scratch directories under $TMPDIR, not /tmp. "
    "$TMPDIR is deleted when your turn ends, so save anything you need to keep "
    "in the project."
)


RESEARCH_PACE_INSTRUCTION = (
    "There is no deadline. The goal is a thorough and correct answer to the brief, "
    "not a quick result. Take one step of the research plan per turn and do it "
    "properly: validate methods on cases with known answers, check convergence in "
    "system size, sampling, and optimization where relevant, and look for evidence "
    "that would change the conclusion. Prefer one well-validated step over several "
    "hasty ones, and do not narrow the question to make it easier to finish.\n"
    "Run calculations that take longer than about 30 minutes in the background so "
    "that they survive the end of your turn, for example "
    "`setsid nohup <command> > <log> 2>&1 &`. Keep their outputs and logs in the "
    "project, never under $TMPDIR. Record each job in jobs.json as a JSON list of "
    'objects with "pid", "description", "log", and "wait" (true when your next step '
    "needs the result), then end your turn. Before your next turn the runner waits "
    "until every job marked wait has exited. Remove a job from jobs.json once you "
    "have read its results. Respect the resource limits in the brief."
)

PLAN_INSTRUCTION = (
    f"You own {PLAN_FILENAME}, the research plan. If it does not exist, create it "
    "from the brief: the research questions needed to reach the brief's main goal, "
    "each broken into concrete milestones such as literature review, benchmarks "
    "against known results, method development, convergence tests, production "
    "calculations, and analysis. Write every milestone as a checklist item: "
    "'- [ ]' open, '- [x]' done with a pointer to its evidence in research.md, or "
    "'- [~]' not achievable with the reason. Update the plan every turn.\n"
    "Keep the work aimed at the brief's main goal. If it has drifted to a narrow "
    "sub-question that does not advance that goal, redirect it. Mark an item done "
    "only when its result is validated and converged, and ask for benchmarks, "
    "ablations, and convergence evidence where they are missing. There is no "
    "deadline, so do not end the research early for want of time.\n"
    "Use STATUS: WRITE only when every item is done or marked not achievable, either "
    "because the questions are answered or because you judge that further progress "
    "cannot realistically be achieved with the available methods and resources. "
    "Otherwise use STATUS: CONTINUE and name the item to work on next. Jobs listed "
    f"in {JOBS_FILENAME} may still be running. Assess their setup, not their "
    "results. These rules take precedence over conflicting instructions below."
)

CONCLUSION_FILENAME = "conclusion.md"

NOVELTY_RULE = (
    "A paper is justified only if the results add something new and useful to the "
    "closest prior work: a method that does better than established ones on a measure "
    "the field cares about, a new physical or numerical result, or a negative result "
    "that settles a question the field is actively asking. A method that proves no "
    "better than established alternatives, or a negative result that prior work or "
    "simple reasoning already anticipates, does not justify a paper, however careful "
    "the work. If the brief explicitly asks for a paper in that case, follow the brief."
)

CONTRIBUTION_INSTRUCTION = (
    "Keep a short section titled Contribution in research.md. State what the results "
    "so far add to the closest prior work, and whether that justifies a paper under "
    "this rule: " + NOVELTY_RULE
)

CONCLUSION_REQUIREMENTS = (
    "With STOP, feedback.md becomes the project's conclusion for the person who wrote "
    "the brief: give the main findings with their evidence, the closest prior work, "
    "why the results do not justify a paper, and what would change that."
)

STOP_INSTRUCTION = (
    "Before deciding WRITE, judge the researcher's Contribution section in research.md, "
    "checked against your own literature search, by this rule: " + NOVELTY_RULE + "\n"
    "If the research questions are answered, or further progress is not realistic, and "
    "the results do not justify a paper, end the project with STATUS: STOP instead of "
    "WRITE. Like WRITE, STOP requires every plan item to be done or marked not "
    "achievable. " + CONCLUSION_REQUIREMENTS + " This rule takes precedence over "
    "conflicting instructions below."
)

MANUSCRIPT_STOP_INSTRUCTION = (
    "Judge whether the results justify a paper. " + NOVELTY_RULE + " If they do not, "
    "end the project with STATUS: STOP instead of sending a paper to the referee. "
    + CONCLUSION_REQUIREMENTS + "\n"
)

OUTLINE_FILENAME = "outline.md"

RESEARCH_DONE_INSTRUCTION = (
    "The research phase is over. The paper presents the evidence in research.md "
    "and the project files. Do not start new lines of research while writing. "
    "Small checks needed for correctness are fine."
)

WRITING_STANDARDS = (
    "Write for a physicist outside the subfield who reads the target journal.\n"
    f"Before drafting, write {OUTLINE_FILENAME} if it does not exist, and keep it "
    "current: the paper's message in one sentence, the three to five key results "
    "in order of importance, the figure or table that carries each key result "
    "(including a schematic of the setup or method), and a target length for the "
    "main text. Follow the journal's length norms. A regular article usually has "
    "4000 to 7000 words of main text. Build the paper around the outline. Move "
    "results that do not support its message to an appendix or the supplement, or "
    "leave them out.\n"
    "Writing standards:\n"
    "- Open the abstract and introduction with the question and why it matters. "
    "A reader should know the main finding after the abstract.\n"
    "- Define every term before using it. Use standard terminology, never working "
    "names from research.md, file names, or variable names.\n"
    "- In the text, give numbers to the precision the argument needs, usually two "
    "or three significant figures. Put full-precision values in tables, "
    "appendices, or the supplement, and do not repeat a number across sections.\n"
    "- Keep implementation details such as random seeds, optimizer settings, "
    "parameter bounds, file names, and software credits in the methods section, "
    "an appendix, or the supplement.\n"
    "- Start each paragraph with its point, then support it. Discuss prior work in "
    "the introduction and discussion rather than in the middle of the results, "
    "unless the comparison is itself a result.\n"
    "- Keep figure captions to about 60 words. Describe what is shown rather than "
    "repeating the results.\n"
    "- End with a short conclusion that states what was learned and what remains open.\n"
    "- Vary sentence length and connect related ideas so that the text reads as an "
    "argument, not a list of operations.\n"
    "When revising, resolve each request with as little text as possible. Do not "
    "answer criticism with caveats that a first-time reader would not need, and "
    "cut material that no longer serves the message. A revision should not make "
    "the paper longer unless the requested change requires it."
)

EDITING_INSTRUCTION = (
    "The supervisor has approved the paper. Make one editing pass before it goes "
    "to the referee. Do not change the science, the results, or the conclusions, "
    "and do not start new calculations. Remove repetition and numbers the argument "
    "does not need, move implementation details to the methods section, an "
    "appendix, or the supplement, define every term before its first use, shorten "
    "long captions, and check that the abstract, introduction, and conclusion "
    "state the same message. Feedback files are already addressed; read them only "
    "for context. The paper must end no longer than it started. Recompile the PDF. "
    "These instructions take precedence over conflicting instructions below."
)

MANUSCRIPT_REVIEW_INSTRUCTION = (
    "Judge the paper as a reader of the target journal outside the subfield would. "
    "Besides correctness, assess whether the main finding is clear from the "
    f"abstract, whether the paper follows a sound {OUTLINE_FILENAME}, whether every "
    "term is defined before use, whether the text is free of working names, "
    "unneeded precision, and implementation detail, and whether its length suits "
    "the journal. Request cuts as readily as additions. Do not request caveats or "
    "citations that only anticipate unlikely objections. Use STATUS: READY when the "
    "paper is correct and clear. Do not hold it back for further polish."
)

REFEREE_READABILITY_INSTRUCTION = (
    "Clarity for the journal's broad readership is part of your assessment. Note "
    "where the message is hard to find, terms are undefined, detail obscures the "
    "argument, or the paper is longer than its content needs. Requests to shorten "
    "or restructure are legitimate referee requests."
)

AUTHORSHIP_INSTRUCTION = (
    "Author names, affiliations, the corresponding author, conflict-of-interest and "
    "funding statements, and the authors' own verification statements in any AI-use "
    "disclosure are supplied by the human authors at submission. Leave clearly "
    "marked placeholders for them. Placeholders must not block a decision or count "
    "against the paper."
)


@dataclass
class Progress:
    """Turns spent in each budgeted part of the workflow."""

    research_rounds: int = 0
    revisions: int = 0
    reviews: int = 0


class ModelCapacityError(RuntimeError):
    """An agent exited because its selected model was temporarily at capacity."""


def _elapsed(seconds: float) -> str:
    minutes, remainder = divmod(int(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f"{hours}h {minutes}m {remainder}s"
    if minutes:
        return f"{minutes}m {remainder}s"
    return f"{remainder}s"


def _stop_process(process: subprocess.Popen[str]) -> None:
    """Stop the agent and any subprocesses it started."""
    if process.poll() is not None:
        return

    try:
        os.killpg(process.pid, signal.SIGTERM)
    except (AttributeError, ProcessLookupError, PermissionError):
        process.terminate()

    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except (AttributeError, ProcessLookupError, PermissionError):
            process.kill()


def select_pdf(project_root: Path) -> Path:
    # TASK.md-only projects continue to create paper.pdf at the root.
    return find_existing_pdf(project_root) or project_root / "paper.pdf"


def pdf_project_path() -> str:
    return PAPER.relative_to(ROOT).as_posix()


def run(
    cmd: Sequence[str],
    cwd: Optional[Path] = None,
    *,
    label: str = "agent",
    terminal_label: Optional[str] = None,
    timeout: Optional[float] = None,
) -> str:
    """Run an agent with a private scratch directory removed after it exits.

    ``timeout`` tightens the run-wide agent timeout for this call.
    """
    scratch_root = ROOT / ".agent-run" / "tmp"
    scratch_root.mkdir(parents=True, exist_ok=True)
    # Agents otherwise fill the shared /tmp, which breaks later agents and mail.
    # Cleanup is best effort: a stray child may still hold files open.
    with tempfile.TemporaryDirectory(
        dir=scratch_root, prefix=f"{label.split()[0]}-", ignore_cleanup_errors=True,
    ) as scratch:
        environment = {
            key: value for key, value in os.environ.items() if key != GIST_TOKEN_ENV
        }
        environment.update(TMPDIR=scratch, TMP=scratch, TEMP=scratch)
        return _run_process(
            cmd, cwd, environment, label=label, terminal_label=terminal_label,
            timeout=timeout,
        )


def _run_process(
    cmd: Sequence[str],
    cwd: Optional[Path],
    environment: dict[str, str],
    *,
    label: str,
    terminal_label: Optional[str],
    timeout: Optional[float] = None,
) -> str:
    """Run an agent, logging all output and optionally streaming it live."""
    limits = [limit for limit in (AGENT_TIMEOUT_SECONDS, timeout) if limit is not None]
    time_limit = min(limits) if limits else None
    working_directory = cwd or ROOT
    log_directory = ROOT / ".agent-run"
    log_directory.mkdir(exist_ok=True)
    log_path = log_directory / "agent-run.log"
    started = time.monotonic()
    terminal_label = terminal_label or label
    display_command = shlex.join(cmd[:-1]) + " <prompt>"

    process = subprocess.Popen(
        cmd,
        cwd=working_directory,
        env=environment,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        bufsize=1,
        errors="replace",
        start_new_session=True,
    )

    print(
        f"[{terminal_label}] started PID {process.pid}. "
        f"Log: {log_path}"
    )

    output: queue.Queue[tuple[str, Optional[str]]] = queue.Queue()

    def read_stream(name: str, stream: TextIO) -> None:
        try:
            for line in stream:
                output.put((name, line))
        finally:
            output.put((name, None))

    assert process.stdout is not None
    assert process.stderr is not None
    readers = [
        threading.Thread(
            target=read_stream,
            args=("stdout", process.stdout),
            daemon=True,
        ),
        threading.Thread(
            target=read_stream,
            args=("stderr", process.stderr),
            daemon=True,
        ),
    ]
    for reader in readers:
        reader.start()

    stdout: list[str] = []
    recent_stdout: deque[str] = deque(maxlen=6)
    recent_stderr: deque[str] = deque(maxlen=6)
    capacity_error = False
    completed_streams = 0
    next_heartbeat = started + HEARTBEAT_SECONDS
    timed_out = False

    with log_path.open("a", encoding="utf-8", buffering=1) as log:
        def write_log(message: str) -> None:
            log.write(message)
            if DASHBOARD is not None:
                DASHBOARD.record_log(message)

        timestamp = time.strftime("%Y-%m-%d %H:%M:%S %z")
        write_log(
            f"\n=== {timestamp} | {label} | PID {process.pid} ===\n"
            f"cwd: {working_directory}\ncommand: {display_command}\n"
        )

        try:
            while completed_streams < len(readers):
                now = time.monotonic()
                if (
                    time_limit is not None
                    and now - started >= time_limit
                    and not timed_out
                    and process.poll() is None
                ):
                    timed_out = True
                    detail = (
                        f"timed out after {_elapsed(now - started)}; "
                        f"stopping PID {process.pid}."
                    )
                    print(f"[{terminal_label}] {detail}", file=sys.stderr, flush=True)
                    write_log(f"[{label}] {detail}\n")
                    _stop_process(process)

                if (
                    now >= next_heartbeat
                    and not timed_out
                    and process.poll() is None
                ):
                    detail = (
                        f"still running (PID {process.pid}, "
                        f"elapsed {_elapsed(now - started)})."
                    )
                    print(f"[{terminal_label}] {detail}", file=sys.stderr, flush=True)
                    write_log(f"[{label}] {detail}\n")
                    next_heartbeat = now + HEARTBEAT_SECONDS
                    if DASHBOARD is not None:
                        DASHBOARD.heartbeat()

                try:
                    stream_name, line = output.get(timeout=0.25)
                except queue.Empty:
                    continue

                if line is None:
                    completed_streams += 1
                    continue

                if STREAM_AGENT_OUTPUT:
                    destination = sys.stdout if stream_name == "stdout" else sys.stderr
                    print(line, end="", file=destination, flush=True)
                write_log(f"[{stream_name}] {line}")
                stripped = line.strip()
                if stripped:
                    recent = recent_stdout if stream_name == "stdout" else recent_stderr
                    recent.append(stripped[-300:])
                if "model is at capacity" in line.lower():
                    capacity_error = True
                if stream_name == "stdout":
                    stdout.append(line)
        except KeyboardInterrupt:
            detail = f"interrupted; stopping PID {process.pid}."
            print(f"[{terminal_label}] {detail}", file=sys.stderr, flush=True)
            write_log(f"[{label}] {detail}\n")
            _stop_process(process)
            raise

        returncode = process.wait()
        elapsed = _elapsed(time.monotonic() - started)
        write_log(f"=== exit {returncode} | elapsed {elapsed} ===\n")

    if (timed_out or returncode != 0) and not STREAM_AGENT_OUTPUT:
        recent = recent_stderr or recent_stdout
        if recent:
            print(f"[{terminal_label}] recent agent output:", file=sys.stderr)
            for line in recent:
                print(f"  {line}", file=sys.stderr)

    if timed_out:
        raise RuntimeError(
            f"{label} exceeded the {time_limit:g}s timeout. "
            f"See {log_path}."
        )

    if returncode != 0:
        if capacity_error:
            raise ModelCapacityError(
                f"{label} model was at capacity (exit {returncode}). "
                f"See {log_path}."
            )
        raise RuntimeError(
            f"{label} failed with exit code {returncode}. See {log_path}."
        )

    print(f"[{terminal_label}] finished successfully in {elapsed}.")
    return "".join(stdout)


def run_with_capacity_retry(
    cmd: Sequence[str], *, label: str, terminal_label: str,
    result_path: Optional[Path] = None,
) -> str:
    attempts = len(CAPACITY_RETRY_DELAYS) + 1
    for attempt in range(1, attempts + 1):
        try:
            return run(cmd, label=label, terminal_label=terminal_label)
        except ModelCapacityError as error:
            if attempt == attempts:
                raise RuntimeError(
                    f"{label} model remained at capacity after {attempts} "
                    f"attempts. See {ROOT / '.agent-run' / 'agent-run.log'}."
                ) from error
            delay = CAPACITY_RETRY_DELAYS[attempt - 1]
            if result_path is not None:
                result_path.unlink(missing_ok=True)
            print(
                f"[{terminal_label}] model at capacity; retrying in {delay}s "
                f"(attempt {attempt + 1}/{attempts}).",
                file=sys.stderr, flush=True,
            )
            time.sleep(delay)
    raise AssertionError("unreachable")


def validate_pdf() -> None:
    pdf_path = pdf_project_path()
    if not PAPER.exists():
        raise RuntimeError(f"Researcher did not create {pdf_path}")

    if PAPER.stat().st_size < 1000:
        raise RuntimeError(f"{pdf_path} appears invalid or empty")


def commit_researcher_changes(
    iteration: int, *, investigating: bool = False, message: Optional[str] = None,
) -> None:
    """Commit project changes while keeping runner and reviewer files out.

    Background jobs keep writing into the project during the commit, and git
    fails when a file changes while it is read. Such failures clear within
    seconds, so the whole commit is retried before the error is raised.
    """
    for attempt in range(1, COMMIT_ATTEMPTS + 1):
        try:
            _commit_researcher_changes_once(investigating, message)
            return
        except subprocess.CalledProcessError as error:
            if attempt == COMMIT_ATTEMPTS:
                raise
            delay = COMMIT_RETRY_SECONDS * 2 ** (attempt - 1)
            print(
                f"agent-run: commit failed ({error}); a background job may be writing "
                f"files. Retrying in {delay:g}s.", file=sys.stderr, flush=True,
            )
            time.sleep(delay)


def _commit_researcher_changes_once(investigating: bool, message: Optional[str] = None) -> None:
    def researcher_paths(*git_args: str) -> list[str]:
        result = subprocess.run(
            ["git", *git_args], cwd=ROOT, check=True, capture_output=True,
        )
        return [
            ":(literal)" + os.fsdecode(path)
            for path in result.stdout.split(b"\0")
            if path and path.split(b"/", 1)[0] not in {
                b".agent-run", b"feedback.md", b"reviewer-feedback.md",
                b"agent-run.json",
            }
        ]

    def git_with_paths(*git_args: str, paths: list[str]) -> None:
        # Pass paths on stdin: thousands of output files exceed the argument limit.
        subprocess.run(
            ["git", *git_args, "--pathspec-from-file=-", "--pathspec-file-nul"],
            cwd=ROOT, check=True, input=b"\0".join(os.fsencode(path) for path in paths),
        )

    # Git reports explicitly excluded ignored paths as an error to `git add`.
    # Enumerate tracked and non-ignored untracked files instead.
    paths = researcher_paths(
        "ls-files", "-z", "--cached", "--others", "--exclude-standard",
    )
    if paths:
        git_with_paths("add", "-A", paths=paths)
    staged_paths = researcher_paths("diff", "--cached", "--name-only", "-z")
    if not staged_paths:
        print("No researcher changes to commit.")
        return

    subject = "update investigation" if investigating else "update paper"
    git_with_paths(
        "commit", "--only", "-m", message or f"Researcher: {subject}", paths=staged_paths,
    )


def write_conclusion(iteration: int) -> Path:
    """Keep the supervisor's STOP report as the project's committed conclusion."""
    report = FEEDBACK.read_text(encoding="utf-8").strip().splitlines()[:-1]
    path = ROOT / CONCLUSION_FILENAME
    path.write_text(
        "# Conclusion\n\nThe supervisor ended the project without a paper because the "
        "results do not justify one.\n\n" + "\n".join(report).strip() + "\n",
        encoding="utf-8",
    )
    commit_researcher_changes(iteration, message="Supervisor: conclude without a paper")
    return path


def recover_status(path: Path, lines: list[str], output: Optional[str], statuses: set[str]) -> list[str]:
    """Make the report end with the decision the agent's final message ends with.

    Agents occasionally rewrite their report and put the STATUS line only in
    their reply, add text to the STATUS line, or add text such as a source
    list after it. The report is repaired only when the reply ends with a
    valid decision and the report holds no different one; text that shared
    the STATUS line stays where it was.
    """
    if not isinstance(output, str) or re.fullmatch(r"STATUS: [A-Z]+", lines[-1].strip()):
        return lines
    replies = [line.strip() for line in output.splitlines() if line.strip()]
    match = re.fullmatch(r"STATUS: ([A-Z]+)", replies[-1]) if replies else None
    if match is None or match.group(1) not in statuses:
        return lines
    decision = replies[-1]
    status_lines = [
        (index, re.match(r"STATUS:\s*([A-Z]+)\b[\s.:;,-]*(.*)", line.strip()))
        for index, line in enumerate(lines) if line.strip().startswith("STATUS:")
    ]
    if any(found is None or found.group(1) != match.group(1) for _, found in status_lines):
        return lines
    if status_lines:
        remainders = {index: found.group(2) for index, found in status_lines}
        kept = []
        for index, line in enumerate(lines):
            if index not in remainders:
                kept.append(line)
            elif remainders[index]:
                kept.append(remainders[index])
        lines = kept
        path.write_text("\n".join(lines).rstrip() + f"\n\n{decision}\n", encoding="utf-8")
        problem = f"did not end with its {decision} line; moved the decision to the end"
    else:
        with path.open("a", encoding="utf-8") as handle:
            handle.write(f"\n\n{decision}\n")
        problem = f"had no STATUS line; using {decision} from the agent's final message"
    print(f"agent-run: {path.name} {problem}.", file=sys.stderr)
    return [*lines, decision]


def validate_decision(
    path: Path, role: str, statuses: set[str], output: Optional[str] = None,
) -> str:
    """Return the decision that ends ``path``, recovering it from ``output`` if missing."""
    if not path.is_file():
        raise RuntimeError(f"{role} did not create {path.name}")
    lines = path.read_text(encoding="utf-8").strip().splitlines()
    if not lines:
        raise RuntimeError(f"{path.name} is empty")
    lines = recover_status(path, lines, output, statuses)
    match = re.fullmatch(r"STATUS: ([A-Z]+)", lines[-1].strip())
    if match is None or match.group(1) not in statuses:
        raise RuntimeError(
            f"{path.name} must end with exactly one of: "
            + ", ".join(f"STATUS: {status}" for status in sorted(statuses))
        )
    if sum(line.strip().startswith("STATUS:") for line in lines) != 1:
        raise RuntimeError(f"{path.name} must contain exactly one STATUS line")
    return match.group(1)


def validate_reviewer_feedback(output: Optional[str] = None) -> str:
    return validate_decision(
        REVIEWER_FEEDBACK, "Reviewer", {"ACCEPT", "REVISE", "REJECT"}, output
    )


def render_prompt(
    template: str, *, guidance: Sequence[str] = (), literature_search: bool = True,
    **values: object,
) -> str:
    """Replace the documented, deliberately explicit prompt placeholders.

    ``guidance`` holds runner rules that precede the configurable template.
    """
    # Ignore superseded lines from older generated project configs.
    prompt = "\n".join(
        line for line in template.splitlines()
        if "{{iteration}}" not in line
        and line.strip() != "Do a thorough literature analysis for context when appropriate."
    )
    for name, value in values.items():
        prompt = prompt.replace(f"{{{{{name}}}}}", str(value))
    preamble = [LITERATURE_SEARCH_INSTRUCTION] if literature_search else []
    return "\n\n".join([*preamble, SCRATCH_INSTRUCTION, *guidance, prompt.strip()]) + "\n"


def journal_instruction(journal: str, *, paper_mode: bool = False) -> str:
    if journal == DEFAULT_JOURNAL:
        task = find_task(ROOT)
        if task and not paper_mode:
            return (
                f"Use the project brief in {task.name} to determine the paper's "
                "audience and disciplinary conventions. If it names a target journal, "
                "consult its current official guidance. Otherwise, target "
                f"{STANDARD_JOURNAL}: before starting, consult its current official "
                "scope, author instructions, article format, and editorial criteria.\n\n"
            )
        journal = STANDARD_JOURNAL
    # Kept for configurations that name the former generic default explicitly.
    if journal == "Physical Review style journal":
        return (
            f"IMPORTANT — Target style: {journal}. Before starting, consult "
            "the current official Physical Review family author guidance, "
            "scope, paper style, and editorial criteria. Apply that general "
            "style without assuming rules for a specific journal title.\n\n"
        )
    return (
        f"IMPORTANT — Target journal: {journal}. Before starting, consult "
        "the current official scope, author instructions, article format, "
        "paper style, and editorial or review criteria for this exact journal. "
        "Apply those requirements when writing or assessing the paper. "
        "They take precedence over general physics-journal conventions.\n\n"
    )


def project_prompt(template: str, *, investigating: bool, paper_mode: bool,
                   guidance: Sequence[str] = (), **instructions: str) -> str:
    task = find_task(ROOT)
    if investigating and task is None:
        raise RuntimeError("Restore TASK.md or task.md to resume the investigation.")
    instructions["task_instruction"] = (
        f"Read {task.name} and use it as the project brief." if task else ""
    )
    if not paper_mode and not investigating and task and (ROOT / "research.md").is_file():
        instructions["task_instruction"] += (
            " Use research.md and its supporting evidence to write or assess the paper."
        )
    # Older or customized templates can omit placeholders. Keep the handoff
    # visible to both roles in that case.
    missing = [
        value for key, value in instructions.items()
        if value and "{{" + key + "}}" not in template
    ]
    return render_prompt(
        "\n".join([*missing, template]), guidance=guidance,
        pdf_path=pdf_project_path(), **instructions,
    )


def run_researcher(iteration: int, *, investigating: bool = False, paper_mode: bool = False,
                   editing: bool = False) -> str:
    feedback_instruction = (
        "Read feedback.md and reviewer-feedback.md when present. "
        "Supervisor feedback takes priority if the two conflict."
    )
    if FEEDBACK.exists():
        feedback_instruction += """

Read feedback.md carefully.

Address every CRITICAL and MAJOR issue.
Address MINOR issues when appropriate."""

    if REVIEWER_FEEDBACK.exists():
        feedback_instruction += """

Read reviewer-feedback.md carefully. Address outstanding referee requests
that apply to your current phase of work."""

    if COMMANDS is None:
        raise RuntimeError("Agent commands have not been configured")

    if investigating:
        guidance = [RESEARCH_PACE_INSTRUCTION, CONTRIBUTION_INSTRUCTION]
    else:
        guidance = [WRITING_STANDARDS, AUTHORSHIP_INSTRUCTION]
        if editing:
            guidance.insert(0, EDITING_INSTRUCTION)
        if not paper_mode:
            guidance.insert(0, RESEARCH_DONE_INSTRUCTION)
    name = "investigation_prompt" if investigating else "researcher_prompt"
    prompt = project_prompt(
        prompt_for(COMMANDS, name), investigating=investigating, paper_mode=paper_mode,
        guidance=guidance, feedback_instruction=feedback_instruction,
    )
    if investigating:
        label = "researcher (investigation)"
    else:
        label = "researcher (editing)" if editing else "researcher"
    if not investigating:
        prompt = journal_instruction(COMMANDS.journal, paper_mode=paper_mode) + prompt

    return run_with_capacity_retry(
        [*COMMANDS.researcher, prompt],
        label=label, terminal_label=f"{label} iteration {iteration}",
    )


def run_supervisor(iteration: int, *, investigating: bool = False, paper_mode: bool = False) -> str:
    if COMMANDS is None:
        raise RuntimeError("Agent commands have not been configured")

    reviewer_instruction = (
        "Read reviewer-feedback.md as historical context. It may explain why an "
        "earlier draft was returned. Verify that the "
        "current evidence addresses the referee's substantive concerns."
        if REVIEWER_FEEDBACK.exists() else ""
    )
    if investigating:
        guidance = [PLAN_INSTRUCTION, STOP_INSTRUCTION]
    else:
        guidance = [MANUSCRIPT_REVIEW_INSTRUCTION, AUTHORSHIP_INSTRUCTION]
        if not paper_mode:
            guidance.insert(0, RESEARCH_DONE_INSTRUCTION)
    name = "investigation_supervisor_prompt" if investigating else "supervisor_prompt"
    prompt = project_prompt(
        prompt_for(COMMANDS, name), investigating=investigating, paper_mode=paper_mode,
        guidance=guidance, reviewer_feedback_instruction=reviewer_instruction,
    )
    label = "supervisor (investigation)" if investigating else "supervisor"
    if not investigating:
        prompt = journal_instruction(COMMANDS.journal, paper_mode=paper_mode) + prompt
        if not paper_mode and find_task(ROOT):
            prompt += (
                "An additional decision is available for this task. If a scientific "
                "gap requires further investigation, specify the work in feedback.md "
                "and end with STATUS: RESEARCH. Use REVISE for manuscript changes.\n"
                + MANUSCRIPT_STOP_INSTRUCTION
            )
        prompt += (
            f"After {COMMANDS.max_revision_rounds} consecutive REVISE decisions the "
            "draft goes to the referee regardless, so ask for the changes that matter most.\n"
        )
    return run_with_capacity_retry(
        [*COMMANDS.supervisor, prompt],
        label=label, terminal_label=f"{label} iteration {iteration}",
        result_path=FEEDBACK,
    )


def run_reviewer(iteration: int, *, paper_mode: bool = False) -> str:
    if COMMANDS is None:
        raise RuntimeError("Agent commands have not been configured")
    reviewer_prompt = prompt_for(COMMANDS, "reviewer_prompt")
    prompt = journal_instruction(COMMANDS.journal, paper_mode=paper_mode) + render_prompt(
        reviewer_prompt, guidance=[REFEREE_READABILITY_INSTRUCTION, AUTHORSHIP_INSTRUCTION],
        pdf_path=pdf_project_path(),
    )
    return run_with_capacity_retry(
        [*reviewer_command_for(COMMANDS), prompt],
        label="reviewer",
        terminal_label=f"reviewer iteration {iteration}",
        result_path=REVIEWER_FEEDBACK,
    )


def monitor_instruction(report_path: str, previous: Optional[dict]) -> str:
    """Runner rules for the monitor; they fix the report format the dashboard parses."""
    instruction = (
        "You observe this run for the human who wrote the brief. Do not direct the "
        "agents, edit project files, start calculations or search the literature. "
        f"Give your report as your final message, in at most {MONITOR_WORDS} words of "
        "plain text: what the last round did, what is running now, and whether the work "
        "is on target, naming the most important concern if there is one. End with "
        "exactly one line: VERDICT: ON TARGET, VERDICT: DRIFTING or VERDICT: OFF TARGET. "
        f"If you can write files, also save the same report to {report_path}. Do not "
        "mention whether you could save it. These rules take precedence over "
        "conflicting instructions below."
    )
    if previous:
        verdict = (previous.get("verdict") or "none").upper()
        instruction += (
            f"\nYour report after {str(previous.get('phase', '')).lower()} round "
            f"{previous.get('round')} was:\n{previous.get('text', '')}\nVERDICT: {verdict}\n"
            "Say what has changed since then."
        )
    return instruction


def parse_monitor_report(report: str) -> tuple[str, Optional[str]]:
    """Split a monitor report into its text and its verdict, if it gave one."""
    lines = report.strip().splitlines()
    verdict = None
    for index in range(len(lines) - 1, -1, -1):
        # Tolerate Markdown emphasis around the verdict line.
        match = VERDICT_LINE.fullmatch(lines[index].strip().strip("*_` ").strip())
        if match:
            verdict = VERDICTS[match.group(1).upper()]
            del lines[index]
            break
    text = "\n".join(lines).strip()
    if len(text) > MONITOR_TEXT_CHARS:
        text = text[:MONITOR_TEXT_CHARS - 1].rstrip() + "…"
    return text, verdict


def latest_monitor_summary(directory: Path) -> Optional[dict]:
    """The last summary in ``directory``'s monitor history, if any."""
    path = directory / MONITOR_HISTORY_FILENAME
    if not path.is_file():
        return None
    for line in reversed(path.read_text(encoding="utf-8").splitlines()):
        try:
            summary = json.loads(line)
        except json.JSONDecodeError:
            # A line cut short when the runner was killed mid-write.
            continue
        if isinstance(summary, dict) and isinstance(summary.get("text"), str):
            return summary
    return None


def run_monitor(step: str, iteration: int) -> dict:
    """Have the monitor summarize the round that ``step`` ended and record it."""
    if COMMANDS is None or COMMANDS.monitor is None:
        raise RuntimeError("No monitor command is configured")
    directory = ROOT / ".agent-run"
    report_path = directory / MONITOR_FILENAME
    report_path.unlink(missing_ok=True)
    task = find_task(ROOT)
    task_instruction = f"Read {task.name}. It is the brief the run must follow." if task else ""
    template = prompt_for(COMMANDS, "monitor_prompt")
    if task_instruction and "{{task_instruction}}" not in template:
        template = task_instruction + "\n" + template
    prompt = render_prompt(
        template,
        guidance=[monitor_instruction(
            report_path.relative_to(ROOT).as_posix(), latest_monitor_summary(directory),
        )],
        literature_search=False,
        pdf_path=pdf_project_path(),
        task_instruction=task_instruction,
    )
    output = run(
        [*COMMANDS.monitor, prompt], label="monitor",
        terminal_label=f"monitor round {iteration}", timeout=MONITOR_TIMEOUT_SECONDS,
    )
    # The saved report avoids any transcript an agent prints with its final message.
    report = report_path.read_text(encoding="utf-8") if report_path.is_file() else output
    text, verdict = parse_monitor_report(report)
    if not text:
        raise RuntimeError("the monitor returned an empty report")
    summary = {
        "time": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "phase": TURNS[step][0], "round": iteration, "verdict": verdict, "text": text,
    }
    with (directory / MONITOR_HISTORY_FILENAME).open("a", encoding="utf-8") as history:
        history.write(json.dumps(summary) + "\n")
    return summary


def report_round(step: str, iteration: int) -> None:
    """Publish the monitor's summary of a finished round, if a monitor is configured."""
    if COMMANDS is None or COMMANDS.monitor is None:
        return
    if DASHBOARD is not None:
        DASHBOARD.update(step, iteration, "Running", agent="Monitor")
    try:
        summary = run_monitor(step, iteration)
    except (RuntimeError, OSError) as error:
        # The summary only informs the human, so its failure must not end the run.
        print(f"agent-run: no monitor summary for this round: {error}", file=sys.stderr)
        return
    print(f"Monitor: {summary['verdict'] or 'no verdict'}")
    if DASHBOARD is not None:
        DASHBOARD.record_summary(summary)


def validate_research() -> None:
    record = ROOT / "research.md"
    if not record.is_file() or not record.read_text(encoding="utf-8").strip():
        raise RuntimeError("Researcher must record the investigation in research.md")


def open_plan_items() -> Optional[list[str]]:
    """Return the open items of plan.md, or None when it has no checklist."""
    path = ROOT / PLAN_FILENAME
    if not path.is_file():
        return None
    items = [
        match for match in map(PLAN_ITEM.match, path.read_text(encoding="utf-8").splitlines())
        if match
    ]
    if not items:
        return None
    return [match.group(2).strip() for match in items if match.group(1) == " "]


def _job_alive(pid: int) -> bool:
    """Whether pid is a running process of this user.

    The researcher starts its jobs as the runner's user, so a process of another
    user holds the PID of a job that has ended.
    """
    try:
        os.kill(pid, 0)
    except (ProcessLookupError, PermissionError):
        return False
    return True


def _process_start_time(pid: int, proc: Path = PROC) -> Optional[float]:
    """When pid started, in seconds since the epoch, or None where /proc cannot tell."""
    try:
        stat = (proc / str(pid) / "stat").read_bytes()
        system = (proc / "stat").read_text(encoding="ascii")
    except OSError:
        return None
    boot = next((line.split()[1] for line in system.splitlines() if line.startswith("btime ")), None)
    if boot is None:
        return None
    # The command name in parentheses may contain spaces; the start time is field 22.
    ticks = int(stat.rpartition(b")")[2].split()[19])
    return int(boot) + ticks / os.sysconf("SC_CLK_TCK")


def _pid_reused(pid: int, recorded_at: float) -> bool:
    """Whether pid belongs to a process that started after jobs.json was written.

    A recorded job started before it was recorded, so such a process took over
    the PID of a job that ended, for example in a reboot.
    """
    started = _process_start_time(pid)
    return started is not None and started > recorded_at + PID_REUSE_MARGIN_SECONDS


def pending_jobs() -> list[dict]:
    """Running jobs from jobs.json that the researcher's next step waits for."""
    path = ROOT / JOBS_FILENAME
    if not path.is_file():
        return []
    try:
        recorded_at = path.stat().st_mtime
        jobs = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        # An agent wrote it; a malformed file must not end a long run.
        print(f"agent-run: not waiting on unreadable {JOBS_FILENAME}: {error}", file=sys.stderr)
        return []
    if not isinstance(jobs, list):
        print(f"agent-run: not waiting on {JOBS_FILENAME}: expected a JSON list", file=sys.stderr)
        return []
    return [
        job for job in jobs
        if isinstance(job, dict) and job.get("wait", True) is not False
        and type(job.get("pid")) is int and job["pid"] > 1 and _job_alive(job["pid"])
        and not _pid_reused(job["pid"], recorded_at)
    ]


def wait_for_jobs(step: str, iteration: int) -> None:
    jobs = pending_jobs()
    if not jobs:
        return
    started = time.monotonic()
    names = ", ".join(str(job.get("description") or job["pid"]) for job in jobs)
    print(f"Waiting for {len(jobs)} background job(s): {names}", flush=True)
    if DASHBOARD is not None:
        DASHBOARD.update(step, iteration, "Waiting for jobs")
    while jobs:
        if time.monotonic() - started >= MAX_JOB_WAIT_SECONDS:
            print(
                f"Background jobs still running after {_elapsed(MAX_JOB_WAIT_SECONDS)}; "
                "continuing without them.", file=sys.stderr, flush=True,
            )
            break
        time.sleep(JOB_POLL_SECONDS)
        if DASHBOARD is not None:
            DASHBOARD.heartbeat()
        jobs = pending_jobs()
    print(f"Background jobs done after {_elapsed(time.monotonic() - started)}.")
    if DASHBOARD is not None:
        DASHBOARD.update(step, iteration, "Running")


def add_runner_note(note: str) -> None:
    """Tell the researcher why the runner overrode the supervisor's decision."""
    with FEEDBACK.open("a", encoding="utf-8") as stream:
        stream.write(f"\n\nRunner note: {note}\n")
    print(f"agent-run: {note}")


def research_budget_used(progress: Progress) -> bool:
    assert COMMANDS is not None
    return progress.research_rounds >= COMMANDS.max_research_rounds


def advance(step: str, iteration: int, progress: Progress, *, paper_mode: bool) -> str:
    """Run one turn. Only a validated result advances the checkpoint."""
    if COMMANDS is None:
        raise RuntimeError("Agent commands have not been configured")

    if step == "investigate":
        wait_for_jobs(step, iteration)
        run_researcher(iteration, investigating=True)
        validate_research()
        commit_researcher_changes(iteration, investigating=True)
        progress.research_rounds += 1
        return "assess"

    if step == "assess":
        validate_research()
        FEEDBACK.unlink(missing_ok=True)
        output = run_supervisor(iteration, investigating=True)
        decision = validate_decision(
            FEEDBACK, "Supervisor", {"CONTINUE", "WRITE", "STOP"}, output,
        )
        print(f"Research supervisor: {decision}")
        open_items = open_plan_items()
        if decision == "STOP" and (open_items == [] or research_budget_used(progress)):
            return "concluded"
        if decision == "WRITE" and open_items == []:
            return "write"
        if research_budget_used(progress):
            add_runner_note(
                f"The research budget of {COMMANDS.max_research_rounds} rounds is used up. "
                "Write the paper from the current evidence and report the open items "
                f"of {PLAN_FILENAME} as limitations and outlook."
            )
            return "write"
        if decision in ("WRITE", "STOP"):
            reason = (
                f"{PLAN_FILENAME} has no checklist" if open_items is None
                else f"{PLAN_FILENAME} still has open items: " + "; ".join(open_items[:5])
            )
            add_runner_note(
                f"{decision} was not accepted because {reason}. Research continues. "
                "The supervisor must complete the items or mark them not achievable."
            )
        return "investigate"

    if step == "write":
        run_researcher(iteration, paper_mode=paper_mode)
        validate_pdf()
        if not (ROOT / OUTLINE_FILENAME).is_file():
            print(f"agent-run: the writer did not create {OUTLINE_FILENAME}.", file=sys.stderr)
        commit_researcher_changes(iteration)
        return "supervise"

    if step == "edit":
        run_researcher(iteration, paper_mode=paper_mode, editing=True)
        validate_pdf()
        commit_researcher_changes(iteration)
        return "review"

    validate_pdf()
    # A fresh supervisor or referee must never inherit its own partial report.
    FEEDBACK.unlink(missing_ok=True)
    if step == "supervise":
        output = run_supervisor(iteration, paper_mode=paper_mode)
        statuses = (
            {"READY", "REVISE"} if paper_mode else {"READY", "REVISE", "RESEARCH", "STOP"}
        )
        decision = validate_decision(FEEDBACK, "Supervisor", statuses, output)
        print(f"Manuscript supervisor: {decision}")
        if decision == "STOP":
            return "concluded"
        if decision == "READY":
            progress.revisions = 0
            return "edit"
        if decision == "RESEARCH":
            if not research_budget_used(progress):
                progress.revisions = 0
                return "investigate"
            add_runner_note(
                f"The research budget of {COMMANDS.max_research_rounds} rounds is used up. "
                "Address the gap in the text and state it as a limitation."
            )
        progress.revisions += 1
        if progress.revisions >= COMMANDS.max_revision_rounds:
            print(
                f"{progress.revisions} consecutive manuscript revisions; "
                "sending the draft to the referee."
            )
            progress.revisions = 0
            return "edit"
        return "write"

    REVIEWER_FEEDBACK.unlink(missing_ok=True)
    output = run_reviewer(iteration, paper_mode=paper_mode)
    decision = validate_reviewer_feedback(output)
    print(f"Independent reviewer: {decision}")
    if decision == "ACCEPT":
        return "accepted"
    progress.reviews += 1
    if progress.reviews >= COMMANDS.max_reviews:
        raise RuntimeError(
            f"The referee did not accept the paper after {progress.reviews} reviews. "
            f"The latest draft is {pdf_project_path()}. Raise max_reviews in "
            f"{CONFIG_FILENAME} and resume to continue."
        )
    return "write"


def reload_commands() -> None:
    """Apply edits to agent-run.json from the next turn on."""
    global COMMANDS
    if not (ROOT / CONFIG_FILENAME).is_file():
        return
    try:
        commands = load_agent_commands(ROOT)
    except ConfigurationError as error:
        # A typo in a live edit should not end a long run.
        print(f"agent-run: keeping the previous agent settings: {error}", file=sys.stderr)
        return
    if commands != COMMANDS:
        print(f"Reloaded agent settings from {CONFIG_FILENAME}.")
        COMMANDS = commands


def main(
    project_root: Path,
    commands: AgentCommands,
    *,
    timeout_seconds: Optional[float] = None,
    heartbeat_seconds: float = 30.0,
    verbose_output: bool = False,
    paper_mode: bool = False,
    status_gist: Optional[str] = None,
    status_log_tail: bool = False,
) -> str:
    """Run the workflow until the referee accepts ("accepted") or the supervisor
    ends the project without a paper ("concluded")."""
    global ROOT, PAPER, FEEDBACK, REVIEWER_FEEDBACK, COMMANDS
    global AGENT_TIMEOUT_SECONDS, HEARTBEAT_SECONDS, STREAM_AGENT_OUTPUT, DASHBOARD

    ROOT = Path(project_root).resolve()
    FEEDBACK = ROOT / "feedback.md"
    REVIEWER_FEEDBACK = ROOT / "reviewer-feedback.md"
    COMMANDS = commands
    AGENT_TIMEOUT_SECONDS = timeout_seconds
    HEARTBEAT_SECONDS = heartbeat_seconds
    STREAM_AGENT_OUTPUT = verbose_output

    with project_checkpoint(ROOT) as checkpoint:
        mode = "paper" if paper_mode else "research"
        task = find_task(ROOT)
        saved = load_checkpoint(checkpoint, mode, "research" if task else "paper")
        if not task and not paper_mode:
            raise RuntimeError("Research mode needs TASK.md or task.md. Use --paper for a manuscript-only run.")
        if saved is None:
            step = "write" if paper_mode else "investigate"
            PAPER = select_pdf(ROOT)
            iteration = 1
            progress = Progress()
            save_checkpoint(checkpoint, step, PAPER.relative_to(ROOT), mode, iteration,
                            asdict(progress))
        else:
            step, relative_pdf, iteration, counters = saved
            PAPER = ROOT / relative_pdf
            progress = Progress(**counters)
            print(f"Resuming {step} for {relative_pdf}.")

        dashboard = RunDashboard(
            checkpoint.parent, mode, status_gist,
            status_log_tail=status_log_tail, heartbeat_seconds=heartbeat_seconds,
            summary=latest_monitor_summary(checkpoint.parent),
        )
        print(f"{mode.capitalize()} mode. Dashboard: {dashboard.path}")
        DASHBOARD = dashboard
        # Every phase has its own budget, so the loop ends by acceptance or an error.
        try:
            while True:
                print(f"\n=== {step} (iteration {iteration}) ===")
                reload_commands()
                dashboard.update(step, iteration, "Running")
                next_step = advance(step, iteration, progress, paper_mode=paper_mode)
                if next_step == "accepted":
                    checkpoint.unlink()
                    dashboard.update(step, iteration, "Accepted")
                    print("\nReviewer accepted the paper.")
                    return "accepted"
                if next_step == "concluded":
                    path = write_conclusion(iteration)
                    checkpoint.unlink()
                    dashboard.update(step, iteration, "Concluded")
                    print(f"\nThe supervisor ended the project without a paper. See {path.name}.")
                    return "concluded"
                finished_step, finished_round = step, iteration
                if next_step in ("investigate", "write"):
                    iteration += 1
                step = next_step
                save_checkpoint(checkpoint, step, PAPER.relative_to(ROOT), mode, iteration,
                                asdict(progress))
                # After the checkpoint, so an interrupted summary never repeats a turn.
                if finished_step in ROUND_END_STEPS:
                    report_round(finished_step, finished_round)
        except (Exception, KeyboardInterrupt) as error:
            status = "Interrupted" if isinstance(error, KeyboardInterrupt) else "Stopped"
            dashboard.update(step, iteration, status)
            raise
        finally:
            DASHBOARD = None
