import io
import json
import subprocess
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_runner import cli, project
from agent_runner.config import ConfigurationError, load_agent_commands


class InitTests(unittest.TestCase):
    def test_init_creates_config_with_remote_settings(self):
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary) / "hh"
            with patch("sys.stdout", new_callable=io.StringIO):
                self.assertEqual(cli.main([
                    "init", str(folder), "--ssh=cluster",
                    "--remote-folder=/scratch/me/hh", "--email=me@example.com",
                ]), 0)
            # No placeholder brief: the first run asks for the real one.
            self.assertFalse((folder / "TASK.md").exists())
            settings = project.remote_settings(folder)
            self.assertEqual(settings, {
                "ssh": "cluster", "folder": "/scratch/me/hh",
                "email": "me@example.com", "paper": False,
            })
            # The agent configuration is still the packaged default.
            self.assertTrue(load_agent_commands(folder).researcher)

    def test_init_never_overwrites_existing_files(self):
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary)
            (folder / "TASK.md").write_text("My question")
            (folder / "agent-run.json").write_text('{"researcher": "r", "supervisor": "s"}')
            created = project.init_project(folder, ssh="cluster", remote_folder="/x", email="")
            self.assertEqual(created, ["agent-run.json"])
            self.assertEqual((folder / "TASK.md").read_text(), "My question")
            self.assertEqual((folder / "TASK.md").read_text(), "My question")
            contents = json.loads((folder / "agent-run.json").read_text())
            self.assertEqual(contents["researcher"], "r")
            self.assertEqual(contents["remote"], {"ssh": "cluster", "folder": "/x", "paper": False})
            self.assertEqual(project.init_project(folder, ssh="other", remote_folder="/y", email=""), [])


class SettingsTests(unittest.TestCase):
    def write(self, folder, remote):
        (folder / "agent-run.json").write_text(json.dumps({
            "researcher": "r", "supervisor": "s", "remote": remote,
        }))

    def test_invalid_settings_are_rejected(self):
        cases = (
            ({"ssh": "c"}, "remote.folder"),
            ({"ssh": "c", "folder": "/x", "paper": "yes"}, "wrong type"),
            ({"ssh": "c", "folder": "/x", "timeout": True}, "wrong type"),
            ({"ssh": "c", "folder": "/x", "host": "c"}, "unknown setting"),
        )
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary)
            for remote, message in cases:
                self.write(folder, remote)
                with self.subTest(remote=remote), self.assertRaisesRegex(ConfigurationError, message):
                    project.remote_settings(folder)

    def test_settings_become_defaults_and_flags_override(self):
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary)
            (folder / "TASK.md").write_text("Question")
            self.write(folder, {
                "ssh": "cluster", "folder": "/scratch/hh", "email": "me@example.com",
                "paper": True, "timeout": 3600, "status_gist": "abc123",
            })
            with patch.object(cli.remote, "launch", return_value=0) as launch:
                self.assertEqual(cli.main([str(folder), "--paper=false", "--heartbeat", "10"]), 0)
            launch.assert_called_once_with(
                "cluster", "/scratch/hh",
                ["--email=me@example.com", "--timeout", "3600", "--heartbeat", "10"],
                status_gist="abc123", local_project=folder, attach=False,
            )

    def test_invalid_email_setting_is_reported(self):
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary)
            self.write(folder, {"ssh": "c", "folder": "/x", "email": "a@b.ch,c@d.ch"})
            with patch("sys.stderr", new_callable=io.StringIO), \
                    self.assertRaises(SystemExit) as error:
                cli.main([str(folder)])
            self.assertEqual(error.exception.code, 2)


class UploadTests(unittest.TestCase):
    def make_project(self, folder):
        (folder / "TASK.md").write_text("Question")
        (folder / "agent-run.json").write_text(json.dumps({
            "researcher": "r", "supervisor": "s",
            "remote": {"ssh": "cluster", "folder": "/x"},
        }))
        (folder / "data").mkdir()
        (folder / "data/input.csv").write_text("a,b\n")
        (folder / ".DS_Store").write_text("")
        (folder / ".agent-run").mkdir()
        (folder / ".agent-run/agent-run.log").write_text("")

    def test_inputs_are_uploaded_only_to_a_new_project(self):
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary)
            self.make_project(folder)
            names = lambda new: [
                path.relative_to(folder).as_posix()
                for path in project.upload_files(folder, new=new)
            ]
            self.assertEqual(names(True), ["TASK.md", "agent-run.json", "data/input.csv"])
            self.assertEqual(names(False), ["TASK.md", "agent-run.json"])

    def test_archive_drops_remote_settings_and_extracts_with_tar(self):
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary) / "local"
            folder.mkdir()
            self.make_project(folder)
            data = project.archive(folder, project.upload_files(folder, new=True))
            with tarfile.open(fileobj=io.BytesIO(data)) as tar:
                self.assertEqual({member.uname for member in tar.getmembers()}, {""})
            target = Path(temporary) / "remote"
            target.mkdir()
            subprocess.run(["tar", "-xf", "-"], input=data, cwd=target, check=True)
            config = json.loads((target / "agent-run.json").read_text())
            self.assertNotIn("remote", config)
            self.assertEqual(config["researcher"], "r")
            self.assertEqual((target / "data/input.csv").read_text(), "a,b\n")
            # The remote runner must treat the folder as a normal project.
            self.assertIsNone(project.remote_settings(target))


if __name__ == "__main__":
    unittest.main()
