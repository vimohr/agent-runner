"""Command-line launcher for running the orchestrator in a project folder."""

import argparse
from email.message import EmailMessage
from email.utils import parseaddr
import json
import math
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import smtplib
import socket
import ssl
import subprocess
import sys
import tempfile
from typing import Optional, Sequence

from . import briefcheck, editing, orchestrator, project, remote, server, service
from .install import version_string
from .config import (
    AgentCommands,
    ConfigurationError,
    ensure_agent_config,
    load_agent_commands,
    setup_message,
)
from .dashboard import GIST_TOKEN_ENV, GIST_TOKEN_PATH, LOG_TAIL_LINES, gist_token
from .documents import find_existing_pdf, find_task


BRANCH_NAME = "agent"
# Mail servers commonly reject messages above 20-25 MB after encoding.
MAX_ATTACHMENT_BYTES = 15 * 1024 * 1024
# Ghostscript presets from mild (150 dpi images) to strong (72 dpi).
PDF_COMPRESSION_SETTINGS = ("ebook", "screen")


def positive_number(value: str) -> float:
    try:
        number = float(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError("must be a number") from error
    if not math.isfinite(number) or number <= 0:
        raise argparse.ArgumentTypeError("must be a finite number greater than zero")
    return number


def email_address(value: str) -> str:
    _, address = parseaddr(value)
    if (
        address != value or address.count("@") != 1
        or any(character.isspace() or ord(character) < 32 for character in value)
        or not all(address.split("@"))
    ):
        raise argparse.ArgumentTypeError("must be a single email address")
    return value


def smtp_settings() -> Optional[tuple[str, int, str, str, Optional[str], Optional[str]]]:
    host = os.environ.get("AGENT_RUN_SMTP_HOST")
    if not host:
        return None

    security = os.environ.get("AGENT_RUN_SMTP_SECURITY", "starttls").lower()
    if security not in {"starttls", "ssl", "none"}:
        raise RuntimeError("AGENT_RUN_SMTP_SECURITY must be starttls, ssl, or none")
    default_port = {"starttls": 587, "ssl": 465, "none": 25}[security]
    try:
        port = int(os.environ.get("AGENT_RUN_SMTP_PORT", str(default_port)))
    except ValueError as error:
        raise RuntimeError("AGENT_RUN_SMTP_PORT must be a valid port") from error
    if not 1 <= port <= 65535:
        raise RuntimeError("AGENT_RUN_SMTP_PORT must be a valid port")

    sender = os.environ.get("AGENT_RUN_EMAIL_FROM", "")
    try:
        email_address(sender)
    except argparse.ArgumentTypeError as error:
        raise RuntimeError("AGENT_RUN_EMAIL_FROM must be a single email address") from error
    username = os.environ.get("AGENT_RUN_SMTP_USERNAME")
    password = os.environ.get("AGENT_RUN_SMTP_PASSWORD")
    if bool(username) != bool(password):
        raise RuntimeError("SMTP username and password must both be set")
    if security == "none" and username:
        raise RuntimeError("SMTP authentication requires TLS")
    return host, port, security, sender, username, password


def local_mail_transport() -> tuple[str, str]:
    # Prefer sendmail even when /usr/sbin is not on PATH: bsd-mailx spools
    # through /tmp and can exit 0 without sending when /tmp is full.
    sendmail = shutil.which("sendmail")
    if sendmail:
        return "sendmail", sendmail
    standard_path = Path("/usr/sbin/sendmail")
    if standard_path.is_file():
        return "sendmail", str(standard_path)
    for command in ("mail", "mailx"):
        path = shutil.which(command)
        if path:
            return command, path
    raise RuntimeError(
        "cannot send notification email: configure AGENT_RUN_SMTP_HOST "
        "or install sendmail, mail, or mailx"
    )


def check_email_delivery() -> None:
    if smtp_settings() is None:
        local_mail_transport()


def compress_pdf(pdf: Path, directory: Path) -> Optional[Path]:
    """Return a Ghostscript copy of ``pdf`` within the attachment limit, if any."""
    gs = shutil.which("gs")
    if gs is None:
        raise RuntimeError("Ghostscript (gs) is not available to compress it")
    output = directory / f"{pdf.stem}-compressed.pdf"
    for setting in PDF_COMPRESSION_SETTINGS:
        try:
            subprocess.run(
                [gs, "-q", "-dNOPAUSE", "-dBATCH", "-dSAFER", "-sDEVICE=pdfwrite",
                 "-dCompatibilityLevel=1.5", f"-dPDFSETTINGS=/{setting}",
                 f"-sOutputFile={output}", str(pdf)],
                check=True, capture_output=True, timeout=300,
            )
        except subprocess.CalledProcessError as error:
            detail = error.stderr.decode(errors="replace").strip()
            raise RuntimeError(f"Ghostscript failed: {detail or error.returncode}") from error
        except subprocess.TimeoutExpired as error:
            raise RuntimeError("Ghostscript timed out") from error
        if output.stat().st_size <= MAX_ATTACHMENT_BYTES:
            return output
    return None


def completion_attachment(pdf: Path, directory: Path) -> tuple[Optional[Path], str]:
    """Choose the PDF to attach and the sentence that explains the choice."""
    if not pdf.is_file():
        return None, ""
    if pdf.stat().st_size <= MAX_ATTACHMENT_BYTES:
        return pdf, ""
    limit = f"The PDF is larger than {MAX_ATTACHMENT_BYTES // 2**20} MB"
    try:
        compressed = compress_pdf(pdf, directory)
    except RuntimeError as error:
        # The notification matters more than the attachment; say why it is missing.
        return None, f"{limit} and is not attached: {error}.\n"
    if compressed is None:
        return None, f"{limit} and stays too large after compression, so it is not attached.\n"
    return compressed, f"{limit}; a compressed copy with downsampled images is attached.\n"


def send_completion_email(recipient: str, folder: Path, mode: str = "paper") -> None:
    research = "The supervisor approved the investigation for writing.\n" if mode == "research" else ""
    pdf = orchestrator.select_pdf(folder)
    with tempfile.TemporaryDirectory(prefix="agent-run-") as temporary:
        attachment, size_note = completion_attachment(pdf, Path(temporary))
        send_notification_email(
            recipient,
            subject=f"agent-run {mode} completed: {folder.name}",
            body=(
                f"{research}"
                "The supervisor marked the paper READY and the external reviewer accepted it.\n\n"
                f"Project: {folder}\n"
                f"PDF: {pdf}\n"
                f"{size_note}"
                f"Dashboard: {folder / '.agent-run' / 'dashboard.html'}\n"
            ),
            attachment=attachment,
        )


def send_failure_email(
    recipient: str, folder: Path, reason: str, mode: str = "paper", *, note: str = "",
) -> None:
    send_notification_email(
        recipient,
        subject=f"agent-run {mode} stopped: {folder.name}",
        body=(
            f"The {mode} workflow stopped before reviewer acceptance.\n\n"
            f"Reason: {reason}\n"
            f"Project: {folder}\n"
            f"PDF: {orchestrator.select_pdf(folder)}\n"
            f"Log: {folder / '.agent-run' / 'agent-run.log'}\n"
            f"Dashboard: {folder / '.agent-run' / 'dashboard.html'}\n"
            + (f"\n{note}\n" if note else "")
        ),
    )


def send_conclusion_email(recipient: str, folder: Path, mode: str = "research") -> None:
    conclusion = folder / orchestrator.CONCLUSION_FILENAME
    send_notification_email(
        recipient,
        subject=f"agent-run {mode} concluded without a paper: {folder.name}",
        body=(
            "The supervisor ended the project because the results do not justify a paper.\n\n"
            f"Project: {folder}\n"
            f"Conclusion: {conclusion}\n\n"
            + conclusion.read_text(encoding="utf-8")
        ),
    )


def stop_session_name(folder: Path) -> str:
    return f"agent-run: {folder.name} stopped"


def resume_command(argv: Sequence[str]) -> str:
    """A shell command that resumes this run detached, so it outlives the stop session."""
    arguments = [argument for argument in argv if argument not in ("--checkprompt", "--attach")]
    command = f"cd {shlex.quote(os.getcwd())} && agent-run {shlex.join(arguments)}"
    screen = os.environ.get("STY")
    if screen:
        return (
            f"screen -S {shlex.quote(screen)} -X screen -t agent-run "
            f"bash -lc {shlex.quote(command + '; exec bash')}"
        )
    return f"nohup bash -lc {shlex.quote(command)} > .agent-run/resumed.out 2>&1 &"


def stop_session_prompt(folder: Path, reason: str, resume: str) -> str:
    return (
        f"The agent-run workflow in {folder} has stopped. The runner reported:\n\n"
        f"{reason}\n\n"
        "The person who runs it will talk to you through Claude Code Remote Control. "
        "Before they ask, find out why the run stopped and what the agents were doing. "
        "Read TASK.md, .agent-run/workflow.json (the checkpoint), the end of "
        ".agent-run/agent-run.log, plan.md, feedback.md, reviewer-feedback.md, research.md, "
        "jobs.json, .agent-run/monitor.jsonl and the recent git log, as far as they exist. "
        "Then summarize in a few sentences what happened, the state of the work and the "
        "options for continuing, and answer their questions. Do not change files, start "
        "calculations or resume the run unless they ask. To resume the run so that it "
        f"outlives this session, run:\n{resume}\n"
    )


def start_stop_session(
    command: Sequence[str], folder: Path, reason: str, argv: Sequence[str],
) -> None:
    """Hand the terminal to an interactive Claude Code session the person can reach remotely."""
    name = stop_session_name(folder)
    print(
        f"Starting the Claude Code Remote Control session {name!r}. Open it at "
        "https://claude.ai/code or in the Claude app; exit it to end the runner.",
        flush=True,
    )
    prompt = stop_session_prompt(folder, reason, resume_command(argv))
    try:
        process = subprocess.Popen([*command, "--remote-control", name, prompt], cwd=folder)
    except OSError as error:
        print(f"agent-run: could not start the stop session: {error}", file=sys.stderr)
        return
    # Ctrl-C belongs to the interactive session, not to the runner waiting for it.
    previous = signal.signal(signal.SIGINT, signal.SIG_IGN)
    try:
        returncode = process.wait()
    finally:
        signal.signal(signal.SIGINT, previous)
    if returncode != 0:
        print(f"agent-run: the stop session exited with code {returncode}.", file=sys.stderr)


def claude_trusts(folder: Path) -> Optional[bool]:
    """Whether Claude Code has trusted ``folder``, or None if its settings are unreadable."""
    settings = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home()) / ".claude.json"
    try:
        data = json.loads(settings.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return False
    except (OSError, ValueError):
        return None
    projects = data.get("projects") if isinstance(data, dict) else None
    entry = projects.get(str(folder)) if isinstance(projects, dict) else None
    return isinstance(entry, dict) and entry.get("hasTrustDialogAccepted") is True


def warn_if_untrusted(folder: Path) -> None:
    # Remote Control cannot start before someone answers the trust dialog in the terminal.
    if claude_trusts(folder) is False:
        print(
            f"agent-run: Claude Code has not trusted {folder}, so a stop session would wait "
            "at its trust dialog. Run `claude` in the folder once, accept, and exit.",
            file=sys.stderr,
        )


def stop_session_command(folder: Path, commands: AgentCommands) -> Optional[tuple[str, ...]]:
    """The configured stop session, read again because the settings may have changed."""
    try:
        commands = load_agent_commands(folder)
    except ConfigurationError as error:
        print(f"agent-run: using the settings the run started with: {error}", file=sys.stderr)
    if commands.stop_session is None:
        return None
    if not editing.interactive():
        print(
            "agent-run: no terminal for the stop session; start one in the project with "
            "`claude --remote-control`.", file=sys.stderr,
        )
        return None
    warn_if_untrusted(folder)
    return commands.stop_session


def send_notification_email(
    recipient: str, *, subject: str, body: str, attachment: Optional[Path] = None,
) -> None:
    settings = smtp_settings()
    transport, command = ("smtp", "") if settings else local_mail_transport()
    if attachment is not None and transport not in ("smtp", "sendmail"):
        body += f"\nThe PDF is not attached because {transport} cannot send attachments.\n"
        attachment = None

    message = EmailMessage()
    message["From"] = settings[3] if settings else f"agent-run@{socket.getfqdn()}"
    message["To"] = recipient
    message["Subject"] = subject
    message.set_content(body)
    if attachment is not None:
        message.add_attachment(
            attachment.read_bytes(), maintype="application", subtype="pdf",
            filename=attachment.name,
        )
    if settings:
        host, port, security, _, username, password = settings
        try:
            smtp_class = smtplib.SMTP_SSL if security == "ssl" else smtplib.SMTP
            with smtp_class(host, port, timeout=30) as smtp:
                if security == "starttls":
                    smtp.starttls(context=ssl.create_default_context())
                if username and password:
                    smtp.login(username, password)
                smtp.send_message(message)
        except (OSError, smtplib.SMTPException) as error:
            raise RuntimeError(f"notification email failed: {error}") from error
        return

    if transport == "sendmail":
        arguments = [command, "-t", "-i"]
        content = message.as_bytes()
    else:
        arguments = [command, "-s", message["Subject"], recipient]
        content = message.get_content().encode()
    try:
        result = subprocess.run(
            arguments, input=content,
            capture_output=True, check=False, timeout=30,
        )
    except subprocess.TimeoutExpired as error:
        raise RuntimeError("notification email timed out after 30 seconds") from error
    detail = result.stderr.decode(errors="replace").strip()
    # mail/mailx report some delivery failures only on stderr.
    if result.returncode != 0 or (transport != "sendmail" and detail):
        raise RuntimeError(
            f"notification email failed ({transport} exit {result.returncode})"
            + (f": {detail}" if detail else "")
        )


def git(*args: str, cwd: Path, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=check,
        text=True,
        capture_output=True,
    )


def is_git_repository(folder: Path) -> bool:
    result = git("rev-parse", "--is-inside-work-tree", cwd=folder, check=False)
    return result.returncode == 0 and result.stdout.strip() == "true"


def switch_to_agent_branch(folder: Path) -> None:
    if not is_git_repository(folder):
        git("init", "-b", BRANCH_NAME, cwd=folder)
        return

    current = git("branch", "--show-current", cwd=folder).stdout.strip()
    if current == BRANCH_NAME:
        return

    branch_exists = git(
        "show-ref",
        "--verify",
        "--quiet",
        f"refs/heads/{BRANCH_NAME}",
        cwd=folder,
        check=False,
    ).returncode == 0

    if branch_exists:
        git("switch", BRANCH_NAME, cwd=folder)
    else:
        git("switch", "-c", BRANCH_NAME, cwd=folder)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="agent-run",
        description="Run the agent orchestrator for a marked project folder.",
    )
    parser.add_argument("folder", nargs="?", help="project folder (or use --folder)")
    parser.add_argument("--folder", dest="folder_option", metavar="PATH",
                        help="project folder; with --ssh, a path on the remote host")
    parser.add_argument(
        "--ssh", metavar="HOST",
        help="run on HOST in a detached screen session named after the folder; "
             "creates a status Gist with gh unless --status-gist is given",
    )
    parser.add_argument(
        "--attach", action="store_true",
        help="with --ssh, attach to the runner's screen window after starting",
    )
    parser.add_argument(
        "--checkprompt", action="store_true",
        help="before starting, have the supervisor agent assess whether TASK.md "
             "will achieve what you intend, and revise it if needed",
    )
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--paper", "--paper=true", action="store_true",
                       help="start with the manuscript and skip the investigation")
    modes.add_argument("--paper=false", dest="paper", action="store_false",
                       help="investigate the task brief before drafting (default)")
    parser.set_defaults(paper=False)
    parser.add_argument("--status-gist", metavar="ID",
                        help=f"publish progress metadata using {GIST_TOKEN_ENV} or gh")
    parser.add_argument(
        "--status-log-tail", action="store_true",
        help=f"include the last {LOG_TAIL_LINES} log lines in the dashboard "
             "(also visible to anyone with the status Gist link)",
    )
    parser.add_argument(
        "--email", type=email_address, metavar="ADDRESS",
        help="email ADDRESS when the loop ends in acceptance or stops with an error",
    )
    parser.add_argument(
        "--timeout",
        type=positive_number,
        metavar="SECONDS",
        help="stop an individual researcher, supervisor, or reviewer after this long",
    )
    parser.add_argument(
        "--heartbeat",
        type=positive_number,
        default=30.0,
        metavar="SECONDS",
        help="interval for running-agent status messages (default: 30)",
    )
    parser.add_argument(
        "--verbose", action="store_true",
        help="show all agent output live instead of only status and errors",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {version_string()}",
    )
    return parser


