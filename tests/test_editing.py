import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_runner import cli, editing, orchestrator
from agent_runner.config import AgentCommands, load_agent_commands


class FakeEditor:
    """An $EDITOR that replaces the edited file with queued contents."""

    def __init__(self, directory: Path, *contents: str):
        self.queue = directory / "queue.json"
        self.queue.write_text(json.dumps(list(contents)))
        script = directory / "editor.py"
        script.write_text(
            "import json, sys\n"
            f"queue = {str(self.queue)!r}\n"
            "items = json.load(open(queue))\n"
            "open(sys.argv[1], 'w').write(items.pop(0))\n"
            "json.dump(items, open(queue, 'w'))\n"
        )
        self.environment = {"VISUAL": f"{sys.executable} {script}"}

    def remaining(self) -> int:
        return len(json.loads(self.queue.read_text()))


class TaskEditingTests(unittest.TestCase):
    def test_check_reference_is_shown_but_not_saved(self):
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary)
            (folder / "TASK.md").write_text("Old question.\n")
            shown = []

            def editor(text, suffix):
                shown.append(text)
                # The user copies a line from the reference and edits inside the comment.
                return text.replace("Old question.", "Map the phase diagram.").replace("Gaps", "Gap")

            with patch.object(editing, "open_editor", side_effect=editor), \
                    patch("sys.stdout", new_callable=io.StringIO):
                editing.edit_task(folder, reference="Gaps: no scope.\n```markdown\nMap it.\n```\n<!-- x -->")
            self.assertIn("Gaps: no scope.", shown[0])
            self.assertLess(shown[0].index("Old question."), shown[0].index("Gaps"))
            self.assertEqual((folder / "TASK.md").read_text(), "Map the phase diagram.\n")

    def test_missing_task_is_written_in_editor(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            folder = root / "project"
            folder.mkdir()
            editor = FakeEditor(root, editing.TASK_HEADER + "Is A faster than B?\n")
            with patch.dict(os.environ, editor.environment), \
                    patch.object(editing, "interactive", return_value=True), \
                    patch("sys.stdout", new_callable=io.StringIO):
                self.assertIsNone(cli.missing_brief(folder, paper=False))
            self.assertEqual((folder / "TASK.md").read_text(), "Is A faster than B?\n")

    def test_empty_task_is_an_error_and_nothing_is_saved(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            folder = root / "project"
            folder.mkdir()
            editor = FakeEditor(root, editing.TASK_HEADER + "\n  \n")
            with patch.dict(os.environ, editor.environment), \
                    patch.object(editing, "interactive", return_value=True), \
                    patch("sys.stdout", new_callable=io.StringIO):
                error = cli.missing_brief(folder, paper=False)
            self.assertIn("TASK.md is empty", error)
            self.assertFalse((folder / "TASK.md").exists())

    def test_existing_lowercase_task_is_revised_in_place(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            folder = root / "project"
            folder.mkdir()
            (folder / "task.md").write_text("Old question\n")
            editor = FakeEditor(root, "New question\n")
            with patch.dict(os.environ, editor.environment), \
                    patch("sys.stdout", new_callable=io.StringIO):
                editing.edit_task(folder)
            self.assertEqual((folder / "task.md").read_text(), "New question\n")
            self.assertEqual([path.name for path in folder.iterdir()], ["task.md"])

    def test_without_terminal_the_old_error_remains(self):
        with tempfile.TemporaryDirectory() as temporary:
            with patch.object(editing, "interactive", return_value=False):
                self.assertIn("Create TASK.md", cli.missing_brief(Path(temporary), paper=False))


class ConfigEditingTests(unittest.TestCase):
    def test_invalid_config_is_reopened_until_valid(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            folder = root / "project"
            folder.mkdir()
            valid = json.dumps({"researcher": "codex exec", "supervisor": "claude -p"})
            editor = FakeEditor(root, "{not json", '{"researcher": "r"}', valid)
            with patch.dict(os.environ, editor.environment), \
                    patch("builtins.input", return_value=""), \
                    patch("sys.stdout", new_callable=io.StringIO), \
                    patch("sys.stderr", new_callable=io.StringIO) as stderr:
                editing.edit_config(folder)
            self.assertEqual(editor.remaining(), 0)
            self.assertIn("missing: supervisor", stderr.getvalue())
            self.assertEqual(load_agent_commands(folder).supervisor, ("claude", "-p"))

    def test_declining_to_fix_keeps_previous_config(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            folder = root / "project"
            folder.mkdir()
            original = json.dumps({"researcher": "r", "supervisor": "s"})
            (folder / "agent-run.json").write_text(original)
            editor = FakeEditor(root, "{broken")
            with patch.dict(os.environ, editor.environment), \
                    patch("builtins.input", return_value="n"), \
                    patch("sys.stderr", new_callable=io.StringIO), \
                    self.assertRaises(editing.EditCancelled):
                editing.edit_config(folder)
            self.assertEqual((folder / "agent-run.json").read_text(), original)

    def test_new_local_run_opens_standard_settings(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            folder = root / "project"
            folder.mkdir()
            (folder / "TASK.md").write_text("Question")
            edited = json.dumps({"researcher": "my-agent", "supervisor": "my-reviewer"})
            editor = FakeEditor(root, edited)
            with patch.dict(os.environ, editor.environment), \
                    patch.object(editing, "interactive", return_value=True), \
                    patch.object(cli, "switch_to_agent_branch"), \
                    patch.object(cli.orchestrator, "main") as run, \
                    patch("sys.stdout", new_callable=io.StringIO):
                self.assertEqual(cli.main([str(folder)]), 0)
            self.assertEqual(editor.remaining(), 0)
            self.assertEqual(json.loads((folder / "agent-run.json").read_text())["researcher"], "my-agent")
            self.assertEqual(run.call_args.args[1].researcher, ("my-agent",))


class UpdateTests(unittest.TestCase):
    def test_update_edits_both_files_and_pushes_to_remote(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            folder = root / "project"
            folder.mkdir()
            (folder / "TASK.md").write_text("Old question\n")
            config = {"researcher": "r", "supervisor": "s",
                      "remote": {"ssh": "cluster", "folder": "/scratch/p"}}
            (folder / "agent-run.json").write_text(json.dumps(config))
            config["researcher"] = "new-agent"
            editor = FakeEditor(root, "New question\n", json.dumps(config))
            with patch.dict(os.environ, editor.environment), \
                    patch.object(editing, "interactive", return_value=True), \
                    patch.object(cli.remote, "push_specs", return_value=True) as push, \
                    patch("sys.stdout", new_callable=io.StringIO) as stdout:
                self.assertEqual(cli.main(["update", str(folder)]), 0)
            self.assertEqual((folder / "TASK.md").read_text(), "New question\n")
            self.assertEqual(load_agent_commands(folder).researcher, ("new-agent",))
            push.assert_called_once_with("cluster", "/scratch/p", folder)
            self.assertIn("next agent turn", stdout.getvalue())

    def test_update_rejects_invalid_remote_settings(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            folder = root / "project"
            folder.mkdir()
            (folder / "TASK.md").write_text("Question\n")
            original = json.dumps({"researcher": "r", "supervisor": "s"})
            (folder / "agent-run.json").write_text(original)
            broken = json.dumps({"researcher": "r", "supervisor": "s", "remote": {"ssh": "c"}})
            editor = FakeEditor(root, "Question\n", broken)
            with patch.dict(os.environ, editor.environment), \
                    patch.object(editing, "interactive", return_value=True), \
                    patch("builtins.input", return_value="n"), \
                    patch("sys.stdout", new_callable=io.StringIO), \
                    patch("sys.stderr", new_callable=io.StringIO) as stderr:
                self.assertEqual(cli.main(["update", str(folder)]), 1)
            self.assertIn("remote.folder", stderr.getvalue())
            self.assertEqual((folder / "agent-run.json").read_text(), original)


class ReloadTests(unittest.TestCase):
    def test_settings_are_reloaded_between_turns(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "agent-run.json").write_text(json.dumps({"researcher": "a", "supervisor": "s"}))
            with patch.object(orchestrator, "ROOT", root), \
                    patch.object(orchestrator, "COMMANDS", AgentCommands(("old",), ("s",))), \
                    patch("sys.stdout", new_callable=io.StringIO), \
                    patch("sys.stderr", new_callable=io.StringIO) as stderr:
                orchestrator.reload_commands()
                self.assertEqual(orchestrator.COMMANDS.researcher, ("a",))
                (root / "agent-run.json").write_text("{broken")
                orchestrator.reload_commands()
                self.assertEqual(orchestrator.COMMANDS.researcher, ("a",))
            self.assertIn("keeping the previous agent settings", stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
