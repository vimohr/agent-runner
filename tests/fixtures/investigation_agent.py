"""Local subprocess stand-in for the research-to-paper CLI integration test."""

from pathlib import Path
import os
import sys


role, prompt = sys.argv[1:]
assert "AGENT_RUN_GIST_TOKEN" not in os.environ
assert "under $TMPDIR, not /tmp" in prompt
scratch = Path(os.environ["TMPDIR"])
assert scratch.is_dir() and scratch.parent == Path(".agent-run/tmp").resolve()
(scratch / "intermediate.dat").write_text("scratch")
log = Path(".agent-run/turns")
history = log.read_text().splitlines() if log.exists() else []

if role == "monitor":
    assert "literature search" not in prompt
    assert "You are the MONITOR" in prompt
    assert any(f"Read {name}. It is the brief" in prompt for name in ("task.md", "TASK.md"))
    assert "VERDICT: ON TARGET, VERDICT: DRIFTING or VERDICT: OFF TARGET" in prompt
    reports = history.count("monitor")
    assert ("Your report after" in prompt) == (reports > 0)
    Path(".agent-run/monitor.md").write_text(f"Summary {reports + 1}: on track.\n\n**VERDICT: ON TARGET**\n")
    with log.open("a") as stream:
        stream.write("monitor\n")
    sys.exit(0)

assert "On every turn, conduct your own thorough literature search" in prompt
feedback = Path("feedback.md")
record = Path("research.md")
pdf = Path("paper.pdf")
investigating = "You are the RESEARCHER investigating" in prompt or (
    "You are the SUPERVISOR assessing the investigation" in prompt
)
if role != "reviewer":
    assert any(f"Read {name}" in prompt and Path(name).is_file() for name in ("task.md", "TASK.md"))
if investigating:
    assert not pdf.exists()
    assert "Target journal" not in prompt
    if role == "researcher":
        assert "There is no deadline" in prompt
        if record.exists():
            assert "Check route B" in feedback.read_text()
            record.write_text("Routes A and B checked. See counts.csv.\n")
            Path("counts.csv").write_text("route,count\nA,20\nB,32\n")
        else:
            record.write_text("Route A checked. Route B outstanding.\n")
    elif role == "supervisor":
        assert not feedback.exists()
        assert "You own plan.md" in prompt
        if "Route B outstanding" in record.read_text():
            Path("plan.md").write_text("- [x] Check route A\n- [ ] Check route B\n")
            feedback.write_text("Check route B.\nSTATUS: CONTINUE\n")
        else:
            Path("plan.md").write_text("- [x] Check route A\n- [x] Check route B\n")
            feedback.write_text("Both routes checked.\nSTATUS: WRITE\n")
    turn = "investigation " + role
else:
    assert "Target journal: Journal of Testing" in prompt
    assert "supplied by the human authors at submission" in prompt
    if role == "researcher" and "Make one editing pass" in prompt:
        assert "STATUS: READY" in feedback.read_text()
        assert "Write for a physicist outside the subfield" in prompt
        Path("paper.tex").write_text("Both routes were checked, edited.")
        pdf.write_bytes(b"%PDF-1.4\n" + b"y" * 1000)
        role = "editor"
    elif role == "researcher":
        assert "STATUS: WRITE" in feedback.read_text()
        assert "Before drafting, write outline.md" in prompt
        assert "research.md" in prompt
        assert "Routes A and B checked" in record.read_text()
        if "interrupted writer" not in history:
            with log.open("a") as stream:
                stream.write("interrupted writer\n")
            print("writer stopped before creating PDF", file=sys.stderr)
            sys.exit(1)
        Path("outline.md").write_text("Message: both routes work.\n")
        Path("paper.tex").write_text("Both routes were checked.")
        pdf.write_bytes(b"%PDF-1.4\n" + b"x" * 1000)
    elif role == "supervisor":
        assert "Request cuts as readily as additions" in prompt
        assert pdf.exists() and not feedback.exists()
        feedback.write_text("STATUS: READY\n")
    elif role == "reviewer":
        assert "Clarity for the journal's broad readership" in prompt
        assert pdf.exists() and not feedback.exists()
        assert not Path("reviewer-feedback.md").exists()
        Path("reviewer-feedback.md").write_text("STATUS: ACCEPT\n")
    turn = "paper " + role

with log.open("a") as stream:
    stream.write(turn + "\n")