def runner_arguments(args: argparse.Namespace) -> list[str]:
    """Rebuild the runner options, except the status Gist, for a remote ``agent-run``."""
    arguments = ["--paper"] if args.paper else []
    if args.status_log_tail:
        arguments.append("--status-log-tail")
    if args.email:
        arguments.append(f"--email={args.email}")
    if args.timeout is not None:
        arguments += ["--timeout", f"{args.timeout:g}"]
    if args.heartbeat != 30.0:
        arguments += ["--heartbeat", f"{args.heartbeat:g}"]
    if args.verbose:
        arguments.append("--verbose")
    return arguments


def confirm_default_config(config_path: Path) -> bool:
    question = (
        f"You should review and modify {config_path}. "
        "Continue with the standard settings? [y/N]: "
    )
    while True:
        try:
            answer = input(question).strip().lower()
        except EOFError:
            return False

        if answer in ("y", "yes"):
            return True
        if answer in ("", "n", "no"):
            return False
        print("Please answer yes or no.")


def build_init_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="agent-run init",
        description="Create a local project folder for a run on a remote host.",
    )
    parser.add_argument("folder", type=Path, help="local folder to create")
    parser.add_argument("--ssh", default="", metavar="HOST", help="SSH host for the run")
    parser.add_argument("--remote-folder", default="", metavar="PATH",
                        help="project folder on the remote host")
    parser.add_argument("--email", type=email_address, default="", metavar="ADDRESS",
                        help="notification address")
    return parser


