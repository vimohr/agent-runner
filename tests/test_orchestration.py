import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_runner import cli, orchestrator
from agent_runner.checkpoint import project_checkpoint
from agent_runner.config import AgentCommands
from agent_runner.dashboard import RunDashboard


class ReviewLoopTests(unittest.TestCase):
    def test_task_to_review_through_cli_and_resume(self):
        agent = Path(__file__).resolve().parent / "fixtures/investigation_agent.py"
        identity = {
            "GIT_AUTHOR_NAME": "Test", "GIT_AUTHOR_EMAIL": "test@example.com",
            "GIT_COMMITTER_NAME": "Test", "GIT_COMMITTER_EMAIL": "test@example.com",
        }
        with tempfile.TemporaryDirectory() as temporary, patch.dict(os.environ, identity):
            root = Path(temporary)
            (root / "task.md").write_text("Compare route A and route B.")
            with patch("builtins.input", return_value="no"):
                self.assertEqual(cli.main([temporary]), 0)
            config = root / "agent-run.json"
            settings = json.loads(config.read_text())
            settings["journal"] = "Journal of Testing"
            self.assertIn("monitor", settings)
            for role in ("researcher", "supervisor", "reviewer", "monitor"):
                settings[role] = [sys.executable, str(agent), role]
            config.write_text(json.dumps(settings))

            with patch.dict(os.environ, {"AGENT_RUN_GIST_TOKEN": "test-gist-token"}), \
                    patch("agent_runner.dashboard.publish_gist") as publish:
                self.assertEqual(cli.main([temporary, "--status-gist", "abc123", "--status-log-tail"]), 1)
                failed = json.loads(publish.call_args.args[1])
                self.assertEqual(failed["events"][-1]["status"], "Stopped")
                self.assertIn("[stderr] writer stopped before creating PDF", failed["log_tail"])
                self.assertTrue(failed["log_tail"][-1].startswith("=== exit 1"))
            self.assertFalse((root / "paper.pdf").exists())
            state = root / ".agent-run/workflow.json"
            self.assertEqual(json.loads(state.read_text())["step"], "write")
            stopped = (root / ".agent-run/dashboard.html").read_text()
            self.assertIn('"status": "Stopped"', stopped)
            self.assertEqual(cli.main([temporary, "--paper"]), 1)
            self.assertEqual((root / ".agent-run/dashboard.html").read_text(), stopped)
            with patch.dict(os.environ, {"AGENT_RUN_GIST_TOKEN": "test-gist-token"}), \
                    patch.object(cli.shutil, "which", return_value=None), \
                    patch("agent_runner.dashboard.urlopen") as send:
                self.assertEqual(cli.main([temporary, "--status-gist", "abc123", "--status-log-tail"]), 0)
            first_request = send.call_args_list[0].args[0]
            first_snapshot = json.loads(first_request.data)["files"]["status.json"]["content"]
            self.assertEqual(json.loads(first_snapshot)["log_tail"], [])
            request = send.call_args.args[0]
            self.assertEqual(request.full_url, "https://api.github.com/gists/abc123")
            self.assertEqual(request.get_method(), "PATCH")
            self.assertEqual(request.get_header("Authorization"), "Bearer test-gist-token")
            snapshot = json.loads(request.data)["files"]["status.json"]["content"]
            self.assertEqual(json.loads(snapshot)["project_name"], root.name)
            self.assertEqual(json.loads(snapshot)["events"][-1]["status"], "Accepted")
            summary = json.loads(snapshot)["summary"]
            self.assertEqual((summary["phase"], summary["round"]), ("Manuscript", 3))
            self.assertEqual((summary["verdict"], summary["text"]), ("On target", "Summary 3: on track."))
            history = (root / ".agent-run/monitor.jsonl").read_text().splitlines()
            self.assertEqual([json.loads(line)["round"] for line in history], [1, 2, 3])
            log_lines = (root / ".agent-run/agent-run.log").read_text().splitlines()
            self.assertEqual(json.loads(snapshot)["log_tail"], log_lines[-10:])
            self.assertNotIn("test-gist-token", snapshot)
            self.assertFalse(state.exists())
            self.assertIn('"status": "Accepted"', (root / ".agent-run/dashboard.html").read_text())
            self.assertEqual(list((root / ".agent-run/tmp").iterdir()), [])
            self.assertEqual((root / ".agent-run/turns").read_text().splitlines(), [
                "investigation researcher", "investigation supervisor", "monitor",
                "investigation researcher", "investigation supervisor", "monitor",
                "interrupted writer", "paper researcher", "paper supervisor", "monitor",
                "paper editor", "paper reviewer",
            ])
            tracked = subprocess.check_output(["git", "ls-files"], cwd=root, text=True)
            self.assertEqual(set(tracked.splitlines()), {
                "task.md", "research.md", "plan.md", "counts.csv", "outline.md", "paper.tex", "paper.pdf",
            })
            self.assertEqual((root / "reviewer-feedback.md").read_text(), "STATUS: ACCEPT\n")

    def test_referee_evidence_gap_returns_to_investigation(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "TASK.md").write_text("Investigate the claim in the existing draft.")
            pdf = root / "main.pdf"
            pdf.write_bytes(b"%PDF-1.4\n" + b"x" * 1000)
            commands = AgentCommands(researcher=("author",), supervisor=("supervisor",))
            reports = iter(("WRITE", "READY", "REVISE", "RESEARCH", "WRITE", "READY", "ACCEPT"))
            calls = []

            def fake_run(command, *, label, terminal_label):
                calls.append(label)
                if label == "researcher (investigation)":
                    (root / "research.md").write_text("Evidence for the claim.")
                    if len(calls) > 1:
                        self.assertIn("RESEARCH", (root / "feedback.md").read_text())
                        self.assertIn("REVISE", (root / "reviewer-feedback.md").read_text())
                elif label == "reviewer":
                    self.assertFalse((root / "feedback.md").exists())
                    self.assertFalse((root / "reviewer-feedback.md").exists())
                    (root / "reviewer-feedback.md").write_text(f"STATUS: {next(reports)}")
                elif label.startswith("supervisor"):
                    self.assertFalse((root / "feedback.md").exists())
                    (root / "plan.md").write_text("- [x] Support the claim\n")
                    (root / "feedback.md").write_text(f"STATUS: {next(reports)}")
                return ""

            with patch.object(orchestrator, "run", side_effect=fake_run), \
                    patch.object(orchestrator, "commit_researcher_changes"):
                orchestrator.main(root, commands)
            self.assertEqual(calls, [
                "researcher (investigation)", "supervisor (investigation)",
                "researcher", "supervisor", "researcher (editing)", "reviewer",
                "researcher", "supervisor",
                "researcher (investigation)", "supervisor (investigation)",
                "researcher", "supervisor", "researcher (editing)", "reviewer",
            ])

    def test_missing_evidence_or_invalid_approval_keeps_the_pending_turn(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "TASK.md").write_text("Study the question.")
            commands = AgentCommands(researcher=("author",), supervisor=("supervisor",))
            state = root / ".agent-run/workflow.json"
            with patch.object(orchestrator, "run", return_value=""):
                with self.assertRaisesRegex(RuntimeError, "research.md"):
                    orchestrator.main(root, commands)
            self.assertEqual(json.loads(state.read_text())["step"], "investigate")
            (root / "research.md").write_text("A preliminary result.")

            def stale_approval(*args, **kwargs):
                (root / "feedback.md").write_text("STATUS: READY")

            with patch.object(orchestrator, "run", side_effect=stale_approval), \
                    patch.object(orchestrator, "commit_researcher_changes"):
                with self.assertRaisesRegex(RuntimeError, "STATUS: WRITE"):
                    orchestrator.main(root, commands)
            self.assertEqual(json.loads(state.read_text())["step"], "assess")
            with project_checkpoint(root), self.assertRaisesRegex(RuntimeError, "active"):
                orchestrator.main(root, commands)

    def test_referee_revisions_return_to_researcher_and_supervisor(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "TASK.md").write_text("Polish the manuscript")
            (root / "paper.pdf").write_bytes(b"%PDF-1.4\n" + b"x" * 1000)
            commands = AgentCommands(
                researcher=("author",), supervisor=("supervisor",),
                reviewer=("referee",),
                journal="Physical Review Letters",
                researcher_prompt=(
                    "Write {{pdf_path}}.\n"
                    "Do a thorough literature analysis for context when appropriate."
                ),
                supervisor_prompt="Review {{pdf_path}}.",
            )
            supervisor_decisions = iter(("REVISE", "READY", "READY", "READY"))
            reviewer_decisions = iter(("REJECT", "REVISE", "ACCEPT"))
            calls = []

            def fake_run(command, *, label, terminal_label):
                role, prompt = command[0], command[-1]
                calls.append((role, prompt))
                self.assertIn("iteration", terminal_label)
                self.assertNotIn("iteration", label)
                self.assertTrue(prompt.startswith(
                    "IMPORTANT — Target journal: Physical Review Letters."
                ))
                self.assertIn("Before starting, consult", prompt)
                self.assertIn("conduct your own thorough literature search", prompt)
                self.assertNotIn("literature analysis for context when appropriate", prompt)
                if role == "supervisor":
                    self.assertNotIn("STATUS: RESEARCH", prompt)
                    self.assertFalse((root / "feedback.md").exists())
                    if (root / "reviewer-feedback.md").exists():
                        self.assertIn("why an earlier draft", prompt)
                    (root / "feedback.md").write_text(
                        f"# Supervisor Review\nSTATUS: {next(supervisor_decisions)}\n"
                    )
                elif role == "referee":
                    self.assertFalse((root / "reviewer-feedback.md").exists())
                    self.assertFalse((root / "feedback.md").exists())
                    (root / "reviewer-feedback.md").write_text(
                        f"# Referee Report\nSTATUS: {next(reviewer_decisions)}\n"
                    )
                return ""

            with patch.object(orchestrator, "run", side_effect=fake_run), \
                    patch.object(orchestrator, "commit_researcher_changes"):
                orchestrator.main(root, commands, paper_mode=True)

            self.assertEqual(
                [role for role, _ in calls],
                ["author", "supervisor", "author", "supervisor", "author", "referee",
                 "author", "supervisor", "author", "referee", "author", "supervisor",
                 "author", "referee"],
            )
            self.assertIn("Make one editing pass", calls[4][1])
            self.assertNotIn("Make one editing pass", calls[2][1])
            self.assertIn("reviewer-feedback.md", calls[6][1])
            self.assertIn("reviewer-feedback.md", calls[7][1])
            self.assertIn("Supervisor feedback takes priority", calls[6][1])
            self.assertEqual(
                (root / "reviewer-feedback.md").read_text().splitlines()[-1],
                "STATUS: ACCEPT",
            )

    def test_gist_contains_only_progress_and_heartbeat_is_throttled(self):
        with tempfile.TemporaryDirectory() as temporary:
            project = Path(temporary) / "Study A & B"
            folder = project / ".agent-run"
            folder.mkdir(parents=True)
            dashboard = RunDashboard(folder, "paper", "abc123")
            with patch.dict(os.environ, {"AGENT_RUN_GIST_TOKEN": ""}), \
                    patch("agent_runner.dashboard.subprocess.run") as gh:
                dashboard.record_log("private log output")
                dashboard.update("write", 4, "Running")
                dashboard.heartbeat()
                self.assertEqual(gh.call_count, 1)
                command = gh.call_args.args[0]
                self.assertIn("gists/abc123", command)
                payload = json.loads(gh.call_args.kwargs["input"])
                snapshot = json.loads(payload["files"]["status.json"]["content"])
                self.assertEqual(set(snapshot), {"project_name", "mode", "events", "updated", "heartbeat_seconds"})
                self.assertEqual(snapshot["project_name"], project.name)
                self.assertNotIn(str(project.parent), payload["files"]["status.json"]["content"])
                event, = snapshot["events"]
                self.assertEqual(set(event), {"phase", "agent", "round", "time", "status"})
                self.assertEqual(event["agent"], "Researcher")
                self.assertEqual(snapshot["mode"], "paper")
                gh.side_effect = subprocess.TimeoutExpired(command, 10)
                dashboard.update("review", 5, "Accepted")
            self.assertIn('"status": "Accepted"', dashboard.path.read_text())

    def test_log_excerpt_is_bounded_and_safe_to_embed(self):
        with tempfile.TemporaryDirectory() as temporary:
            dashboard = RunDashboard(Path(temporary), "paper", "abc123", status_log_tail=True)
            with patch("agent_runner.dashboard.publish_gist") as publish:
                dashboard.update("write", 1, "Running")
                for index in range(12):
                    dashboard.record_log(f"[stdout] line {index}\n")
                dashboard.record_log("[stderr] " + "x" * 10_000 + "</script>\n")
                with patch("agent_runner.dashboard.time.monotonic", return_value=dashboard.last_publish + 300):
                    dashboard.heartbeat()
                remote_tail = json.loads(publish.call_args.args[1])["log_tail"]
                self.assertEqual(len(remote_tail), 10)
                self.assertEqual(remote_tail[0], "[stdout] line 3")
                self.assertEqual(len(remote_tail[-1]), 1000)
                self.assertTrue(remote_tail[-1].endswith("</script>"))
                embedded = dashboard.path.read_text().split('id="snapshot">', 1)[1].split("</script>", 1)[0]
                self.assertEqual(json.loads(embedded)["log_tail"], remote_tail)

    def test_researcher_reads_both_reports_with_supervisor_priority(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "feedback.md").write_text("Supervisor requests A")
            (root / "reviewer-feedback.md").write_text("Referee requests B")
            commands = AgentCommands(
                researcher=("author",), supervisor=("supervisor",),
                reviewer=("referee",),
            )
            with patch.object(orchestrator, "ROOT", root), \
                    patch.object(orchestrator, "PAPER", root / "paper.pdf"), \
                    patch.object(orchestrator, "FEEDBACK", root / "feedback.md"), \
                    patch.object(orchestrator, "REVIEWER_FEEDBACK", root / "reviewer-feedback.md"), \
                    patch.object(orchestrator, "COMMANDS", commands), \
                    patch.object(orchestrator, "run", return_value="") as run:
                orchestrator.run_researcher(2)
            prompt = run.call_args.args[0][-1]
            self.assertIn("Read feedback.md carefully", prompt)
            self.assertIn("Read reviewer-feedback.md carefully", prompt)
            self.assertIn("Supervisor feedback takes priority", prompt)

    def test_decision_must_be_unique_final_status(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "reviewer-feedback.md"
            path.write_text("STATUS: REVISE\nSTATUS: ACCEPT\n")
            with self.assertRaisesRegex(RuntimeError, "exactly one STATUS"):
                orchestrator.validate_decision(path, "Reviewer", {"ACCEPT", "REVISE"})
            path.write_text("STATUS: ACCEPT\nMore comments\n")
            with self.assertRaisesRegex(RuntimeError, "must end"):
                orchestrator.validate_decision(path, "Reviewer", {"ACCEPT", "REVISE"})

    def test_status_given_only_in_final_message_is_recovered(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "feedback.md"
            path.write_text("# Assessment\nNext is A3.\n")
            with patch("sys.stderr", new_callable=io.StringIO) as stderr:
                decision = orchestrator.validate_decision(
                    path, "Supervisor", {"CONTINUE", "WRITE"}, "Next is A3.\n\nSTATUS: CONTINUE\n",
                )
            self.assertEqual(decision, "CONTINUE")
            self.assertTrue(path.read_text().endswith("Next is A3.\n\n\nSTATUS: CONTINUE\n"))
            self.assertIn("final message", stderr.getvalue())

    def test_status_followed_by_text_is_moved_to_the_end_when_the_reply_agrees(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "feedback.md"
            path.write_text("# Assessment\nNext is B4.\n\nSTATUS: CONTINUE\n\nSources:\n- arXiv:2306.15630\n")
            with patch("sys.stderr", new_callable=io.StringIO) as stderr:
                decision = orchestrator.validate_decision(
                    path, "Supervisor", {"CONTINUE", "WRITE"}, "Sources: ...\n\nSTATUS: CONTINUE\n",
                )
            self.assertEqual(decision, "CONTINUE")
            self.assertEqual(
                path.read_text(),
                "# Assessment\nNext is B4.\n\n\nSources:\n- arXiv:2306.15630\n\nSTATUS: CONTINUE\n",
            )
            self.assertIn("moved the decision to the end", stderr.getvalue())

    def test_text_on_the_status_line_stays_and_the_decision_moves_to_the_end(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "feedback.md"
            path.write_text(
                "Budget: 22 of 48 h.\n\nSTATUS: CONTINUE. Next plan item: \"B4\".\n\n"
                "Sources:\n- arXiv:2501.16137\n"
            )
            with patch("sys.stderr", new_callable=io.StringIO):
                decision = orchestrator.validate_decision(
                    path, "Supervisor", {"CONTINUE", "WRITE"}, "Next is B4.\n\nSTATUS: CONTINUE\n",
                )
            self.assertEqual(decision, "CONTINUE")
            self.assertEqual(
                path.read_text(),
                "Budget: 22 of 48 h.\n\nNext plan item: \"B4\".\n\nSources:\n- arXiv:2501.16137\n"
                "\nSTATUS: CONTINUE\n",
            )

    def test_status_is_not_recovered_when_invalid_or_already_present(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "feedback.md"
            statuses = {"CONTINUE", "WRITE"}
            for text, output in [
                ("Report\n", "STATUS: READY\n"),
                ("Report\n", "STATUS: CONTINUE\nmore text\n"),
                ("STATUS: WRITE\nMore\n", "STATUS: CONTINUE\n"),
                ("STATUS: CONTINUE\nSTATUS: WRITE B4\nMore\n", "STATUS: CONTINUE\n"),
                ("STATUS: CONTINUED to B4\nMore\n", "STATUS: CONTINUE\n"),
                ("STATUS: CONTINUE\nMore\n", None),
            ]:
                path.write_text(text)
                with self.assertRaisesRegex(RuntimeError, "must end"):
                    orchestrator.validate_decision(path, "Supervisor", statuses, output)
                self.assertEqual(path.read_text(), text)


class ResearchBudgetTests(unittest.TestCase):
    """Scripted agents: each supervisor or referee turn pops its next decision."""

    def run_project(self, decisions, *, plans=(), paper_mode=False, **budgets):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        root = self.root = Path(self.temporary.name)
        (root / "TASK.md").write_text("Map the phase diagram.")
        if paper_mode:
            (root / "paper.pdf").write_bytes(b"%PDF-1.4\n" + b"x" * 1000)
        commands = AgentCommands(researcher=("author",), supervisor=("supervisor",),
                                 reviewer=("referee",), **budgets)
        decisions, plans = iter(decisions), iter(plans)
        self.calls, self.prompts, self.feedback_seen = [], {}, []

        def fake_run(command, *, label, terminal_label):
            self.calls.append(label)
            self.prompts.setdefault(label, command[-1])
            if label == "researcher (investigation)":
                feedback = root / "feedback.md"
                self.feedback_seen.append(feedback.read_text() if feedback.exists() else "")
                (root / "research.md").write_text("Findings.")
            elif label.startswith("researcher"):
                (root / "paper.pdf").write_bytes(b"%PDF-1.4\n" + b"x" * 1000)
            else:
                if label == "supervisor (investigation)":
                    (root / "plan.md").write_text(next(plans))
                report = "reviewer-feedback.md" if label == "reviewer" else "feedback.md"
                (root / report).write_text(f"STATUS: {next(decisions)}\n")
            return ""

        with patch.object(orchestrator, "run", side_effect=fake_run), \
                patch.object(orchestrator, "commit_researcher_changes"):
            orchestrator.main(root, commands, paper_mode=paper_mode)

    def test_write_waits_until_every_plan_item_is_settled(self):
        self.run_project(
            ["WRITE", "WRITE", "READY", "ACCEPT"],
            plans=["- [x] Benchmarks\n- [ ] Production scan\n",
                   "- [x] Benchmarks\n- [~] Production scan: needs 10 GPUs\n"],
        )
        self.assertEqual(self.calls, [
            "researcher (investigation)", "supervisor (investigation)",
            "researcher (investigation)", "supervisor (investigation)",
            "researcher", "supervisor", "researcher (editing)", "reviewer",
        ])
        prompt = self.prompts["supervisor (investigation)"]
        self.assertIn("You own plan.md", prompt)
        self.assertLess(prompt.index("You own plan.md"), prompt.index("You are the SUPERVISOR"))
        self.assertIn("There is no deadline", self.prompts["researcher (investigation)"])

    def test_runner_note_explains_a_refused_write(self):
        self.run_project(
            ["WRITE", "WRITE", "READY", "ACCEPT"],
            plans=["- [x] Benchmarks\n- [ ] Production scan\n", "- [x] Production scan\n"],
        )
        refused = self.feedback_seen[1]
        self.assertTrue(refused.startswith("STATUS: WRITE"))
        self.assertIn("plan.md still has open items: Production scan", refused)
        self.assertIn("Research continues", refused)

    def test_research_budget_moves_to_writing(self):
        self.run_project(["CONTINUE", "CONTINUE", "READY", "ACCEPT"],
                         plans=["- [ ] Scan\n"] * 2, max_research_rounds=2)
        self.assertEqual(self.calls.count("researcher (investigation)"), 2)
        self.assertEqual(self.calls[-4:], ["researcher", "supervisor", "researcher (editing)", "reviewer"])

    def test_research_request_after_budget_becomes_a_revision(self):
        self.run_project(["WRITE", "RESEARCH", "READY", "ACCEPT"],
                         plans=["- [x] Scan\n"], max_research_rounds=1)
        self.assertEqual(self.calls.count("researcher (investigation)"), 1)

    def test_endless_revisions_go_to_the_referee(self):
        self.run_project(["REVISE", "REVISE", "ACCEPT"], paper_mode=True, max_revision_rounds=2)
        self.assertEqual(self.calls, ["researcher", "supervisor", "researcher", "supervisor",
                                      "researcher (editing)", "reviewer"])
        self.assertIn("After 2 consecutive REVISE", self.prompts["supervisor"])
        self.assertIn("supplied by the human authors", self.prompts["supervisor"])
        self.assertIn("supplied by the human authors", self.prompts["reviewer"])

    def test_review_budget_stops_the_run_and_keeps_counters(self):
        with self.assertRaisesRegex(RuntimeError, "did not accept the paper after 2 reviews"):
            self.run_project(["READY", "REJECT", "READY", "REVISE"], paper_mode=True, max_reviews=2)
        state = json.loads((self.root / ".agent-run/workflow.json").read_text())
        self.assertEqual(state["step"], "review")
        self.assertEqual(state["reviews"], 1)

    def test_missing_outline_is_reported_and_editing_precedes_review(self):
        with patch("sys.stderr", new_callable=io.StringIO) as stderr:
            self.run_project(["READY", "ACCEPT"], paper_mode=True)
        self.assertIn("did not create outline.md", stderr.getvalue())
        self.assertEqual(self.calls, ["researcher", "supervisor", "researcher (editing)", "reviewer"])
        editing = self.prompts["researcher (editing)"]
        self.assertLess(editing.index("Make one editing pass"), editing.index("Write for a physicist"))
        self.assertIn("Before drafting, write outline.md", self.prompts["researcher"])
        self.assertIn("Request cuts as readily as additions", self.prompts["supervisor"])
        self.assertIn("Requests to shorten", self.prompts["reviewer"])

    def test_resume_at_the_editing_step(self):
        from agent_runner.checkpoint import load_checkpoint
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "workflow.json"
            path.write_text(json.dumps({"step": "edit", "pdf": "paper.pdf", "mode": "paper"}))
            self.assertEqual(load_checkpoint(path, "paper", "paper")[0], "edit")

    def test_old_checkpoints_resume_with_empty_counters(self):
        from agent_runner.checkpoint import load_checkpoint, save_checkpoint
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "workflow.json"
            path.write_text(json.dumps({"step": "write", "pdf": "paper.pdf", "mode": "research", "iteration": 93}))
            self.assertEqual(load_checkpoint(path, "research", "research")[3],
                             {"research_rounds": 0, "revisions": 0, "reviews": 0})
            save_checkpoint(path, "write", Path("paper.pdf"), "research", 94, {"research_rounds": 3, "revisions": 1, "reviews": 0})
            self.assertEqual(load_checkpoint(path, "research", "research")[3]["research_rounds"], 3)
            path.write_text(json.dumps({"step": "write", "pdf": "paper.pdf", "mode": "research", "reviews": -1}))
            with self.assertRaisesRegex(RuntimeError, "phase counter"):
                load_checkpoint(path, "research", "research")


def embedded_snapshot(dashboard_path):
    return json.loads(dashboard_path.read_text().split('id="snapshot">', 1)[1].split("</script>", 1)[0])


class MonitorTests(unittest.TestCase):
    def test_monitor_summarizes_each_round_and_its_failures_do_not_stop_the_run(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "TASK.md").write_text("Map the phase diagram.")
            commands = AgentCommands(researcher=("author",), supervisor=("supervisor",),
                                     reviewer=("referee",), monitor=("observer", "--fast"))
            decisions = iter(("CONTINUE", "WRITE", "READY", "ACCEPT"))
            monitor_replies = iter(("file", "fail", "stdout"))
            calls, monitor_prompts = [], []

            def fake_run(command, *, label, terminal_label, timeout=None):
                calls.append(label)
                if label == "monitor":
                    self.assertEqual(command[:2], ["observer", "--fast"])
                    self.assertEqual(timeout, orchestrator.MONITOR_TIMEOUT_SECONDS)
                    monitor_prompts.append(command[-1])
                    reply = next(monitor_replies)
                    if reply == "fail":
                        raise RuntimeError("monitor failed with exit code 1")
                    if reply == "file":
                        (root / ".agent-run/monitor.md").write_text(
                            "Benchmarks first, as planned.\nVERDICT: DRIFTING\n"
                        )
                        return "ignored final message"
                    return "Paper drafted.\nVERDICT: off target.\n"
                self.assertIsNone(timeout)
                if label == "researcher (investigation)":
                    (root / "research.md").write_text("Findings.")
                elif label.startswith("researcher"):
                    (root / "paper.pdf").write_bytes(b"%PDF-1.4\n" + b"x" * 1000)
                else:
                    if label == "supervisor (investigation)":
                        (root / "plan.md").write_text("- [x] Scan\n")
                    report = "reviewer-feedback.md" if label == "reviewer" else "feedback.md"
                    (root / report).write_text(f"STATUS: {next(decisions)}\n")
                return ""

            with patch.object(orchestrator, "run", side_effect=fake_run), \
                    patch.object(orchestrator, "commit_researcher_changes"), \
                    patch("sys.stderr", new_callable=io.StringIO) as stderr:
                orchestrator.main(root, commands)

            self.assertEqual(calls, [
                "researcher (investigation)", "supervisor (investigation)", "monitor",
                "researcher (investigation)", "supervisor (investigation)", "monitor",
                "researcher", "supervisor", "monitor", "researcher (editing)", "reviewer",
            ])
            first, second, third = monitor_prompts
            self.assertNotIn("literature search", first)
            self.assertIn("Read TASK.md. It is the brief the run must follow.", first)
            self.assertIn("Give your report as your final message", first)
            self.assertIn("also save the same report to .agent-run/monitor.md. "
                          "Do not mention whether you could save it.", first)
            self.assertNotIn("Your report after", first)
            self.assertIn(
                "Your report after investigation round 1 was:\nBenchmarks first, as planned.\n"
                "VERDICT: DRIFTING", second,
            )
            self.assertIn("Your report after investigation round 1", third)
            self.assertIn("no monitor summary for this round: monitor failed", stderr.getvalue())
            history = [
                json.loads(line)
                for line in (root / ".agent-run/monitor.jsonl").read_text().splitlines()
            ]
            self.assertEqual(
                [(entry["phase"], entry["round"], entry["verdict"], entry["text"]) for entry in history],
                [("Investigation", 1, "Drifting", "Benchmarks first, as planned."),
                 ("Manuscript", 3, "Off target", "Paper drafted.")],
            )
            snapshot = embedded_snapshot(root / ".agent-run/dashboard.html")
            self.assertEqual(snapshot["summary"], history[-1])
            self.assertEqual(
                [(event["agent"], event["round"]) for event in snapshot["events"] if event["agent"] == "Monitor"],
                [("Monitor", 1), ("Monitor", 2), ("Monitor", 3)],
            )

    def test_no_monitor_configured_runs_no_extra_turn(self):
        with tempfile.TemporaryDirectory() as temporary, \
                patch.object(orchestrator, "COMMANDS", AgentCommands(researcher=("a",), supervisor=("s",))), \
                patch.object(orchestrator, "run") as run:
            orchestrator.report_round("assess", 1)
        run.assert_not_called()

    def test_report_text_and_verdict_are_separated(self):
        parse = orchestrator.parse_monitor_report
        self.assertEqual(parse("All good.\n\n**VERDICT: ON TARGET**\n"), ("All good.", "On target"))
        self.assertEqual(parse("Fine.\n`verdict: drifting`"), ("Fine.", "Drifting"))
        self.assertEqual(parse("No verdict given.\n"), ("No verdict given.", None))
        self.assertEqual(parse("VERDICT: SOMEWHAT\n"), ("VERDICT: SOMEWHAT", None))
        text, verdict = parse("x" * 5000 + "\nVERDICT: OFF TARGET")
        self.assertEqual((len(text), text[-1], verdict), (orchestrator.MONITOR_TEXT_CHARS, "…", "Off target"))

    def test_dashboard_keeps_the_latest_summary_across_restarts(self):
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary)
            entries = [{"phase": "Investigation", "round": n, "verdict": "On target", "text": f"Round {n}."}
                       for n in (4, 5)]
            (folder / "monitor.jsonl").write_text(
                "".join(json.dumps(entry) + "\n" for entry in entries) + '{"phase": "Inv'
            )
            summary = orchestrator.latest_monitor_summary(folder)
            self.assertEqual(summary, entries[-1])
            self.assertIsNone(orchestrator.latest_monitor_summary(folder / "missing"))
            dashboard = RunDashboard(folder, "research", "abc123", summary=summary)
            with patch("agent_runner.dashboard.publish_gist") as publish:
                dashboard.update("investigate", 6, "Running")
            self.assertEqual(json.loads(publish.call_args.args[1])["summary"], entries[-1])
            self.assertEqual(embedded_snapshot(dashboard.path)["summary"], entries[-1])

    def test_call_timeout_tightens_the_run_timeout(self):
        with tempfile.TemporaryDirectory() as temporary, \
                patch.object(orchestrator, "ROOT", Path(temporary)), \
                patch.object(orchestrator, "AGENT_TIMEOUT_SECONDS", 3600.0), \
                patch("sys.stdout", new_callable=io.StringIO), \
                patch("sys.stderr", new_callable=io.StringIO):
            with self.assertRaisesRegex(RuntimeError, "monitor exceeded the 0.3s timeout"):
                orchestrator.run(
                    [sys.executable, "-c", "import time; time.sleep(30)"],
                    label="monitor", timeout=0.3,
                )


class ConclusionTests(unittest.TestCase):
    def run_project(self, root, decisions, *, plans=None, paper_mode=False):
        """Run the workflow with scripted supervisor decisions and plan states."""
        (root / "TASK.md").write_text("Test whether transport helps.")
        commands = AgentCommands(researcher=("author",), supervisor=("supervisor",),
                                 reviewer=("referee",))
        decisions, plans = iter(decisions), iter(plans or [])
        prompts, self.feedback_seen = [], []

        def fake_run(command, *, label, terminal_label, timeout=None):
            prompts.append((label, command[-1]))
            if label.startswith("researcher") and (root / "feedback.md").exists():
                self.feedback_seen.append((root / "feedback.md").read_text())
            if label == "researcher (investigation)":
                (root / "research.md").write_text("Findings.\n\n## Contribution\nNone.\n")
            elif label.startswith("researcher"):
                (root / "paper.pdf").write_bytes(b"%PDF-1.4\n" + b"x" * 1000)
            else:
                if label == "supervisor (investigation)":
                    (root / "plan.md").write_text(next(plans, "- [x] Benchmark\n"))
                report = "reviewer-feedback.md" if label == "reviewer" else "feedback.md"
                (root / report).write_text(
                    "Transport matches a wide random walk at equal cost.\n\n"
                    f"STATUS: {next(decisions)}\n"
                )
            return ""

        with patch.object(orchestrator, "run", side_effect=fake_run), \
                patch.object(orchestrator, "commit_researcher_changes") as commit, \
                patch("sys.stdout", new_callable=io.StringIO):
            outcome = orchestrator.main(root, commands, paper_mode=paper_mode)
        return outcome, prompts, commit

    def test_supervisor_ends_the_project_without_a_paper(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            outcome, prompts, commit = self.run_project(root, ["STOP"])
            self.assertEqual(outcome, "concluded")
            self.assertEqual([label for label, _ in prompts],
                             ["researcher (investigation)", "supervisor (investigation)"])
            conclusion = (root / "conclusion.md").read_text()
            self.assertTrue(conclusion.startswith("# Conclusion\n"))
            self.assertIn("Transport matches a wide random walk", conclusion)
            self.assertNotIn("STATUS", conclusion)
            commit.assert_called_with(1, message="Supervisor: conclude without a paper")
            self.assertFalse((root / ".agent-run/workflow.json").exists())
            snapshot = embedded_snapshot(root / ".agent-run/dashboard.html")
            self.assertEqual(snapshot["events"][-1]["status"], "Concluded")
            researcher, supervisor = (prompt for _, prompt in prompts)
            self.assertIn("section titled Contribution in research.md", researcher)
            self.assertIn("end the project with STATUS: STOP instead of WRITE", supervisor)
            self.assertIn("does not justify a paper", supervisor)

    def test_stop_with_open_plan_items_continues_the_research(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            outcome, prompts, _ = self.run_project(
                root, ["STOP", "STOP"], plans=["- [x] Benchmark\n- [ ] Scale up\n"],
            )
            self.assertEqual(outcome, "concluded")
            self.assertEqual(
                [label for label, _ in prompts].count("researcher (investigation)"), 2,
            )
            self.assertIn("STOP was not accepted because plan.md still has open items: Scale up",
                          self.feedback_seen[0])

    def test_manuscript_supervisor_can_stop_in_research_mode_only(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            outcome, prompts, _ = self.run_project(root, ["WRITE", "STOP"])
            self.assertEqual(outcome, "concluded")
            self.assertEqual(prompts[-1][0], "supervisor")
            self.assertIn("end the project with STATUS: STOP instead of sending", prompts[-1][1])
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            with self.assertRaisesRegex(RuntimeError, "STATUS: READY, STATUS: REVISE$"):
                self.run_project(root, ["STOP"], paper_mode=True)


class BackgroundJobTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        patcher = patch.object(orchestrator, "ROOT", self.root)
        patcher.start()
        self.addCleanup(patcher.stop)

    def write_jobs(self, jobs):
        (self.root / "jobs.json").write_text(json.dumps(jobs))

    def test_only_running_jobs_marked_wait_are_pending(self):
        self.write_jobs([
            {"pid": 101, "description": "scan L=8"},
            {"pid": 102, "description": "side job", "wait": False},
            {"pid": 103, "description": "finished"},
            {"pid": "104"}, "junk",
        ])
        with patch.object(orchestrator, "_job_alive", side_effect=lambda pid: pid != 103):
            self.assertEqual([job["pid"] for job in orchestrator.pending_jobs()], [101])

    def test_reused_pid_is_not_pending(self):
        self.write_jobs([{"pid": os.getpid(), "description": "scan L=8"}])
        recorded_at = (self.root / "jobs.json").stat().st_mtime
        for started, pending in [(recorded_at - 5, True), (None, True),
                                 (recorded_at + 3600, False)]:
            with self.subTest(started=started), \
                    patch.object(orchestrator, "_process_start_time", return_value=started):
                self.assertEqual(bool(orchestrator.pending_jobs()), pending)

    def test_process_of_another_user_is_not_a_job(self):
        self.assertTrue(orchestrator._job_alive(os.getpid()))
        with patch.object(orchestrator.os, "kill", side_effect=PermissionError):
            self.assertFalse(orchestrator._job_alive(4242))
        with patch.object(orchestrator.os, "kill", side_effect=ProcessLookupError):
            self.assertFalse(orchestrator._job_alive(4242))

    def test_process_start_time_is_read_from_proc(self):
        proc = self.root / "proc"
        (proc / "4242").mkdir(parents=True)
        (proc / "stat").write_text("cpu  1 2 3\nbtime 1765000000\nprocesses 9\n")
        fields = ["S", *["0"] * 18, "123456", *["0"] * 30]
        (proc / "4242" / "stat").write_text("4242 (python -Bu (x) y) " + " ".join(fields) + "\n")
        self.assertAlmostEqual(
            orchestrator._process_start_time(4242, proc),
            1765000000 + 123456 / os.sysconf("SC_CLK_TCK"),
        )
        self.assertIsNone(orchestrator._process_start_time(4243, proc))
        self.assertIsNone(orchestrator._process_start_time(4242, self.root / "missing"))

    def test_malformed_jobs_file_is_reported_not_fatal(self):
        (self.root / "jobs.json").write_text("{not json")
        with patch("sys.stderr", new_callable=io.StringIO) as stderr:
            self.assertEqual(orchestrator.pending_jobs(), [])
        self.assertIn("unreadable jobs.json", stderr.getvalue())

    def test_researcher_turn_waits_for_jobs(self):
        self.write_jobs([{"pid": 101, "description": "scan L=8"}])
        alive = iter([True, True, True, False])
        dashboard = RunDashboard(self.root, "research", None)
        with patch.object(orchestrator, "_job_alive", side_effect=lambda pid: next(alive)), \
                patch.object(orchestrator.time, "sleep") as sleep, \
                patch.object(orchestrator, "DASHBOARD", dashboard), \
                patch("sys.stdout", new_callable=io.StringIO) as stdout:
            orchestrator.wait_for_jobs("investigate", 4)
        self.assertEqual(sleep.call_count, 3)
        self.assertIn("Waiting for 1 background job(s): scan L=8", stdout.getvalue())
        self.assertEqual([event["status"] for event in dashboard.events], ["Waiting for jobs", "Running"])

    def test_wait_is_bounded(self):
        self.write_jobs([{"pid": 101}])
        clock = iter([0.0, orchestrator.MAX_JOB_WAIT_SECONDS, orchestrator.MAX_JOB_WAIT_SECONDS])
        with patch.object(orchestrator, "_job_alive", return_value=True), \
                patch.object(orchestrator.time, "monotonic", side_effect=lambda: next(clock)), \
                patch.object(orchestrator.time, "sleep") as sleep, \
                patch("sys.stdout", new_callable=io.StringIO), \
                patch("sys.stderr", new_callable=io.StringIO) as stderr:
            orchestrator.wait_for_jobs("investigate", 4)
        sleep.assert_not_called()
        self.assertIn("continuing without them", stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
