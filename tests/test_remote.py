import io
import json
import os
import subprocess
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_runner import cli, dashboard, remote


_settings = None


def setUpModule():
    # Keep pool updates away from the real ~/.config/agent-run/settings.json.
    global _settings
    directory = tempfile.mkdtemp()
    _settings = patch.object(remote, "_settings_file", return_value=Path(directory) / "settings.json")
    _settings.start()


def tearDownModule():
    _settings.stop()


class SessionNameTests(unittest.TestCase):
    def test_session_is_named_after_project_folder(self):
        self.assertEqual(
            remote.session_name("/scratch/vimohr/Hubbard_Holstein_new/"),
            "Hubbard_Holstein_new",
        )
        self.assertEqual(remote.session_name("~/my project"), "my_project")
        with self.assertRaises(RuntimeError):
            remote.session_name("/")


class RunnerArgumentTests(unittest.TestCase):
    def test_every_runner_option_is_forwarded(self):
        args = cli.build_parser().parse_args([
            "--folder", "project", "--ssh", "cluster", "--paper",
            "--status-log-tail", "--email=reader@example.com",
            "--timeout", "3600", "--heartbeat", "10", "--verbose",
        ])
        self.assertEqual(cli.runner_arguments(args), [
            "--paper", "--status-log-tail", "--email=reader@example.com",
            "--timeout", "3600", "--heartbeat", "10", "--verbose",
        ])
        # New options must be forwarded or listed here deliberately.
        local_only = {"help", "version", "folder", "folder_option", "ssh", "status_gist", "attach", "checkprompt"}
        forwarded = {"paper", "status_log_tail", "email", "timeout", "heartbeat", "verbose"}
        dests = {action.dest for action in cli.build_parser()._actions}
        self.assertEqual(dests - local_only, forwarded)

    def test_defaults_forward_nothing(self):
        args = cli.build_parser().parse_args(["project"])
        self.assertEqual(cli.runner_arguments(args), [])

    def test_ssh_dispatches_to_remote_launch(self):
        with patch.object(cli.remote, "launch", return_value=0) as launch:
            self.assertEqual(
                cli.main(["--ssh=cluster", "--folder=/scratch/project", "--paper"]), 0,
            )
        launch.assert_called_once_with(
            "cluster", "/scratch/project", ["--paper"],
            status_gist=None, local_project=None, attach=False,
        )

    def test_folder_must_be_given_exactly_once(self):
        for argv in (["--ssh=cluster"], ["a", "--folder=b"]):
            with self.subTest(argv=argv), patch("sys.stderr", new_callable=io.StringIO), \
                    self.assertRaises(SystemExit) as error:
                cli.main(argv)
            self.assertEqual(error.exception.code, 2)


class StatusGistTests(unittest.TestCase):
    def test_existing_gist_for_folder_is_reused(self):
        listing = "\n".join(json.dumps(gist) for gist in (
            {"id": "aaa111", "description": "notes"},
            {"id": "bbb222", "description": "agent-run status: cluster:/scratch/project"},
        ))
        with patch.object(remote, "status_gist_pool", return_value=[]), \
                patch.object(remote, "_gh", return_value=listing) as gh:
            self.assertEqual(remote.ensure_status_gist("cluster", "/scratch/project"), "bbb222")
        self.assertEqual(gh.call_count, 1)

    def test_missing_gist_is_created_secret(self):
        with patch.object(remote, "status_gist_pool", return_value=[]), \
                patch.object(remote, "_gh", side_effect=["", "https://gist.github.com/user/ccc333"]) as gh:
            self.assertEqual(remote.ensure_status_gist("cluster", "/scratch/project"), "ccc333")
        create = gh.call_args.args
        self.assertEqual(create[:2], ("gist", "create"))
        self.assertNotIn("--public", create)
        self.assertIn("agent-run status: cluster:/scratch/project", create)

    def test_token_file_is_used_when_environment_is_unset(self):
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary)
            token = home / dashboard.GIST_TOKEN_PATH
            token.parent.mkdir(parents=True)
            token.write_text("file-token\n")
            with patch.dict(os.environ, {}, clear=True), \
                    patch.object(dashboard.Path, "home", return_value=home):
                self.assertEqual(dashboard.gist_token(), "file-token")
            with patch.dict(os.environ, {dashboard.GIST_TOKEN_ENV: "env-token"}):
                self.assertEqual(dashboard.gist_token(), "env-token")