def validate_project(folder: Path) -> None:
    load_agent_commands(folder)
    project.remote_settings(folder)


def edit_project(folder: Path) -> None:
    """Walk through the task brief, then the agent and run settings."""
    print("Opening TASK.md in your editor.")
    editing.edit_task(folder)
    print(f"Opening {project.CONFIG_FILENAME} in your editor.")
    editing.edit_config(folder, validate=validate_project)


def init_main(argv: Sequence[str]) -> int:
    args = build_init_parser().parse_args(argv)
    folder = args.folder.expanduser()
    try:
        created = project.init_project(
            folder, ssh=args.ssh, remote_folder=args.remote_folder, email=args.email,
        )
    except ConfigurationError as error:
        print(f"agent-run: {error}", file=sys.stderr)
        return 2
    for name in created:
        print(f"Created {folder / name}")
    if not created:
        print(f"{folder} is already set up.")
    if editing.interactive():
        try:
            edit_project(folder)
        except editing.EditCancelled as error:
            print(f"agent-run: {error}", file=sys.stderr)
    print(f"Start or resume with: agent-run {folder}")
    print(f"Revise the task or agents later with: agent-run update {folder}")
    return 0


def update_main(argv: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="agent-run update",
        description="Revise the task brief and agent settings; a running runner "
                    "applies them from its next agent turn.",
    )
    parser.add_argument("folder", nargs="?", help="project folder (or use --folder)")
    parser.add_argument("--folder", dest="folder_option", metavar="PATH",
                        help="project folder; with --ssh, a path on the remote host")
    parser.add_argument("--ssh", metavar="HOST",
                        help="edit the files of a project on HOST in a local editor")
    args = parser.parse_args(argv)
    if args.folder and args.folder_option:
        parser.error("give the project folder either as an argument or with --folder")
    folder_argument = args.folder or args.folder_option
    if not folder_argument:
        parser.error("the project folder is required")
    if not editing.interactive():
        parser.error("update needs an interactive terminal")
    try:
        if args.ssh:
            changed = remote.edit_remote_specs(args.ssh, folder_argument, edit_project)
            location = f"{args.ssh}:{folder_argument}"
            print(f"Uploaded {', '.join(changed)} to {location}." if changed
                  else f"No changes; nothing uploaded to {location}.")
        else:
            folder = Path(folder_argument).expanduser()
            if not folder.is_dir():
                parser.error(f"not a directory: {folder}")
            edit_project(folder)
            settings = project.remote_settings(folder)
            if settings is not None:
                host, remote_folder = settings["ssh"], settings["folder"]
                if remote.push_specs(host, remote_folder, folder):
                    print(f"Uploaded the task and agent settings to {host}:{remote_folder}.")
                else:
                    print(f"{host}:{remote_folder} does not exist yet; "
                          f"the files are uploaded on the next launch.")
    except editing.EditCancelled as error:
        print(f"agent-run: {error}", file=sys.stderr)
        return 1
    except (RuntimeError, ConfigurationError) as error:
        print(f"agent-run: {error}", file=sys.stderr)
        return 1
    print("A running agent-run applies the changes from its next agent turn.")
    return 0


