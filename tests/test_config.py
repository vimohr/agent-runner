import json
import io
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_runner.config import (
    AgentCommands,
    ConfigurationError,
    DEFAULT_JOURNAL,
    LEGACY_RESEARCHER_COMMIT_INSTRUCTION,
    default_config_text,
    ensure_agent_config,
    load_agent_commands,
)
from agent_runner import orchestrator


class ConfigurationTests(unittest.TestCase):
    def test_runner_commits_when_runner_files_are_ignored(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)

            def git(*args):
                return subprocess.run(
                    ["git", *args], cwd=root, check=True,
                    capture_output=True, text=True,
                ).stdout.strip()

            git("init", "-q")
            git("config", "user.name", "Test Author")
            git("config", "user.email", "author@example.com")
            (root / ".gitignore").write_text(".agent-run/\nagent-run.json\n")
            (root / "paper.pdf").write_bytes(b"%PDF-1.4\n" + b"x" * 1000)
            (root / "agent-run.json").write_text("{}")
            (root / ".agent-run").mkdir()
            (root / ".agent-run" / "agent-run.log").write_text("log")

            with patch.object(orchestrator, "ROOT", root):
                orchestrator.commit_researcher_changes(1)

            self.assertEqual(
                set(git(
                    "show", "--pretty=format:", "--name-only", "HEAD",
                ).splitlines()),
                {".gitignore", "paper.pdf"},
            )

    def test_runner_commits_more_files_than_fit_on_a_command_line(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            subprocess.run(["git", "init", "-q"], cwd=root, check=True)
            subprocess.run(["git", "config", "user.name", "Test Author"], cwd=root, check=True)
            subprocess.run(["git", "config", "user.email", "author@example.com"], cwd=root, check=True)
            outputs = root / ("data/" + "nested_run_directory_" * 8)
            outputs.mkdir(parents=True)
            # About 3 MB of paths, above the argument limit on Linux and macOS.
            for index in range(15000):
                (outputs / f"sample_{index:05d}_{'x' * 40}.json").write_text("{}")

            with patch.object(orchestrator, "ROOT", root):
                orchestrator.commit_researcher_changes(1, investigating=True)

            committed = subprocess.run(
                ["git", "ls-files"], cwd=root, check=True, capture_output=True, text=True,
            ).stdout.splitlines()
            self.assertEqual(len(committed), 15000)

    def test_commit_retries_when_a_file_changes_during_git_add(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            subprocess.run(["git", "init", "-q"], cwd=root, check=True)
            subprocess.run(["git", "config", "user.name", "Test Author"], cwd=root, check=True)
            subprocess.run(["git", "config", "user.email", "author@example.com"], cwd=root, check=True)
            (root / "research.md").write_text("Findings")
            (root / "job.log").write_text("step 1\n")
            real_run = subprocess.run
            failures = []

            def run(command, *args, **kwargs):
                # Fail the first `git add` the way git does when a job appends to a file.
                if command[:2] == ["git", "add"] and not failures:
                    failures.append(command)
                    (root / "job.log").write_text("step 1\nstep 2\n")
                    raise subprocess.CalledProcessError(128, command)
                return real_run(command, *args, **kwargs)

            with patch.object(orchestrator, "ROOT", root), \
                    patch.object(orchestrator.subprocess, "run", side_effect=run), \
                    patch.object(orchestrator.time, "sleep") as sleep, \
                    patch("sys.stderr", new_callable=io.StringIO) as stderr:
                orchestrator.commit_researcher_changes(1, investigating=True)

            self.assertEqual(len(failures), 1)
            sleep.assert_called_once_with(orchestrator.COMMIT_RETRY_SECONDS)
            self.assertIn("Retrying in 2s", stderr.getvalue())
            log = real_run(
                ["git", "show", "HEAD:job.log"], cwd=root, check=True, capture_output=True, text=True,
            ).stdout
            self.assertEqual(log, "step 1\nstep 2\n")

    def test_commit_raises_after_the_last_attempt(self):
        failure = subprocess.CalledProcessError(128, ["git", "add"])
        with patch.object(orchestrator, "_commit_researcher_changes_once", side_effect=failure) as once, \
                patch.object(orchestrator.time, "sleep") as sleep, \
                patch("sys.stderr", new_callable=io.StringIO):
            with self.assertRaises(subprocess.CalledProcessError):
                orchestrator.commit_researcher_changes(1)
        self.assertEqual(once.call_count, orchestrator.COMMIT_ATTEMPTS)
        self.assertEqual(
            [call.args[0] for call in sleep.call_args_list],
            [orchestrator.COMMIT_RETRY_SECONDS * 2 ** k for k in range(orchestrator.COMMIT_ATTEMPTS - 1)],
        )

    def test_runner_commits_researcher_files_only(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            def git(*args):
                return subprocess.run(
                    ["git", *args], cwd=root, check=True,
                    capture_output=True, text=True,
                ).stdout.strip()

            git("init", "-q")
            git("config", "user.name", "Test Author")
            git("config", "user.email", "author@example.com")
            (root / "paper.tex").write_text("Initial paper")
            git("add", "paper.tex")
            git("commit", "-qm", "Initial paper")

            (root / "paper.tex").write_text("Revised paper")
            (root / "paper.pdf").write_bytes(b"%PDF-1.4\n" + b"x" * 1000)
            (root / "feedback.md").write_text("Old feedback")
            (root / "reviewer-feedback.md").write_text("Old referee report")
            (root / "agent-run.json").write_text("{}")
            (root / ".agent-run").mkdir()
            (root / ".agent-run" / "agent-run.log").write_text("log")
            git("add", "feedback.md", "reviewer-feedback.md", "agent-run.json", ".agent-run/agent-run.log")

            with patch.object(orchestrator, "ROOT", root):
                orchestrator.commit_researcher_changes(2)
                first_commit = git("rev-parse", "HEAD")
                orchestrator.commit_researcher_changes(2)

            self.assertEqual(git("rev-parse", "HEAD"), first_commit)
            self.assertEqual(
                set(git("show", "--pretty=format:", "--name-only", "HEAD").splitlines()),
                {"paper.tex", "paper.pdf"},
            )
            self.assertEqual(
                git("log", "-1", "--format=%s"),
                "Researcher: update paper",
            )
            self.assertEqual(
                set(git("diff", "--cached", "--name-only").splitlines()),
                {"feedback.md", "reviewer-feedback.md", "agent-run.json", ".agent-run/agent-run.log"},
            )

    def test_run_streams_and_logs_agent_output(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            stdout = io.StringIO()
            stderr = io.StringIO()
            command = [
                sys.executable,
                "-c",
                "import sys; print('visible out'); print('visible err', file=sys.stderr)",
                "test prompt",
            ]
            with patch.object(orchestrator, "ROOT", root), \
                    patch.object(orchestrator, "AGENT_TIMEOUT_SECONDS", None), \
                    patch.object(orchestrator, "HEARTBEAT_SECONDS", 30), \
                    patch.object(orchestrator, "STREAM_AGENT_OUTPUT", True), \
                    patch("sys.stdout", stdout), patch("sys.stderr", stderr):
                result = orchestrator.run(command, label="test agent")

            self.assertEqual(result, "visible out\n")
            self.assertIn("visible out", stdout.getvalue())
            self.assertIn("visible err", stderr.getvalue())
            log = (root / ".agent-run" / "agent-run.log").read_text()
            self.assertIn("test agent", log)
            self.assertIn("[stdout] visible out", log)
            self.assertIn("[stderr] visible err", log)
            self.assertNotIn("test prompt", log)

    def test_quiet_output_keeps_full_log_and_shows_short_error(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            stdout = io.StringIO()
            stderr = io.StringIO()
            command = [
                sys.executable, "-c",
                "import sys; [print(f'detail {i}') for i in range(20)]; print('fatal error', file=sys.stderr); sys.exit(1)",
                "prompt",
            ]
            with patch.object(orchestrator, "ROOT", root), \
                    patch.object(orchestrator, "AGENT_TIMEOUT_SECONDS", None), \
                    patch.object(orchestrator, "STREAM_AGENT_OUTPUT", False), \
                    patch("sys.stdout", stdout), patch("sys.stderr", stderr):
                with self.assertRaisesRegex(RuntimeError, "failed with exit code 1"):
                    orchestrator.run(command, label="researcher")
            self.assertNotIn("detail 19", stdout.getvalue())
            self.assertNotIn("detail 19", stderr.getvalue())
            self.assertIn("fatal error", stderr.getvalue())
            log = (root / ".agent-run" / "agent-run.log").read_text()
            self.assertIn("detail 0", log)
            self.assertIn("detail 19", log)

    def test_run_timeout_stops_agent(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            command = [sys.executable, "-c", "import time; time.sleep(10)", "prompt"]
            with patch.object(orchestrator, "ROOT", root), \
                    patch.object(orchestrator, "AGENT_TIMEOUT_SECONDS", 0.1), \
                    patch.object(orchestrator, "HEARTBEAT_SECONDS", 30), \
                    patch("sys.stdout", io.StringIO()), \
                    patch("sys.stderr", io.StringIO()):
                with self.assertRaisesRegex(RuntimeError, "exceeded"):
                    orchestrator.run(command, label="slow agent")

    def test_model_capacity_exit_is_recognized(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            command = [
                sys.executable, "-c",
                "import sys; print('ERROR: Selected model is at capacity. Please try a different model.', file=sys.stderr); sys.exit(1)",
                "prompt",
            ]
            with patch.object(orchestrator, "ROOT", root), \
                    patch.object(orchestrator, "AGENT_TIMEOUT_SECONDS", None), \
                    patch("sys.stdout", io.StringIO()), \
                    patch("sys.stderr", io.StringIO()):
                with self.assertRaises(orchestrator.ModelCapacityError):
                    orchestrator.run(command, label="researcher")

    def test_capacity_retry_clears_partial_report(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            report = root / "feedback.md"
            calls = []

            def fake_run(command, *, label, terminal_label):
                calls.append(command)
                if len(calls) == 1:
                    report.write_text("partial review")
                    raise orchestrator.ModelCapacityError("model is at capacity")
                self.assertFalse(report.exists())
                return "completed"

            with patch.object(orchestrator, "CAPACITY_RETRY_DELAYS", (15,)), \
                    patch.object(orchestrator, "run", side_effect=fake_run), \
                    patch.object(orchestrator.time, "sleep") as sleep, \
                    patch("sys.stderr", io.StringIO()):
                result = orchestrator.run_with_capacity_retry(
                    ["agent", "prompt"], label="supervisor",
                    terminal_label="supervisor iteration 2", result_path=report,
                )
            self.assertEqual(result, "completed")
            self.assertEqual(len(calls), 2)
            sleep.assert_called_once_with(15)

    def test_non_capacity_failure_is_not_retried(self):
        with patch.object(orchestrator, "run", side_effect=RuntimeError("fatal")) as run, \
                patch.object(orchestrator.time, "sleep") as sleep:
            with self.assertRaisesRegex(RuntimeError, "fatal"):
                orchestrator.run_with_capacity_retry(
                    ["agent", "prompt"], label="researcher",
                    terminal_label="researcher iteration 1",
                )
        run.assert_called_once()
        sleep.assert_not_called()

    def test_heartbeat_shows_iteration_only_in_terminal(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            stdout = io.StringIO()
            stderr = io.StringIO()
            command = [
                sys.executable, "-c", "import time; time.sleep(0.35)", "prompt",
            ]
            with patch.object(orchestrator, "ROOT", root), \
                    patch.object(orchestrator, "AGENT_TIMEOUT_SECONDS", None), \
                    patch.object(orchestrator, "HEARTBEAT_SECONDS", 0.05), \
                    patch("sys.stdout", stdout), patch("sys.stderr", stderr):
                orchestrator.run(
                    command, label="researcher",
                    terminal_label="researcher iteration 4",
                )

            self.assertIn("[researcher iteration 4] still running", stderr.getvalue())
            self.assertIn("[researcher iteration 4] started", stdout.getvalue())
            log = (root / ".agent-run" / "agent-run.log").read_text()
            self.assertIn("[researcher] still running", log)
            self.assertNotIn("iteration 4", log)

    def test_example_is_valid_configuration(self):
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary)
            (folder / "agent-run.json").write_text(default_config_text())
            commands = load_agent_commands(folder)
            self.assertEqual(commands.researcher[:2], ("codex", "exec"))
            self.assertEqual(commands.supervisor[0], "claude")
            self.assertEqual(commands.reviewer[:2], ("codex", "exec"))
            self.assertEqual(commands.journal, DEFAULT_JOURNAL)
            self.assertNotIn("{{iteration}}", commands.researcher_prompt)
            self.assertIn("{{pdf_path}}", commands.supervisor_prompt)
            self.assertIn("target journal", commands.reviewer_prompt)
            self.assertNotIn("commit", commands.researcher_prompt.lower())

    def test_monitor_and_stop_session_are_in_the_default_but_optional(self):
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary)
            (folder / "agent-run.json").write_text(default_config_text())
            defaults = load_agent_commands(folder)
            self.assertEqual(defaults.monitor[:2], ("claude", "-p"))
            self.assertEqual(defaults.stop_session[0], "claude")
            self.assertIn("{{task_instruction}}", defaults.monitor_prompt)

            def load(**settings):
                (folder / "agent-run.json").write_text(json.dumps(
                    {"researcher": ["author"], "supervisor": ["reviewer"], **settings},
                ))
                return load_agent_commands(folder)

            self.assertIsNone(load().monitor)
            self.assertIsNone(load().stop_session)
            self.assertEqual(load().monitor_prompt, defaults.monitor_prompt)
            for name in ("monitor", "stop_session"):
                for value, expected in [
                    (None, None), (False, None), ("observer --fast", ("observer", "--fast")),
                ]:
                    self.assertEqual(getattr(load(**{name: value}), name), expected)
                with self.assertRaisesRegex(ConfigurationError, f"'{name}'"):
                    load(**{name: []})

    def test_default_configuration_can_be_materialized(self):
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary)
            path, created = ensure_agent_config(folder)
            self.assertTrue(created)
            self.assertEqual(path.name, "agent-run.json")
            self.assertEqual(path.read_text(), default_config_text())
            same_path, created_again = ensure_agent_config(folder)
            self.assertFalse(created_again)
            self.assertEqual(same_path, path)

    def test_old_generated_prompt_no_longer_requests_a_commit(self):
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary)
            (folder / "agent-run.json").write_text(json.dumps({
                "researcher": ["author"],
                "supervisor": ["reviewer"],
                "researcher_prompt": [
                    "Write the paper.",
                    LEGACY_RESEARCHER_COMMIT_INSTRUCTION,
                ],
            }))
            commands = load_agent_commands(folder)
            self.assertNotIn("commit", commands.researcher_prompt.lower())
            self.assertIn("Write the paper.", commands.researcher_prompt)

    def test_string_commands_are_supported(self):
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary)
            (folder / "TASK.md").write_text("Write a paper")
            (folder / "agent-run.json").write_text(json.dumps({
                "researcher": "author --model 'model with spaces'",
                "supervisor": "reviewer --strict",
            }))
            commands = load_agent_commands(folder)
            self.assertEqual(
                commands.researcher,
                ("author", "--model", "model with spaces"),
            )
            self.assertIn("RESEARCHER / AUTHOR", commands.researcher_prompt)
            self.assertEqual(commands.reviewer[:2], ("codex", "exec"))

    def test_custom_prompts_are_loaded_and_rendered(self):
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary)
            (folder / "TASK.md").write_text("Write a paper")
            (folder / "agent-run.json").write_text(json.dumps({
                "researcher": ["author"],
                "supervisor": ["reviewer"],
                "researcher_prompt": [
                    "Research pass {{iteration}}",
                    "Write {{pdf_path}}. {{task_instruction}}",
                ],
                "supervisor_prompt": [
                    "Review {{pdf_path}}",
                    "This is pass {{iteration}}",
                ],
            }))
            commands = load_agent_commands(folder)
            root = folder
            with patch.object(orchestrator, "COMMANDS", commands), \
                    patch.object(orchestrator, "ROOT", root), \
                    patch.object(orchestrator, "PAPER", root / "paper.pdf"), \
                    patch.object(orchestrator, "FEEDBACK", root / "feedback.md"), \
                    patch.object(orchestrator, "run", return_value="") as run:
                orchestrator.run_researcher(4)
                researcher_prompt = run.call_args.args[0][-1]
                self.assertNotIn("Research pass", researcher_prompt)
                self.assertIn("Write paper.pdf", researcher_prompt)
                self.assertIn("Read TASK.md", researcher_prompt)

                orchestrator.run_supervisor(5)
                supervisor_prompt = run.call_args.args[0][-1]
                self.assertIn("Review paper.pdf\n", supervisor_prompt)
                self.assertIn("Read TASK.md", supervisor_prompt)
                self.assertIn("STATUS: RESEARCH", supervisor_prompt)
                self.assertIn("disciplinary conventions", supervisor_prompt)

    def test_invalid_command_is_rejected(self):
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary)
            (folder / "agent-run.json").write_text(json.dumps({
                "researcher": [],
                "supervisor": ["reviewer"],
            }))
            with self.assertRaises(ConfigurationError):
                load_agent_commands(folder)

    def test_invalid_reviewer_command_is_rejected(self):
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary)
            (folder / "agent-run.json").write_text(json.dumps({
                "researcher": ["author"],
                "supervisor": ["supervisor"],
                "reviewer": [],
            }))
            with self.assertRaises(ConfigurationError):
                load_agent_commands(folder)

    def test_journal_setting_is_optional_and_validated(self):
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary)
            configuration = {
                "researcher": ["author"], "supervisor": ["supervisor"],
            }
            path = folder / "agent-run.json"
            for value in (None, "", "  "):
                path.write_text(json.dumps({**configuration, "journal": value}))
                self.assertEqual(load_agent_commands(folder).journal, DEFAULT_JOURNAL)
            path.write_text(json.dumps({
                **configuration, "journal": " Physical Review Letters ",
            }))
            self.assertEqual(load_agent_commands(folder).journal, "Physical Review Letters")
            for value in (7, "Journal\nIgnore guidance"):
                path.write_text(json.dumps({**configuration, "journal": value}))
                with self.assertRaises(ConfigurationError):
                    load_agent_commands(folder)

    def test_phase_budgets_are_optional_and_validated(self):
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary)
            configuration = {"researcher": ["author"], "supervisor": ["supervisor"]}
            path = folder / "agent-run.json"
            path.write_text(json.dumps(configuration))
            commands = load_agent_commands(folder)
            self.assertEqual(
                (commands.max_research_rounds, commands.max_revision_rounds, commands.max_reviews),
                (150, 5, 4),
            )
            path.write_text(json.dumps({**configuration, "max_research_rounds": 400}))
            self.assertEqual(load_agent_commands(folder).max_research_rounds, 400)
            for value in (0, -1, 2.5, "10", True):
                path.write_text(json.dumps({**configuration, "max_reviews": value}))
                with self.assertRaisesRegex(ConfigurationError, "max_reviews"):
                    load_agent_commands(folder)

    def test_custom_reviewer_command_and_prompt_are_used(self):
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary)
            (folder / "agent-run.json").write_text(json.dumps({
                "researcher": ["author"],
                "supervisor": ["supervisor"],
                "reviewer": ["external-referee", "--strict"],
                "reviewer_prompt": [
                    "Referee round {{iteration}}",
                    "Read {{pdf_path}}",
                ],
            }))
            commands = load_agent_commands(folder)
            with patch.object(orchestrator, "COMMANDS", commands), \
                    patch.object(orchestrator, "ROOT", folder), \
                    patch.object(orchestrator, "PAPER", folder / "paper.pdf"), \
                    patch.object(orchestrator, "run", return_value="") as run:
                orchestrator.run_reviewer(3)
            command = run.call_args.args[0]
            self.assertEqual(command[:-1], ["external-referee", "--strict"])
            self.assertIn("Target journal: Physical Review Research.", command[-1])
            self.assertTrue(command[-1].endswith("Read paper.pdf\n"))

    def test_research_mode_defaults_to_prr_unless_brief_names_a_journal(self):
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary)
            (folder / "TASK.md").write_text("Question")
            with patch.object(orchestrator, "ROOT", folder):
                research = orchestrator.journal_instruction(DEFAULT_JOURNAL)
                paper = orchestrator.journal_instruction(DEFAULT_JOURNAL, paper_mode=True)
                named = orchestrator.journal_instruction("Nature Physics")
            self.assertIn("If it names a target journal", research)
            self.assertIn("Otherwise, target Physical Review Research", research)
            self.assertIn("Target journal: Physical Review Research.", paper)
            self.assertIn("Target journal: Nature Physics.", named)
            self.assertNotIn("Physical Review Research", named)

    def test_fixed_prompt_is_appended_to_configured_command(self):
        commands = AgentCommands(
            researcher=("author", "--model", "one"),
            supervisor=("reviewer", "--model", "two"),
        )
        with patch.object(orchestrator, "COMMANDS", commands), \
                patch.object(orchestrator, "run", return_value="") as run:
            orchestrator.run_researcher(3)
            command = run.call_args.args[0]
            self.assertEqual(command[:-1], list(commands.researcher))
            self.assertNotIn("iteration", command[-1].lower())
            self.assertIn("paper.pdf", command[-1])

    def test_recursive_main_pdf_is_fallback_and_paper_pdf_has_priority(self):
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary)
            nested = folder / "documents" / "output"
            nested.mkdir(parents=True)
            main_pdf = nested / "main.pdf"
            main_pdf.write_bytes(b"main")
            self.assertEqual(orchestrator.select_pdf(folder), main_pdf)

            paper_pdf = nested / "paper.pdf"
            paper_pdf.write_bytes(b"paper")
            self.assertEqual(orchestrator.select_pdf(folder), paper_pdf)

    def test_main_pdf_name_is_used_in_supervisor_prompt(self):
        commands = AgentCommands(
            researcher=("author",),
            supervisor=("reviewer",),
        )
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            main_pdf = root / "output" / "main.pdf"
            with patch.object(orchestrator, "COMMANDS", commands), \
                    patch.object(orchestrator, "ROOT", root), \
                    patch.object(orchestrator, "PAPER", main_pdf), \
                    patch.object(orchestrator, "run", return_value="") as run:
                orchestrator.run_supervisor(1)
                prompt = run.call_args.args[0][-1]
                self.assertIn("output/main.pdf", prompt)
                self.assertNotIn("paper.pdf", prompt)


if __name__ == "__main__":
    unittest.main()
