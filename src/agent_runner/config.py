"""Per-project agent command configuration."""

from dataclasses import dataclass
from importlib import resources
import json
from pathlib import Path
import shlex
from typing import Mapping, Optional, Sequence


CONFIG_FILENAME = "agent-run.json"
DEFAULT_CONFIG_FILENAME = "default-agent-run.json"
DEFAULT_JOURNAL = ""
# Research rounds dominate a run; the manuscript gets a bounded number of turns.
DEFAULT_BUDGETS = {
    "max_research_rounds": 150,
    "max_revision_rounds": 5,
    "max_reviews": 4,
}
LEGACY_RESEARCHER_COMMIT_INSTRUCTION = (
    "7. When your work for this iteration is complete, commit all "
    "paper-related changes to Git with a descriptive commit message. "
    "Do not commit .agent-run logs or unrelated files."
)


def default_config_text() -> str:
    return (
        resources.files("agent_runner")
        .joinpath(DEFAULT_CONFIG_FILENAME)
        .read_text(encoding="utf-8")
    )


class ConfigurationError(ValueError):
    """Raised when a project's agent command configuration is unusable."""


@dataclass(frozen=True)
class AgentCommands:
    researcher: tuple[str, ...]
    supervisor: tuple[str, ...]
    researcher_prompt: Optional[str] = None
    supervisor_prompt: Optional[str] = None
    reviewer: Optional[tuple[str, ...]] = None
    reviewer_prompt: Optional[str] = None
    journal: str = DEFAULT_JOURNAL
    investigation_prompt: Optional[str] = None
    investigation_supervisor_prompt: Optional[str] = None
    # Optional observer that summarizes each round for the dashboard.
    monitor: Optional[tuple[str, ...]] = None
    monitor_prompt: Optional[str] = None
    # Interactive Claude Code session started in the runner's terminal when a run stops.
    stop_session: Optional[tuple[str, ...]] = None
    max_research_rounds: int = DEFAULT_BUDGETS["max_research_rounds"]
    max_revision_rounds: int = DEFAULT_BUDGETS["max_revision_rounds"]
    max_reviews: int = DEFAULT_BUDGETS["max_reviews"]


def _parse_budget(name: str, value: object) -> int:
    if type(value) is not int or value < 1:
        raise ConfigurationError(f"{name!r} must be a positive integer")
    return value


def _parse_journal(value: object) -> str:
    if value is None:
        return DEFAULT_JOURNAL
    if not isinstance(value, str):
        raise ConfigurationError("'journal' must be a string")
    journal = value.strip()
    if any(ord(character) < 32 for character in journal):
        raise ConfigurationError("'journal' must be a single line")
    return journal or DEFAULT_JOURNAL


def _parse_command(name: str, value: object) -> tuple[str, ...]:
    command: Sequence[object]
    if isinstance(value, str):
        try:
            command = shlex.split(value)
        except ValueError as error:
            raise ConfigurationError(
                f"{name!r} is not a valid command: {error}"
            ) from error
    elif isinstance(value, list):
        command = value
    else:
        raise ConfigurationError(
            f"{name!r} must be a command string or an array of arguments"
        )

    if not command or not all(
        isinstance(argument, str) and argument for argument in command
    ):
        raise ConfigurationError(
            f"{name!r} must contain at least one non-empty argument"
        )

    return tuple(command)


def _parse_prompt(name: str, value: object) -> str:
    if isinstance(value, str):
        prompt = value
    elif isinstance(value, list) and all(
        isinstance(line, str) for line in value
    ):
        prompt = "\n".join(value)
    else:
        raise ConfigurationError(
            f"{name!r} must be a string or an array of strings"
        )

    if not prompt.strip():
        raise ConfigurationError(f"{name!r} must not be empty")
    return prompt


def _defaults() -> Mapping[str, object]:
    return json.loads(default_config_text())


def prompt_for(commands: AgentCommands, name: str) -> str:
    """Use the packaged prompt for callers that only configure commands."""
    return getattr(commands, name) or _parse_prompt(name, _defaults()[name])


def prompts_for(commands: AgentCommands) -> tuple[str, str, str]:
    """Return the three manuscript prompts for existing programmatic callers."""
    return (
        prompt_for(commands, "researcher_prompt"),
        prompt_for(commands, "supervisor_prompt"),
        prompt_for(commands, "reviewer_prompt"),
    )


def load_agent_commands(folder: Path) -> AgentCommands:
    path = folder / CONFIG_FILENAME
    if not path.is_file():
        raise ConfigurationError(
            f"{CONFIG_FILENAME} is missing from {folder}"
        )

    try:
        contents = json.loads(path.read_text())
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise ConfigurationError(
            f"could not read {CONFIG_FILENAME}: {error}"
        ) from error

    if not isinstance(contents, Mapping):
        raise ConfigurationError(
            f"{CONFIG_FILENAME} must contain a JSON object"
        )

    missing = [
        name for name in ("researcher", "supervisor") if name not in contents
    ]
    if missing:
        raise ConfigurationError(
            f"{CONFIG_FILENAME} is missing: {', '.join(missing)}"
        )

    defaults = _defaults()

    def prompt(name: str) -> str:
        return _parse_prompt(name, contents.get(name, defaults[name]))

    # Unlike the reviewer, the monitor and the stop session have no fallback to
    # the packaged command: older configurations keep running without them.
    def optional_command(name: str) -> Optional[tuple[str, ...]]:
        value = contents.get(name)
        return None if value is None or value is False else _parse_command(name, value)

    return AgentCommands(
        researcher=_parse_command("researcher", contents["researcher"]),
        supervisor=_parse_command("supervisor", contents["supervisor"]),
        researcher_prompt=prompt("researcher_prompt").replace(
            LEGACY_RESEARCHER_COMMIT_INSTRUCTION, "",
        ),
        supervisor_prompt=prompt("supervisor_prompt"),
        investigation_prompt=prompt("investigation_prompt"),
        investigation_supervisor_prompt=prompt("investigation_supervisor_prompt"),
        reviewer=_parse_command(
            "reviewer", contents.get("reviewer", defaults["reviewer"]),
        ),
        reviewer_prompt=prompt("reviewer_prompt"),
        monitor=optional_command("monitor"),
        monitor_prompt=prompt("monitor_prompt"),
        stop_session=optional_command("stop_session"),
        journal=_parse_journal(contents.get("journal")),
        **{
            name: _parse_budget(name, contents.get(name, default))
            for name, default in DEFAULT_BUDGETS.items()
        },
    )


def default_command(role: str) -> tuple[str, ...]:
    return _parse_command(role, _defaults()[role])


def reviewer_command_for(commands: AgentCommands) -> tuple[str, ...]:
    return commands.reviewer or default_command("reviewer")


def ensure_agent_config(folder: Path) -> tuple[Path, bool]:
    path = folder / CONFIG_FILENAME
    if path.exists():
        return path, False

    try:
        path.write_text(default_config_text(), encoding="utf-8")
    except OSError as error:
        raise ConfigurationError(
            f"could not create {path}: {error}"
        ) from error

    return path, True


def setup_message(folder: Path, error: ConfigurationError) -> str:
    return (
        f"agent-run: {error}\n\n"
        f"Fix {folder / CONFIG_FILENAME}, then rerun agent-run. "
        f"Expected format:\n\n{default_config_text()}"
    )