def dashboard_main(argv: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="agent-run dashboard",
        description="Show the runs of all status Gists in ~/.config/agent-run/settings.json "
                    "on a local web page.",
    )
    parser.add_argument("--port", type=int, default=8765, help="local port (default: 8765)")
    parser.add_argument("--no-browser", action="store_true", help="do not open a browser")
    startup = parser.add_mutually_exclusive_group()
    startup.add_argument("--install", action="store_true",
                         help="start the dashboard at login (macOS LaunchAgent)")
    startup.add_argument("--uninstall", action="store_true",
                         help="stop starting the dashboard at login")
    args = parser.parse_args(argv)
    try:
        if args.install:
            service.install(args.port)
            return 0
        if args.uninstall:
            service.uninstall()
            return 0
        return server.serve(args.port, open_browser=not args.no_browser)
    except (RuntimeError, OSError) as error:
        print(f"agent-run: {error}", file=sys.stderr)
        return 1


def missing_brief(folder: Path, paper: bool) -> Optional[str]:
    """Offer to write TASK.md; return an error when the run cannot start."""
    if find_task(folder) or (paper and find_existing_pdf(folder)):
        return None
    if editing.interactive():
        print(f"No TASK.md in {folder}. Opening your editor to write one.")
        try:
            editing.edit_task(folder)
            return None
        except editing.EditCancelled as error:
            return f"{error}. A task brief is required to start."
    if not paper:
        return (
            f"Create TASK.md (or task.md) in {folder} with your research question to start. "
            "To work on an existing manuscript, use --paper."
        )
    return (
        f"To start paper mode, create TASK.md (or task.md) in {folder} "
        "or provide paper.pdf or main.pdf in the project."
    )


