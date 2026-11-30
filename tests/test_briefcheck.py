import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_runner import briefcheck, cli


REPORT = """\
1. Intended outcome: a phase diagram.
2. Likely outcome: one coupling point.

## Suggested brief

```markdown
Map the phase diagram for U/t in [0, 8] (confirm).
```

VERDICT: NEEDS CHANGES
"""


class AssessmentTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.folder = Path(temporary.name)
        (self.folder / "TASK.md").write_text("Understand the phase diagram.\n")

    def agent(self, body: str) -> tuple[str, ...]:
        script = self.folder / "agent.py"
        script.write_text(body)
        return (sys.executable, str(script))

    def test_report_yields_verdict_and_suggested_brief(self):
        assessment = briefcheck.parse_assessment(REPORT)
        self.assertEqual(assessment.verdict, "NEEDS CHANGES")
        self.assertEqual(assessment.suggestion, "Map the phase diagram for U/t in [0, 8] (confirm).")
        self.assertIsNone(briefcheck.parse_assessment("No verdict here.").verdict)

    def test_agent_receives_the_brief_and_runs_in_the_project(self):
        command = self.agent(
            "import os, sys\n"
            "prompt = sys.argv[-1]\n"
            "assert 'Understand the phase diagram.' in prompt and 'VERDICT: GOOD' in prompt\n"
            "assert os.path.isfile('TASK.md')\n"
            f"print({REPORT!r})\n"
        )
        with patch("sys.stdout", new_callable=io.StringIO):
            assessment = briefcheck.assess(self.folder, command)
        self.assertEqual(assessment.verdict, "NEEDS CHANGES")

    def test_failures_are_reported(self):
        command = self.agent("import sys\nprint('quota exceeded', file=sys.stderr)\nsys.exit(3)\n")
        with patch("sys.stdout", new_callable=io.StringIO), \
                self.assertRaisesRegex(RuntimeError, "exit code 3: quota exceeded"):
            briefcheck.assess(self.folder, command)
        with self.assertRaisesRegex(RuntimeError, "not installed here"):
            briefcheck.assess(self.folder, ("no-such-agent-command",))

    def test_codex_may_run_outside_a_git_repository(self):
        self.assertEqual(
            briefcheck.check_invocation(("/usr/bin/codex", "exec", "--model", "m")),
            ["/usr/bin/codex", "exec", "--skip-git-repo-check", "--model", "m"],
        )
        self.assertEqual(briefcheck.check_invocation(("claude", "-p")), ["claude", "-p"])
        already = ("codex", "exec", "--skip-git-repo-check")
        self.assertEqual(briefcheck.check_invocation(already), list(already))

    def test_project_supervisor_is_used_when_configured(self):
        self.assertEqual(briefcheck.check_command(self.folder)[0], "claude")
        (self.folder / "agent-run.json").write_text(json.dumps({
            "researcher": ["codex", "exec"], "supervisor": ["my-supervisor", "-p"],
        }))
        self.assertEqual(briefcheck.check_command(self.folder), ("my-supervisor", "-p"))


class ReviewTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.folder = Path(temporary.name)
        (self.folder / "TASK.md").write_text("Understand the phase diagram.\n")
        self.checks = 0

    def check(self, folder):
        self.checks += 1
        return briefcheck.parse_assessment(REPORT)

    def review(self, answers, *, interactive=True):
        with patch.object(briefcheck.editing, "interactive", return_value=interactive), \
                patch("builtins.input", side_effect=answers), \
                patch.object(briefcheck.editing, "edit_task") as edit, \
                patch("sys.stdout", new_callable=io.StringIO) as stdout:
            result = briefcheck.review_brief(self.folder, run_check=self.check)
        return result, edit, stdout.getvalue()

    def test_suggested_brief_is_written_then_opened(self):
        result, edit, output = self.review(["s", "c"])
        self.assertTrue(result)
        self.assertEqual((self.folder / "TASK.md").read_text(),
                         "Map the phase diagram for U/t in [0, 8] (confirm).\n")
        edit.assert_called_once_with(self.folder, reference=briefcheck.parse_assessment(REPORT).text)
        self.assertEqual(output.count("Intended outcome"), 1)

    def test_recheck_and_abort(self):
        result, _, output = self.review(["x", "r", "a"])
        self.assertFalse(result)
        self.assertEqual(self.checks, 2)
        self.assertIn("Please answer one of", output)
        self.assertEqual(output.count("Intended outcome"), 2)

    def test_missing_brief_is_written_before_the_check(self):
        (self.folder / "TASK.md").unlink()

        def write(folder, **kwargs):
            (folder / "TASK.md").write_text("A new question.\n")

        with patch.object(briefcheck.editing, "interactive", return_value=True), \
                patch("builtins.input", side_effect=["c"]), \
                patch.object(briefcheck.editing, "edit_task", side_effect=write) as edit, \
                patch("sys.stdout", new_callable=io.StringIO) as stdout:
            self.assertTrue(briefcheck.review_brief(self.folder, run_check=self.check))
        edit.assert_called_once_with(self.folder)
        self.assertEqual(self.checks, 1)
        self.assertIn("No TASK.md yet", stdout.getvalue())
        (self.folder / "TASK.md").unlink()
        with patch.object(briefcheck.editing, "interactive", return_value=False), \
                self.assertRaisesRegex(RuntimeError, "no TASK.md"):
            briefcheck.review_brief(self.folder, run_check=self.check)

    def test_without_a_terminal_only_a_good_verdict_starts(self):
        result, _, output = self.review([], interactive=False)
        self.assertFalse(result)
        self.assertIn("gave NEEDS CHANGES; not starting", output)
        self.check = lambda folder: briefcheck.parse_assessment("Fine.\nVERDICT: GOOD\n")
        self.assertTrue(self.review([], interactive=False)[0])


class CommandLineTests(unittest.TestCase):
    def test_declined_check_stops_a_local_run(self):
        with tempfile.TemporaryDirectory() as temporary:
            (Path(temporary) / "TASK.md").write_text("Question.\n")
            with patch.object(cli.briefcheck, "review_brief", return_value=False) as review, \
                    patch.object(cli.orchestrator, "main") as run:
                self.assertEqual(cli.main([temporary, "--checkprompt"]), 1)
            review.assert_called_once()
            run.assert_not_called()

    def test_remote_brief_is_checked_locally_before_launch(self):
        def edit_remote_specs(host, folder, edit, *, create):
            self.assertTrue(create)
            with tempfile.TemporaryDirectory() as temporary:
                (Path(temporary) / "TASK.md").write_text("Question.\n")
                edit(Path(temporary))
            return ["TASK.md"]

        for decision, launches in ((True, 1), (False, 0)):
            with patch.object(cli.remote, "edit_remote_specs", side_effect=edit_remote_specs) as fetch, \
                    patch.object(cli.briefcheck, "review_brief", return_value=decision), \
                    patch.object(cli.remote, "launch", return_value=0) as launch, \
                    patch("sys.stdout", new_callable=io.StringIO) as stdout:
                cli.main(["--ssh=cluster", "--folder=~/project", "--checkprompt"])
            self.assertEqual(fetch.call_args.args[:2], ("cluster", "~/project"))
            self.assertEqual(launch.call_count, launches)
            self.assertIn("Uploaded TASK.md to cluster.", stdout.getvalue())


if __name__ == "__main__":
    unittest.main()