class GistPoolTests(unittest.TestCase):
    NOW = "2026-11-29T16:00:00+00:00"

    @classmethod
    def snapshot(cls, project, status, updated=None, heartbeat=30):
        return {
            "project_name": project, "updated": updated or cls.NOW,
            "heartbeat_seconds": heartbeat,
            "events": [{"status": "Running"}, {"status": status}],
        }

    def choose(self, slots, folder="/scratch/hh"):
        """Run the pool choice against fake Gists; return (choice, PATCH calls)."""
        patches = []

        def gh(*args, input_text=None):
            if "--method" in args:
                patches.append(args)
                return ""
            gist = args[1].split("/", 1)[1]
            description, snapshot = slots[gist]
            return json.dumps([description, json.dumps(snapshot) if snapshot is not None else ""])

        real_datetime = remote.datetime
        with patch.object(remote, "_gh", side_effect=gh), \
                patch.object(remote, "datetime") as clock, \
                patch("sys.stdout", new_callable=io.StringIO) as stdout:
            clock.now.return_value = real_datetime.fromisoformat(self.NOW)
            clock.fromisoformat = real_datetime.fromisoformat
            choice = remote.choose_pool_gist(list(slots), "cluster", folder)
        return choice, patches, stdout.getvalue()

    def test_this_projects_slot_is_reused_even_while_running(self):
        slots = {
            "aaa111": ("", None),
            "bbb222": ("agent-run status: cluster:/scratch/hh", self.snapshot("hh", "Running")),
        }
        choice, patches, _ = self.choose(slots)
        self.assertEqual(choice, "bbb222")
        self.assertEqual(patches, [])

    def test_hand_made_gist_is_matched_by_project_name_and_labelled(self):
        slots = {"aaa111": ("", self.snapshot("hh", "Accepted"))}
        choice, patches, _ = self.choose(slots)
        self.assertEqual(choice, "aaa111")
        self.assertIn("description=agent-run status: cluster:/scratch/hh", patches[0])

    def test_busy_slots_are_skipped_for_a_free_or_stale_one(self):
        slots = {
            "aaa111": ("agent-run status: cluster:/scratch/other", self.snapshot("other", "Running")),
            "bbb222": ("agent-run status: cluster:/scratch/old",
                       self.snapshot("old", "Running", updated="2026-11-29T15:00:00+00:00")),
        }
        choice, patches, _ = self.choose(slots)
        self.assertEqual(choice, "bbb222")
        self.assertIn("description=agent-run status: cluster:/scratch/hh", patches[0])

    def test_slow_heartbeat_keeps_a_quiet_run_busy(self):
        quiet = self.snapshot("other", "Running", updated="2026-11-29T15:00:00+00:00", heartbeat=3600)
        self.assertFalse(remote.slot_is_free(quiet, remote.datetime.fromisoformat(self.NOW)))

    def test_run_waiting_for_jobs_keeps_its_slot(self):
        slots = {
            "aaa111": ("agent-run status: cluster:/scratch/other",
                       self.snapshot("other", "Waiting for jobs")),
            "bbb222": ("agent-run status: cluster:/scratch/old", self.snapshot("old", "Interrupted")),
        }
        choice, _, _ = self.choose(slots)
        self.assertEqual(choice, "bbb222")
        del slots["bbb222"]
        choice, patches, output = self.choose(slots)
        self.assertIsNone(choice)
        self.assertEqual(patches, [])
        self.assertIn("aaa111 (other)", output)

    def test_ended_or_stale_runs_free_their_slot(self):
        now = remote.datetime.fromisoformat(self.NOW)
        for status in sorted(remote.FINAL_STATUSES):
            with self.subTest(status=status):
                self.assertTrue(remote.slot_is_free(self.snapshot("other", status), now))
        stale = self.snapshot("other", "Waiting for jobs", updated="2026-11-29T15:00:00+00:00")
        self.assertTrue(remote.slot_is_free(stale, now))

    def test_all_busy_returns_none_and_names_the_holders(self):
        slots = {"aaa111": ("agent-run status: cluster:/scratch/other", self.snapshot("other", "Running"))}
        choice, patches, output = self.choose(slots)
        self.assertIsNone(choice)
        self.assertEqual(patches, [])
        self.assertIn("aaa111 (other)", output)

    def test_created_gist_is_added_to_the_pool_and_other_settings_kept(self):
        with tempfile.TemporaryDirectory() as temporary:
            settings = Path(temporary) / "config" / "settings.json"
            gh = ["", "https://gist.github.com/user/ddd444"]
            with patch.object(remote, "_settings_file", return_value=settings), \
                    patch.object(remote, "_gh", side_effect=gh), \
                    patch("sys.stdout", new_callable=io.StringIO) as stdout:
                self.assertEqual(remote.ensure_status_gist("cluster", "/scratch/hh"), "ddd444")
                self.assertEqual(json.loads(settings.read_text()), {"status_gists": ["ddd444"]})
                settings.write_text('{"theme": "dark", "status_gists": ["aaa111"]}')
                remote.add_to_pool("eee555")
                remote.add_to_pool("eee555")
            self.assertEqual(json.loads(settings.read_text()),
                             {"theme": "dark", "status_gists": ["aaa111", "eee555"]})
            self.assertIn("Added status Gist ddd444", stdout.getvalue())

    def test_busy_pool_falls_back_to_project_gist(self):
        with patch.object(remote, "status_gist_pool", return_value=["aaa111"]), \
                patch.object(remote, "choose_pool_gist", return_value=None), \
                patch.object(remote, "_gh", return_value=json.dumps(
                    {"id": "ccc333", "description": "agent-run status: cluster:/scratch/hh"})), \
                patch("sys.stdout", new_callable=io.StringIO):
            self.assertEqual(remote.ensure_status_gist("cluster", "/scratch/hh"), "ccc333")

    def test_pool_is_read_from_settings_and_validated(self):
        with tempfile.TemporaryDirectory() as temporary:
            settings = Path(temporary) / "settings.json"
            with patch.object(remote, "_settings_file", return_value=settings):
                self.assertEqual(remote.status_gist_pool(), [])
                settings.write_text('{"status_gists": ["d354c2f2", "abc123"]}')
                self.assertEqual(remote.status_gist_pool(), ["d354c2f2", "abc123"])
                settings.write_text('{"status_gists": ["not a gist"]}')
                with self.assertRaisesRegex(RuntimeError, "list of Gist IDs"):
                    remote.status_gist_pool()