def check_local_brief(folder: Path) -> bool:
    """Run the brief check; return whether the run should start."""
    if find_task(folder) is None:
        print("No TASK.md to check; continuing without the brief check.")
        return True
    return briefcheck.review_brief(folder)


def check_remote_brief(host: str, folder: str) -> bool:
    """Check a remote brief here, writing it first if needed.

    The brief is uploaded only if it changed, and a missing folder is created
    only then.
    """
    decision = []

    def review(directory: Path) -> None:
        decision.append(briefcheck.review_brief(directory))

    changed = remote.edit_remote_specs(host, folder, review, create=True)
    if changed:
        print(f"Uploaded {', '.join(changed)} to {host}.")
    return decision[0]


def project_defaults(settings: dict) -> dict:
    """Turn a ``remote`` section into parser defaults; flags still override."""
    defaults = {key: value for key, value in settings.items() if key != "folder"}
    # String defaults pass through each option's type check.
    for key in ("timeout", "heartbeat"):
        if key in defaults:
            defaults[key] = str(defaults[key])
    return defaults


def main(argv: Optional[Sequence[str]] = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] == ["init"]:
        return init_main(argv[1:])
    if argv[:1] == ["update"]:
        return update_main(argv[1:])
    if argv[:1] == ["dashboard"]:
        return dashboard_main(argv[1:])

    parser = build_parser()
    args = parser.parse_args(argv)

    if args.folder and args.folder_option:
        parser.error("give the project folder either as an argument or with --folder")
    folder_argument = args.folder or args.folder_option
    if not folder_argument:
        parser.error("the project folder is required")

    local_project = Path(folder_argument).expanduser()
    try:
        settings = project.remote_settings(local_project) if local_project.is_dir() else None
    except ConfigurationError as error:
        parser.error(str(error))
    if settings is not None:
        if args.folder_option:
            parser.error(f"set the remote folder in {local_project / project.CONFIG_FILENAME}")
        parser.set_defaults(**project_defaults(settings))
        args = parser.parse_args(argv)
        folder_argument = settings["folder"]
    else:
        local_project = None

    if local_project is not None:
        error = missing_brief(local_project, args.paper)
        if error:
            parser.error(error)

    if args.ssh:
        if args.checkprompt:
            try:
                start = (check_remote_brief(args.ssh, folder_argument) if local_project is None
                         else check_local_brief(local_project))
            except (RuntimeError, ConfigurationError) as error:
                print(f"agent-run: {error}", file=sys.stderr)
                return 1
            if not start:
                return 1
        try:
            return remote.launch(
                args.ssh, folder_argument, runner_arguments(args),
                status_gist=args.status_gist, local_project=local_project,
                attach=args.attach,
            )
        except (RuntimeError, ConfigurationError) as error:
            print(f"agent-run: {error}", file=sys.stderr)
            return 1

    folder = Path(folder_argument).expanduser().resolve()
    if not folder.is_dir():
        parser.error(f"not a directory: {folder}")

    error = missing_brief(folder, args.paper)
    if error:
        parser.error(error)
    if args.checkprompt:
        try:
            if not check_local_brief(folder):
                return 1
        except (RuntimeError, ConfigurationError) as error:
            print(f"agent-run: {error}", file=sys.stderr)
            return 1

    mode = "paper" if args.paper else "research"
    if args.status_gist:
        if not re.fullmatch(r"[0-9a-fA-F]{5,64}", args.status_gist):
            parser.error("--status-gist requires a hexadecimal GitHub Gist ID")
        if not gist_token() and not shutil.which("gh"):
            parser.error(
                f"--status-gist needs {GIST_TOKEN_ENV}, ~/{GIST_TOKEN_PATH}, "
                "or an authenticated GitHub CLI (gh)"
            )

    try:
        if not (folder / project.CONFIG_FILENAME).exists() and editing.interactive():
            print(f"No {project.CONFIG_FILENAME} yet. Opening the standard agent settings in your editor.")
            try:
                editing.edit_config(folder)
            except editing.EditCancelled as error:
                print(f"agent-run: {error}", file=sys.stderr)
                return 2
        config_path, created = ensure_agent_config(folder)
        if created:
            print(f"Created {config_path} with the standard agent settings.")
            if not confirm_default_config(config_path):
                print(f"Stopped. Edit {config_path}, then rerun agent-run.")
                return 0
        else:
            print(f"Using agent configuration from {config_path}.")
        commands = load_agent_commands(folder)
        if commands.stop_session is not None:
            warn_if_untrusted(folder)
        if args.email:
            check_email_delivery()
        switch_to_agent_branch(folder)
        try:
            outcome = orchestrator.main(
                folder,
                commands,
                timeout_seconds=args.timeout,
                heartbeat_seconds=args.heartbeat,
                verbose_output=args.verbose,
                paper_mode=args.paper,
                status_gist=args.status_gist,
                status_log_tail=args.status_log_tail,
            )
        except (Exception, KeyboardInterrupt) as error:
            interrupted = isinstance(error, KeyboardInterrupt)
            reason = "interrupted by user" if interrupted else str(error).strip() or type(error).__name__
            # A deliberate interrupt, including a restart, must exit without waiting for a person.
            session = None if interrupted else stop_session_command(folder, commands)
            if args.email:
                note = "" if session is None else (
                    f"A Claude Code Remote Control session named {stop_session_name(folder)!r} "
                    f"is starting on {socket.gethostname()}. Open it at https://claude.ai/code "
                    "or in the Claude app to ask what happened."
                )
                try:
                    send_failure_email(args.email, folder, reason, mode, note=note)
                    print(f"Failure email sent to {args.email}.")
                except Exception as notification_error:
                    print(
                        f"agent-run: could not send failure email: "
                        f"{notification_error}", file=sys.stderr,
                    )
            if session is not None:
                print(f"agent-run: {reason}", file=sys.stderr)
                start_stop_session(session, folder, reason, argv)
            raise
        if args.email:
            if outcome == "concluded":
                send_conclusion_email(args.email, folder, mode)
                print(f"Conclusion email sent to {args.email}.")
            else:
                send_completion_email(args.email, folder, mode)
                print(f"Completion email sent to {args.email}.")
    except ConfigurationError as error:
        print(setup_message(folder, error), file=sys.stderr)
        return 2
    except FileNotFoundError as error:
        parser.error(f"required command not found: {error.filename}")
    except subprocess.CalledProcessError as error:
        if error.stdout:
            print(error.stdout, end="")
        if error.stderr:
            print(error.stderr, end="", file=sys.stderr)
        return error.returncode
    except RuntimeError as error:
        print(f"agent-run: {error}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("agent-run: interrupted by user", file=sys.stderr)
        return 130

    return 0
