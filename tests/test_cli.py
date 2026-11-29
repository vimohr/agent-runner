import json
import io
from email import message_from_bytes, policy
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_runner import cli


class AgentRunTests(unittest.TestCase):
    def test_paper_flag_forms(self):
        parser = cli.build_parser()
        for args in ([".", "--paper"], ["--paper", "."], [".", "--paper=true"]):
            self.assertTrue(parser.parse_args(args).paper)
        for args in (["."], [".", "--paper=false"]):
            self.assertFalse(parser.parse_args(args).paper)

    @staticmethod
    def write_config(folder):
        (folder / "agent-run.json").write_text(json.dumps({
            "researcher": ["research-agent", "--model", "author-model"],
            "supervisor": ["review-agent", "--model", "reviewer-model"],
        }))

    def test_empty_folder_reports_required_input_before_setup(self):
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary)
            for flags, hint in (([], "research question"), (["--paper"], "paper.pdf or main.pdf")):
                with self.subTest(flags=flags), patch("sys.stderr", new_callable=io.StringIO) as stderr:
                    with self.assertRaises(SystemExit) as error:
                        cli.main([str(folder), *flags])
                    self.assertEqual(error.exception.code, 2)
                    self.assertIn("TASK.md (or task.md)", stderr.getvalue())
                    self.assertIn(str(folder), stderr.getvalue())
                    self.assertIn(hint, stderr.getvalue())
                    self.assertEqual(list(folder.iterdir()), [])

    def test_task_starts_orchestrator(self):
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary)
            (folder / "TASK.md").write_text("Write a paper")
            self.write_config(folder)
            with patch.object(cli, "switch_to_agent_branch") as switch, \
                    patch.object(cli.orchestrator, "main") as run:
                self.assertEqual(cli.main([str(folder)]), 0)
                switch.assert_called_once_with(folder.resolve())
                commands = run.call_args.args[1]
                self.assertEqual(
                    commands.researcher,
                    ("research-agent", "--model", "author-model"),
                )
                self.assertEqual(
                    commands.supervisor,
                    ("review-agent", "--model", "reviewer-model"),
                )
                self.assertFalse(run.call_args.kwargs["verbose_output"])

    def test_verbose_flag_enables_live_agent_output(self):
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary)
            (folder / "TASK.md").write_text("Write a paper")
            self.write_config(folder)
            with patch.object(cli, "switch_to_agent_branch"), \
                    patch.object(cli.orchestrator, "main") as run:
                self.assertEqual(cli.main([str(folder), "--verbose"]), 0)
            self.assertTrue(run.call_args.kwargs["verbose_output"])

    def test_email_is_sent_after_successful_loop(self):
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary)
            (folder / "TASK.md").write_text("Write a paper")
            self.write_config(folder)
            with patch.object(cli, "switch_to_agent_branch"), \
                    patch.object(cli.orchestrator, "main") as run, \
                    patch.object(cli, "check_email_delivery"), \
                    patch.object(cli, "send_completion_email") as send:
                self.assertEqual(
                    cli.main([str(folder), "--email=reader@example.com"]), 0,
                )
                run.assert_called_once()
                send.assert_called_once_with("reader@example.com", folder.resolve(), "research")

    def test_failure_email_is_sent_when_loop_fails(self):
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary)
            (folder / "TASK.md").write_text("Write a paper")
            self.write_config(folder)
            with patch.object(cli, "switch_to_agent_branch"), \
                    patch.object(cli.orchestrator, "main", side_effect=RuntimeError("failed")), \
                    patch.object(cli, "check_email_delivery"), \
                    patch.object(cli, "send_completion_email") as complete, \
                    patch.object(cli, "send_failure_email") as failed, \
                    patch("sys.stderr", io.StringIO()):
                self.assertEqual(
                    cli.main([str(folder), "--email=reader@example.com"]), 1,
                )
                complete.assert_not_called()
                failed.assert_called_once_with(
                    "reader@example.com", folder.resolve(), "failed", "research",
                )

    def test_interruption_sends_failure_email(self):
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary)
            (folder / "TASK.md").write_text("Write a paper")
            self.write_config(folder)
            with patch.object(cli, "switch_to_agent_branch"), \
                    patch.object(cli.orchestrator, "main", side_effect=KeyboardInterrupt), \
                    patch.object(cli, "check_email_delivery"), \
                    patch.object(cli, "send_failure_email") as failed, \
                    patch("sys.stderr", io.StringIO()):
                self.assertEqual(
                    cli.main([str(folder), "--email=reader@example.com"]), 130,
                )
            failed.assert_called_once_with(
                "reader@example.com", folder.resolve(), "interrupted by user", "research",
            )

    def test_failure_email_error_does_not_hide_runner_error(self):
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary)
            (folder / "TASK.md").write_text("Write a paper")
            self.write_config(folder)
            stderr = io.StringIO()
            with patch.object(cli, "switch_to_agent_branch"), \
                    patch.object(cli.orchestrator, "main", side_effect=RuntimeError("agent failed")), \
                    patch.object(cli, "check_email_delivery"), \
                    patch.object(cli, "send_failure_email", side_effect=RuntimeError("mail failed")), \
                    patch("sys.stderr", stderr):
                self.assertEqual(
                    cli.main([str(folder), "--email=reader@example.com"]), 1,
                )
            self.assertIn("agent failed", stderr.getvalue())
            self.assertIn("mail failed", stderr.getvalue())

    def test_completion_email_uses_sendmail(self):
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary)
            (folder / "paper.pdf").write_bytes(b"pdf")
            with patch.dict(cli.os.environ, {}, clear=True), \
                    patch.object(cli.shutil, "which", return_value="/usr/sbin/sendmail"), \
                    patch.object(cli.subprocess, "run") as run:
                run.return_value.returncode = 0
                cli.send_completion_email("reader@example.com", folder)

            self.assertEqual(run.call_args.args[0], ["/usr/sbin/sendmail", "-t", "-i"])
            message = run.call_args.kwargs["input"].decode()
            self.assertIn("To: reader@example.com", message)
            self.assertIn("the external reviewer accepted it.", message)
            self.assertIn(str(folder / "paper.pdf"), message)
            parsed = message_from_bytes(run.call_args.kwargs["input"], policy=policy.default)
            attachments = list(parsed.iter_attachments())
            self.assertEqual([part.get_filename() for part in attachments], ["paper.pdf"])
            self.assertEqual(attachments[0].get_content_type(), "application/pdf")
            self.assertEqual(attachments[0].get_payload(decode=True), b"pdf")

    @staticmethod
    def fake_gs(directory, sizes):
        """Install a gs that writes outputs of the given sizes per preset."""
        script = directory / "gs"
        script.write_text(
            "#!/bin/sh\n"
            "for arg; do case $arg in -sOutputFile=*) out=${arg#-sOutputFile=};; "
            "-dPDFSETTINGS=*) preset=${arg#-dPDFSETTINGS=/};; esac; done\n"
            + "".join(
                f'[ "$preset" = {preset} ] && head -c {size} /dev/zero > "$out"\n'
                for preset, size in sizes.items()
            )
            + "exit 0\n"
        )
        script.chmod(0o755)
        return str(script)

    def test_oversized_pdf_is_compressed_with_the_mildest_fitting_preset(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            pdf = root / "paper.pdf"
            pdf.write_bytes(b"x" * 100)
            gs = self.fake_gs(root, {"ebook": 60, "screen": 20})
            with patch.object(cli, "MAX_ATTACHMENT_BYTES", 50), \
                    patch.object(cli.shutil, "which", return_value=gs):
                attachment, note = cli.completion_attachment(pdf, root)
            self.assertEqual(attachment.name, "paper-compressed.pdf")
            self.assertEqual(attachment.stat().st_size, 20)
            self.assertIn("compressed copy", note)
            with patch.object(cli, "MAX_ATTACHMENT_BYTES", 10), \
                    patch.object(cli.shutil, "which", return_value=gs):
                attachment, note = cli.completion_attachment(pdf, root)
            self.assertIsNone(attachment)
            self.assertIn("too large after compression", note)

    def test_compression_problems_are_explained_not_raised(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            pdf = root / "paper.pdf"
            pdf.write_bytes(b"x" * 100)
            failing = root / "gs"
            failing.write_text("#!/bin/sh\necho 'broken pdf' >&2\nexit 1\n")
            failing.chmod(0o755)
            for which, message in ((None, "gs) is not available"), (str(failing), "broken pdf")):
                with self.subTest(which=which), \
                        patch.object(cli, "MAX_ATTACHMENT_BYTES", 50), \
                        patch.object(cli.shutil, "which", return_value=which):
                    attachment, note = cli.completion_attachment(pdf, root)
                self.assertIsNone(attachment)
                self.assertIn(message, note)

    def test_completion_email_skips_oversized_pdf(self):
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary)
            (folder / "paper.pdf").write_bytes(b"large pdf")
            with patch.dict(cli.os.environ, {}, clear=True), \
                    patch.object(cli, "MAX_ATTACHMENT_BYTES", 4), \
                    patch.object(cli, "compress_pdf", return_value=None), \
                    patch.object(cli, "local_mail_transport", return_value=("sendmail", "/usr/sbin/sendmail")), \
                    patch.object(cli.subprocess, "run") as run:
                run.return_value.returncode = 0
                cli.send_completion_email("reader@example.com", folder)
            parsed = message_from_bytes(run.call_args.kwargs["input"], policy=policy.default)
            self.assertEqual(list(parsed.iter_attachments()), [])
            self.assertIn("is not attached", parsed.get_content())

    def test_mail_command_explains_missing_attachment(self):
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary)
            (folder / "paper.pdf").write_bytes(b"pdf")
            with patch.dict(cli.os.environ, {}, clear=True), \
                    patch.object(cli, "local_mail_transport", return_value=("mail", "/usr/bin/mail")), \
                    patch.object(cli.subprocess, "run") as run:
                run.return_value.returncode = 0
                run.return_value.stderr = b""
                cli.send_completion_email("reader@example.com", folder)
            body = run.call_args.kwargs["input"].decode()
            self.assertIn("not attached because mail cannot send attachments", body)
            self.assertNotIn("Content-Type", body)

    def test_failure_email_includes_reason_and_log_path(self):
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary)
            with patch.dict(cli.os.environ, {}, clear=True), \
                    patch.object(cli.shutil, "which", return_value="/usr/sbin/sendmail"), \
                    patch.object(cli.subprocess, "run") as run:
                run.return_value.returncode = 0
                cli.send_failure_email(
                    "reader@example.com", folder, "researcher model at capacity",
                )
            message = message_from_bytes(run.call_args.kwargs["input"])
            body = message.get_payload(decode=True).decode()
            self.assertEqual(message["Subject"], f"agent-run paper stopped: {folder.name}")
            self.assertIn("researcher model at capacity", body)
            self.assertIn(str(folder / ".agent-run" / "agent-run.log"), body)

    def test_sendmail_failure_is_reported(self):
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary)
            with patch.dict(cli.os.environ, {}, clear=True), \
                    patch.object(cli.shutil, "which", return_value="/usr/sbin/sendmail"), \
                    patch.object(cli.subprocess, "run") as run:
                run.return_value.returncode = 75
                run.return_value.stderr = b"delivery unavailable"
                with self.assertRaisesRegex(RuntimeError, "delivery unavailable"):
                    cli.send_completion_email("reader@example.com", folder)

    def test_completion_email_uses_cluster_mail_command(self):
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary)
            (folder / "paper.pdf").write_bytes(b"pdf")

            def which(command):
                return "/usr/bin/mail" if command == "mail" else None

            with patch.dict(cli.os.environ, {}, clear=True), \
                    patch.object(cli.shutil, "which", side_effect=which), \
                    patch.object(cli.Path, "is_file", return_value=False), \
                    patch.object(cli.subprocess, "run") as run:
                run.return_value.returncode = 0
                run.return_value.stderr = b""
                cli.check_email_delivery()
                cli.send_completion_email("reader@example.com", folder)

            self.assertEqual(
                run.call_args.args[0],
                ["/usr/bin/mail", "-s", f"agent-run paper completed: {folder.name}",
                 "reader@example.com"],
            )
            self.assertIn(
                b"the external reviewer accepted it.",
                run.call_args.kwargs["input"],
            )

    def test_standard_sendmail_is_preferred_over_mail_command(self):
        def which(command):
            return "/usr/bin/mail" if command == "mail" else None

        with patch.dict(cli.os.environ, {}, clear=True), \
                patch.object(cli.shutil, "which", side_effect=which), \
                patch.object(cli.Path, "is_file", return_value=True):
            self.assertEqual(
                cli.local_mail_transport(), ("sendmail", "/usr/sbin/sendmail"),
            )

    def test_mail_command_error_on_stderr_is_reported_despite_exit_zero(self):
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary)

            def which(command):
                return "/usr/bin/mail" if command == "mail" else None

            with patch.dict(cli.os.environ, {}, clear=True), \
                    patch.object(cli.shutil, "which", side_effect=which), \
                    patch.object(cli.Path, "is_file", return_value=False), \
                    patch.object(cli.subprocess, "run") as run:
                run.return_value.returncode = 0
                run.return_value.stderr = b"mail: /tmp/mail.Rs: No space left on device"
                with self.assertRaisesRegex(RuntimeError, "No space left on device"):
                    cli.send_completion_email("reader@example.com", folder)

    def test_completion_email_uses_smtp_without_sendmail(self):
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary)
            (folder / "paper.pdf").write_bytes(b"pdf")
            settings = {
                "AGENT_RUN_SMTP_HOST": "smtp.example.com",
                "AGENT_RUN_EMAIL_FROM": "agent@example.com",
                "AGENT_RUN_SMTP_USERNAME": "agent@example.com",
                "AGENT_RUN_SMTP_PASSWORD": "secret",
            }
            with patch.dict(cli.os.environ, settings, clear=True), \
                    patch.object(cli.shutil, "which", return_value=None), \
                    patch.object(cli.smtplib, "SMTP") as smtp_class:
                cli.check_email_delivery()
                cli.send_completion_email("reader@example.com", folder)

            smtp_class.assert_called_once_with("smtp.example.com", 587, timeout=30)
            smtp = smtp_class.return_value.__enter__.return_value
            smtp.starttls.assert_called_once()
            smtp.login.assert_called_once_with("agent@example.com", "secret")
            message = smtp.send_message.call_args.args[0]
            self.assertEqual(message["To"], "reader@example.com")
            self.assertEqual(message["From"], "agent@example.com")

    def test_smtp_configuration_is_checked_before_loop(self):
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary)
            (folder / "TASK.md").write_text("Write a paper")
            self.write_config(folder)
            with patch.dict(cli.os.environ, {"AGENT_RUN_SMTP_HOST": "smtp.example.com"}, clear=True), \
                    patch.object(cli, "switch_to_agent_branch") as switch, \
                    patch.object(cli.orchestrator, "main") as run, \
                    patch("sys.stderr", io.StringIO()):
                self.assertEqual(
                    cli.main([str(folder), "--email=reader@example.com"]), 1,
                )
                switch.assert_not_called()
                run.assert_not_called()

    def test_invalid_email_address_is_rejected(self):
        with self.assertRaises(SystemExit):
            cli.build_parser().parse_args([".", "--email=one@example.com,two@example.com"])

    def test_main_pdf_starts_orchestrator(self):
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary)
            nested = folder / "build" / "output"
            nested.mkdir(parents=True)
            (nested / "main.pdf").write_bytes(b"pdf")
            self.write_config(folder)
            with patch.object(cli, "switch_to_agent_branch") as switch, \
                    patch.object(cli.orchestrator, "main") as run:
                with self.assertRaises(SystemExit):
                    cli.main([str(folder)])
                self.assertEqual(cli.main([str(folder), "--paper=true"]), 0)
                self.assertTrue(run.call_args.kwargs["paper_mode"])
                switch.assert_called_once_with(folder.resolve())
                run.assert_called_once()

    def test_missing_config_is_created_and_standard_settings_are_used(self):
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary)
            (folder / "TASK.md").write_text("Write a paper")
            stdout = io.StringIO()
            with patch("sys.stdout", stdout), \
                    patch("builtins.input", return_value="yes"), \
                    patch.object(cli, "switch_to_agent_branch") as switch, \
                    patch.object(cli.orchestrator, "main") as run:
                self.assertEqual(cli.main([str(folder)]), 0)
                switch.assert_called_once_with(folder.resolve())
                run.assert_called_once()
            self.assertIn("Created", stdout.getvalue())
            self.assertTrue((folder / "agent-run.json").is_file())

    def test_declining_default_config_stops_before_git_changes(self):
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary)
            (folder / "TASK.md").write_text("Write a paper")
            stdout = io.StringIO()
            with patch("sys.stdout", stdout), \
                    patch("builtins.input", return_value="no"), \
                    patch.object(cli, "switch_to_agent_branch") as switch, \
                    patch.object(cli.orchestrator, "main") as run:
                self.assertEqual(cli.main([str(folder)]), 0)
                switch.assert_not_called()
                run.assert_not_called()
            self.assertIn("Stopped", stdout.getvalue())
            self.assertTrue((folder / "agent-run.json").is_file())

    def test_invalid_config_stops_before_git_changes(self):
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary)
            (folder / "TASK.md").write_text("Write a paper")
            (folder / "agent-run.json").write_text("{}")
            stderr = io.StringIO()
            with patch("sys.stderr", stderr), \
                    patch.object(cli, "switch_to_agent_branch") as switch:
                self.assertEqual(cli.main([str(folder)]), 2)
                switch.assert_not_called()
            self.assertIn("Fix", stderr.getvalue())
            self.assertFalse((folder / ".git").exists())

    def test_new_repository_starts_on_agent_branch(self):
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary)
            cli.switch_to_agent_branch(folder)
            branch = subprocess.run(
                ["git", "branch", "--show-current"],
                cwd=folder,
                check=True,
                capture_output=True,
                text=True,
            ).stdout.strip()
            self.assertEqual(branch, "agent")


if __name__ == "__main__":
    unittest.main()