class LaunchTests(unittest.TestCase):
    def test_token_goes_over_stdin_and_runner_starts_in_screen(self):
        calls = []

        def run(command, **kwargs):
            calls.append((command, kwargs))
            result = subprocess.CompletedProcess(command, 0, stdout=b"", stderr=b"")
            if "-t" not in command:
                result.stdout = (
                    b"Last login banner\nagent-run 0.7.4 (b800f7f12345)\n"
                    b"existing\n/scratch/vimohr/project\n"
                )
            return result

        with patch.object(remote.shutil, "which", return_value="/usr/bin/gh"), \
                patch.object(remote, "_gh", return_value="secret-token"), \
                patch.object(remote, "ensure_status_gist", return_value="abc123") as gist, \
                patch.object(remote, "sync_install") as sync, \
                patch.object(remote.subprocess, "run", side_effect=run), \
                patch("sys.stdout", new_callable=io.StringIO) as stdout:
            self.assertEqual(remote.launch("cluster", "~/project", ["--paper"], status_gist=None), 0)

        gist.assert_called_once_with("cluster", "/scratch/vimohr/project")
        sync.assert_called_once_with("cluster", "agent-run 0.7.4 (b800f7f12345)")
        (resolve, resolve_options), (attach, _) = calls
        self.assertEqual(resolve[:2], ["ssh", "cluster"])
        self.assertEqual(resolve_options["input"], b"secret-token\n")
        self.assertEqual(attach[:3], ["ssh", "-t", "cluster"])
        for command, _ in calls:
            self.assertNotIn("secret-token", " ".join(command))
        self.assertIn("agent-run . --paper --status-gist abc123", attach[-1])
        self.assertTrue(attach[-1].endswith(" detach paper"), attach[-1])
        self.assertIn("ssh -t cluster screen -r project", stdout.getvalue())
        self.assertIn("project", attach[-1])
        self.assertIn("https://gist.github.com/abc123", stdout.getvalue())

    def test_explicit_gist_is_used_without_creating_one(self):
        def run(command, **kwargs):
            return subprocess.CompletedProcess(
                command, 0, stdout=b"agent-run 0.7.4\nexisting\n/srv/project\n", stderr=b"",
            )

        for gh_path, token in (("/usr/bin/gh", b"secret-token\n"), (None, None)):
            with self.subTest(gh=gh_path), \
                    patch.object(remote.shutil, "which", return_value=gh_path), \
                    patch.object(remote, "_gh", return_value="secret-token"), \
                    patch.object(remote, "ensure_status_gist") as gist, \
                    patch.object(remote, "sync_install"), \
                    patch.object(remote.subprocess, "run", side_effect=run) as ssh, \
                    patch("sys.stdout", new_callable=io.StringIO):
                remote.launch("cluster", "/srv/project", [], status_gist="def456")
            gist.assert_not_called()
            self.assertEqual(ssh.call_args_list[0].kwargs["input"], token)
            self.assertIn("--status-gist def456", ssh.call_args.args[0][-1])

    def test_missing_remote_folder_is_reported(self):
        def run(command, **kwargs):
            return subprocess.CompletedProcess(command, 3, stdout=b"", stderr=b"")

        with patch.object(remote.shutil, "which", return_value=None), \
                patch.object(remote.subprocess, "run", side_effect=run), \
                self.assertRaisesRegex(RuntimeError, "no folder /missing on cluster"):
            remote.launch("cluster", "/missing", [], status_gist="def456")


class SyncInstallTests(unittest.TestCase):
    SOURCE = ("https://github.com/vimohr/agent-runner.git", "b800f7f123456789" + "0" * 24)

    def run_sync(self, remote_version, source=SOURCE, returncode=0):
        result = subprocess.CompletedProcess([], returncode, stdout="", stderr="no network")
        with patch.object(remote.install, "git_source", return_value=source), \
                patch.object(remote, "_ssh", return_value=result) as ssh, \
                patch("sys.stdout", new_callable=io.StringIO) as stdout:
            remote.sync_install("cluster", remote_version)
        return ssh, stdout.getvalue()

    def test_same_commit_is_left_alone(self):
        ssh, _ = self.run_sync("agent-run 0.7.4 (b800f7f12345)")
        ssh.assert_not_called()

    def test_missing_old_or_different_install_gets_local_commit(self):
        for version in ("missing", "agent-run 0.7.3", "agent-run 0.7.4 (c349a0d60bc7)"):
            with self.subTest(version=version):
                ssh, output = self.run_sync(version)
                ssh.assert_called_once_with(
                    "cluster", remote.INSTALL,
                    f"git+{self.SOURCE[0]}@{self.SOURCE[1]}",
                )
                self.assertIn("Installing agent-run b800f7f12345 on cluster", output)

    def test_failed_install_is_reported(self):
        with self.assertRaisesRegex(RuntimeError, "no network"):
            self.run_sync("missing", returncode=1)

    def test_non_git_copy_uses_remote_install_or_explains(self):
        ssh, output = self.run_sync("agent-run 0.7.3", source=None)
        ssh.assert_not_called()
        self.assertIn("using agent-run 0.7.3 on cluster", output)
        with self.assertRaisesRegex(RuntimeError, "not installed on cluster"):
            self.run_sync("missing", source=None)

    def test_version_output_reports_commit(self):
        with patch.object(remote.install, "git_source", return_value=self.SOURCE):
            self.assertEqual(remote.install.version_string().split()[-1], "(b800f7f12345)")
        self.assertEqual(remote.install.reported_commit("agent-run 0.7.4 (b800f7f12345)"), "b800f7f12345")
        self.assertIsNone(remote.install.reported_commit("agent-run 0.7.3"))


class RemoteUpdateTests(unittest.TestCase):
    CONFIG = '{\n  "journal": "",\n  "researcher": ["codex", "exec"],\n  "supervisor": "claude -p"\n}\n'

    @staticmethod
    def tar_of(files):
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w") as tar:
            for name, data in files.items():
                info = tarfile.TarInfo(name)
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
        return buffer.getvalue()

    def run_update(self, fetched, edit, *, exists=True, create=False):
        calls = []

        def ssh(host, script, *args, input_data=None, binary=False, **kwargs):
            calls.append((script, args, input_data))
            if script == remote.RESOLVE_FOLDER:
                if not exists and args[2] != "create":
                    return subprocess.CompletedProcess([], 3, stdout="", stderr="")
                return subprocess.CompletedProcess([], 0, stdout="agent-run 0.7.4\nexisting\n/scratch/p\n", stderr="")
            if script == remote.FETCH_SPECS:
                code = 0 if fetched else 6
                return subprocess.CompletedProcess([], code, stdout=fetched, stderr="")
            return subprocess.CompletedProcess([], 0, stdout="", stderr="")

        with patch.object(remote, "_ssh", side_effect=ssh):
            changed = remote.edit_remote_specs("cluster", "~/p", edit, create=create)
        return changed, calls

    def test_missing_folder_is_created_only_for_a_new_brief(self):
        with self.assertRaisesRegex(RuntimeError, "no folder ~/p on cluster"):
            self.run_update(b"", lambda directory: None, exists=False)
        changed, calls = self.run_update(b"", lambda directory: None, exists=False, create=True)
        self.assertEqual(changed, [])
        self.assertNotIn("create", [call[1][2] for call in calls if call[0] == remote.RESOLVE_FOLDER])

        def write(directory):
            self.assertEqual(list(directory.iterdir()), [])
            (directory / "TASK.md").write_text("Question\n")

        changed, calls = self.run_update(b"", write, exists=False, create=True)
        self.assertEqual(changed, ["TASK.md"])
        resolves = [call[1] for call in calls if call[0] == remote.RESOLVE_FOLDER]
        self.assertEqual(resolves, [("~/p", "", ""), ("~/p", "", "create")])
        self.assertEqual([call[1] for call in calls if call[0] == remote.EXTRACT], [("/scratch/p",)])

    def test_existing_folder_without_brief_needs_create(self):
        with self.assertRaisesRegex(RuntimeError, "has no TASK.md"):
            self.run_update(b"", lambda directory: None)
        changed, _ = self.run_update(
            b"", lambda directory: (directory / "TASK.md").write_text("Q\n"), create=True,
        )
        self.assertEqual(changed, ["TASK.md"])

    def test_only_changed_files_are_uploaded_verbatim(self):
        fetched = self.tar_of({"TASK.md": b"Question\n", "agent-run.json": self.CONFIG.encode()})

        def edit(directory):
            config = directory / "agent-run.json"
            config.write_text(config.read_text().replace('"journal": ""', '"journal": "Physical Review Research"'))

        changed, calls = self.run_update(fetched, edit)
        self.assertEqual(changed, ["agent-run.json"])
        extract = [call for call in calls if call[0] == remote.EXTRACT]
        self.assertEqual(len(extract), 1)
        self.assertEqual(extract[0][1], ("/scratch/p",))
        with tarfile.open(fileobj=io.BytesIO(extract[0][2])) as tar:
            self.assertEqual(tar.getnames(), ["agent-run.json"])
            uploaded = tar.extractfile("agent-run.json").read().decode()
        # The compact layout of the remote file is kept.
        self.assertEqual(uploaded, self.CONFIG.replace('"journal": ""', '"journal": "Physical Review Research"'))

    def test_no_changes_upload_nothing(self):
        fetched = self.tar_of({"TASK.md": b"Question\n"})
        changed, calls = self.run_update(fetched, lambda directory: None)
        self.assertEqual(changed, [])
        self.assertNotIn(remote.EXTRACT, [call[0] for call in calls])

    def test_unexpected_files_are_refused(self):
        fetched = self.tar_of({"../evil": b"x"})
        with self.assertRaisesRegex(RuntimeError, "unexpected file"):
            self.run_update(fetched, lambda directory: None)

    def test_update_dispatches_remote_folder(self):
        with patch.object(cli.editing, "interactive", return_value=True), \
                patch.object(cli.remote, "edit_remote_specs", return_value=["agent-run.json"]) as edit, \
                patch("sys.stdout", new_callable=io.StringIO) as stdout:
            self.assertEqual(cli.main(["update", "--ssh=cluster", "--folder=/scratch/p"]), 0)
        edit.assert_called_once_with("cluster", "/scratch/p", cli.edit_project)
        self.assertIn("Uploaded agent-run.json to cluster:/scratch/p", stdout.getvalue())


class FetchScriptTests(unittest.TestCase):
    def test_fetch_prefers_uppercase_task_and_reports_empty_projects(self):
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary)
            (folder / "agent-run.json").write_text("{}")
            (folder / "notes.txt").write_text("not sent")
            result = subprocess.run(
                ["bash", "-c", remote.FETCH_SPECS, "x", str(folder)], capture_output=True,
            )
            with tarfile.open(fileobj=io.BytesIO(result.stdout)) as tar:
                self.assertEqual(tar.getnames(), ["agent-run.json"])
            (folder / "agent-run.json").unlink()
            result = subprocess.run(["bash", "-c", remote.FETCH_SPECS, "x", str(folder)])
            self.assertEqual(result.returncode, 6)


class ResolveScriptTests(unittest.TestCase):
    def run_script(self, home, folder, token_path="", token=None, create=""):
        bin_directory = home / "bin"
        bin_directory.mkdir(exist_ok=True)
        fake = bin_directory / "agent-run"
        fake.write_text("#!/bin/sh\necho 'agent-run 0.7.4 (b800f7f12345)'\n")
        fake.chmod(0o755)
        environment = {"HOME": str(home), "PATH": f"{bin_directory}:/usr/bin:/bin"}
        return subprocess.run(
            ["bash", "-c", remote.RESOLVE_FOLDER, "test", folder, token_path, create],
            input=token, text=True, capture_output=True, env=environment,
        )

    def test_tilde_folder_resolves_and_token_is_private(self):
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary).resolve()
            (home / "project").mkdir()
            result = self.run_script(home, "~/project", dashboard.GIST_TOKEN_PATH, "tok\n")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.splitlines()[-2:], ["new", str(home / "project")])
            self.assertEqual(result.stdout.splitlines()[0], "agent-run 0.7.4 (b800f7f12345)")
            token = home / dashboard.GIST_TOKEN_PATH
            self.assertEqual(token.read_text(), "tok\n")
            self.assertEqual(token.stat().st_mode & 0o777, 0o600)

    def test_missing_folder_exits_with_code_three(self):
        with tempfile.TemporaryDirectory() as temporary:
            result = self.run_script(Path(temporary), "/does/not/exist")
            self.assertEqual(result.returncode, 3)

    def test_create_makes_missing_folder_and_reports_used_folder(self):
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary).resolve()
            result = self.run_script(home, "~/a/b", create="create")
            self.assertEqual(result.stdout.splitlines()[-2:], ["new", str(home / "a/b")])
            (home / "a/b/.agent-run").mkdir()
            result = self.run_script(home, "~/a/b", create="create")
            self.assertEqual(result.stdout.splitlines()[-2:], ["existing", str(home / "a/b")])


if __name__ == "__main__":
    unittest.main()
