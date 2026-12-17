# Agent Runner

`agent-run` runs a researcher, supervisor, and independent paper reviewer in a
project directory. Start a new investigation by writing the question in a
top-level `TASK.md` (or `task.md`). Use `--paper` to work directly on a
manuscript, starting from a brief or an existing `paper.pdf` or `main.pdf`.

## Requirements

- Python 3.10 or newer
- Git
- The `claude` and `codex` command-line tools, installed and authenticated

## Install from GitHub

Install the default branch with
[pipx](https://pipx.pypa.io/) (recommended for command-line applications):

```sh
pipx install git+https://github.com/vimohr/agent-runner.git
```

Or with `uv`:

```sh
uv tool install git+https://github.com/vimohr/agent-runner.git
```

To upgrade later:

```sh
pipx upgrade agent-runner
```

You can also use regular pip:

```sh
python3 -m pip install git+https://github.com/vimohr/agent-runner.git
```

For local development, clone the repository and run:

```sh
python3 -m pip install -e .
```

## Usage

| Command | Starting point | First turn |
| --- | --- | --- |
| `agent-run .` | A task brief, optionally with a manuscript | Investigate the question |
| `agent-run . --paper=true` | A manuscript or a task brief | Write or revise the paper |

`--paper` is shorthand for `--paper=true`. Both workflows finish with independent review.

On every turn, the runner instructs the researcher, supervisor, and independent
reviewer to conduct a thorough literature search. This applies to both modes,
including revisions, resumed turns, and projects with custom prompts. Each agent
compares the question, methods, and results with the closest primary sources,
cites what it verified in its assigned output, and identifies what the project
adds. Agents report limits on access or coverage and qualify novelty claims.

For example, a project can start with a single `TASK.md` containing:

> Does the median give a more stable estimate of delivery time than the mean
> for the routes in deliveries.csv? Check whether the answer depends on route size.

Include any data, constraints, or criteria that matter to your question. A
theoretical question or literature synthesis can begin with the question alone.
Run `agent-run path/to/project`. A brief starts a new run in the investigation
phase even when the directory also contains a manuscript. If both spellings
exist, `TASK.md` takes precedence.

| Stage | Work and handoff | Decision |
| --- | --- | --- |
| Investigation | The supervisor keeps the research plan in `plan.md`. The researcher works through it one step per turn and records methods, findings, limitations, and links to supporting evidence in `research.md`. The supervisor checks that evidence and writes `feedback.md`. | `CONTINUE` names the next plan item. `WRITE` is accepted only when every plan item is done or marked not achievable. `STOP` ends the project without a paper, under the same condition, when the results do not justify one. |
| Manuscript | The researcher first writes `outline.md`, then writes or revises the editable paper and generates the PDF. The supervisor checks the draft against the evidence and for clarity. After `READY`, one editing turn tightens the text without changing the science. | `REVISE` returns to drafting. In research mode, `RESEARCH` reopens the investigation and `STOP` ends the project without a paper. `READY` leads to the editing turn and then independent review. |
| Independent review | The referee reads the draft, can inspect the evidence, and writes `reviewer-feedback.md`. | `REVISE` and `REJECT` return to the author and supervisor. `ACCEPT` completes the run. |

Each decision is the final line of the corresponding report, for example
`STATUS: WRITE`. Each turn launches the configured command in a new process.
The default commands start fresh conversations. The brief, research record,
artifacts, draft, and current feedback carry context across turns.

### Ending a project without a paper

A careful investigation can show that its results do not justify a paper. The
runner holds the agents to this rule: a paper needs a method that does better
than established ones on a measure the field cares about, a new physical or
numerical result, or a negative result that settles a question the field is
actively asking. A method that proves no better than established alternatives,
or a negative result that prior work already anticipates, does not count,
unless the brief explicitly asks for a paper in that case. The researcher keeps
a Contribution section in `research.md` that assesses the results against this
rule. The supervisor checks it against its own literature search and decides
`STOP` instead of `WRITE`, or during writing instead of sending the draft to the
referee.

After `STOP`, the runner writes the supervisor's report to `conclusion.md`:
the main findings with their evidence, the closest prior work, why the results
do not justify a paper, and what would change that. It commits the file and
ends the run with the status **Concluded**, without referee rounds. With
`--email`, you receive the conclusion. To continue the research anyway, edit
the brief and rerun `agent-run`.

### Check the brief before starting

Add `--checkprompt` to have an agent assess the brief before the run starts:

```sh
agent-run path/to/project --checkprompt
agent-run --ssh=cluster --folder=~/projects/project --checkprompt
```

The check runs on your machine with the project's supervisor command, or the
standard supervisor command when the project has no `agent-run.json` yet. The
agent describes the outcome you most likely intend and the outcome the workflow
will probably produce from the brief as written. It lists gaps such as a
missing goal, deliverables, success criteria, scope, benchmarks, or resource
limits, judges feasibility, and suggests a revised brief with the choices you
must confirm marked "(confirm)". It ends with `VERDICT: GOOD`,
`NEEDS CHANGES`, or `UNCLEAR`. You can then continue, edit `TASK.md`, start
from the suggested brief, check again, or abort. When you edit the brief, the
full assessment is shown below your text in a comment, so you can copy from it.
The comment is not saved.

Without a `TASK.md`, your editor opens to write one first, and that brief is
checked. For a remote-only project the brief is fetched, checked locally, and
uploaded only if you changed it. A missing remote folder is created then, so a
new project can start with a single command:

```sh
agent-run --ssh=cluster --folder=~/projects/new_project --checkprompt
```

Without a terminal, the run starts only on `VERDICT: GOOD`.

### A research-first workflow

Most of a run is research. The writing phase starts only when the questions in
the plan are answered, or when the supervisor judges that further progress is
not realistically achievable, and then always produces a paper for the target
journal.

- **Research plan.** In its first turn the investigation supervisor writes
  `plan.md`: the questions needed to reach the brief's main goal, broken into
  milestones such as benchmarks, convergence tests, and production
  calculations. Each milestone is a checklist item, `- [ ]` open, `- [x]` done,
  or `- [~]` not achievable with a reason. The runner refuses `WRITE` while an
  item is open, continues the research, and adds a runner note to
  `feedback.md` that says why. The supervisor is also asked to redirect work
  that has drifted to a sub-question that does not serve the brief.
- **No deadline.** The researcher is told to take one plan step per turn and to
  validate and converge it rather than produce a quick result.
- **Long calculations.** The researcher can start a calculation in the
  background, for example with `setsid nohup command > log 2>&1 &`, record it
  in `jobs.json`, and end its turn:

  ```json
  [{"pid": 41234, "description": "L=8 scan", "log": "calculations/logs/l8.log", "wait": true}]
  ```

  Before the next researcher turn the runner waits, without starting agents,
  until every job marked `"wait": true` has exited. The dashboard shows
  "Waiting for jobs" meanwhile. A wait ends after 72 hours. A recorded PID
  that now belongs to another user, or to a process that started after
  `jobs.json` was written, counts as an ended job. After a reboot the runner
  therefore does not wait on an unrelated process that reuses the PID.
- **Budgets.** Each phase has its own budget in `agent-run.json`:

  | Setting | Default | When it is reached |
  | --- | --- | --- |
  | `max_research_rounds` | 150 | The run moves to writing, and the paper reports open plan items as limitations. A later `RESEARCH` decision is treated as `REVISE`. |
  | `max_revision_rounds` | 5 | After this many consecutive `REVISE` decisions from the manuscript supervisor, the draft goes to the referee. |
  | `max_reviews` | 4 | The run stops with a failure email after this many referee reports without `ACCEPT`. Raise it and resume to continue. |

  The counts are stored in the checkpoint and survive a resume.
- **Readable papers.** Writing turns follow fixed standards. The writer keeps
  `outline.md` with the one-sentence message, the key results in order of
  importance, the figure for each (including a schematic), and a target length
  (usually 4000 to 7000 words of main text). The rules: motivation first in the
  abstract and introduction, every term defined before use and no working
  names, two or three significant figures in the text, implementation details
  in the methods, appendices, or supplement, paragraphs that start with their
  point, captions of about 60 words, and a short conclusion. Revisions should
  not make the paper longer unless a change requires it. The supervisor and
  referee judge clarity and length for a broad readership and may ask for
  cuts. After the supervisor's `READY`, one editing turn removes repetition and
  detail before the referee sees the paper, and the paper may not grow.
  [WRITING_GUIDE.md](WRITING_GUIDE.md) gives the full set of writing and
  figure rules. It is a reference for authors and editing agents; the runner's
  prompts do not cite it yet.
- **Author details.** All writing and review agents are told that author names,
  affiliations, conflict-of-interest and funding statements, and the authors'
  own AI-use verification are supplied by the human authors. Placeholders for
  them do not block `READY` or `ACCEPT`.

These rules are part of the runner, so they also apply to projects whose
`agent-run.json` contains older prompts.

Each turn gets a private scratch directory under `.agent-run/tmp/`, exported as
`TMPDIR`, `TMP`, and `TEMP`, and the prompt asks the agent to use it instead of
`/tmp`. The directory is deleted when the turn ends, so long runs do not fill a
shared `/tmp` partition.

### Run on a cluster from your machine

Keep the task and settings in a local folder and let `agent-run` start the
run on the cluster:

```sh
agent-run init ~/agent-runs/project --ssh=cluster \
    --remote-folder=~/projects/project --email="you@example.com"
agent-run ~/agent-runs/project
# later: revise the brief or agents while the job runs
agent-run update ~/agent-runs/project
```

`init` creates an `agent-run.json` with the standard agents and prompts plus a
`remote` section, then opens `TASK.md` and `agent-run.json` in your editor. It
never overwrites existing files. The
section accepts `ssh` and `folder` (both required) and the optional settings
`email`, `paper`, `status_gist`, `status_log_tail`, `timeout`, `heartbeat`, `attach`,
and `verbose`, which match the command-line options of the same name.
Options given on the command line take precedence.

Each launch creates the remote folder if needed and uploads `TASK.md` and
`agent-run.json`, so edits to the brief or the agents apply when you resume.
The uploaded configuration omits the `remote` section. Other files in the
local folder, such as data or a starting `paper.pdf`, are uploaded only until
the runner has first started in the remote folder, so they never overwrite
later work by the agents. `.agent-run`, `.git`, `.venv`, `__pycache__`, and
`.DS_Store` are skipped. To run such a folder locally instead, remove its
`remote` section.

You can also name the host and remote folder directly, without a local folder:

```sh
agent-run --ssh=cluster --folder=~/projects/project --email="you@example.com"
```

The command connects to the host, changes to the folder, and runs `agent-run .`
with the remaining options inside a `screen` session named after the folder
(here `project`). The session stays detached: the command waits until the
runner holds the project lock, reports that it is running, and returns. If the
runner stops during startup, the command shows the last lines of its window and
exits with an error. Watch the run with `ssh -t HOST screen -r project` and
detach with Ctrl-A D. Add `--attach` to attach right after starting; if a runner
is already active, `--attach` opens its window. The command also attaches when
the runner needs your input, for example to write a missing `TASK.md`.

Rerun the same command to resume after an error. If a runner is already active
in the folder, the command leaves it alone. Otherwise it starts the runner in a
new window of the existing session, or in a new session. A leading `~/` in
`--folder` refers to the remote home directory.

Before starting, the command makes the host run the same code as your machine.
`agent-run --version` shows the Git commit of an installation from GitHub, for
example `agent-run 0.7.4 (b800f7f81f19)`. If the host has no `agent-run`, an
older release, or a different commit, the command installs your local commit
there with `uv tool install --force git+URL@COMMIT`. The host needs `uv`, `git`,
and access to the repository. This works when your local copy was installed
from GitHub with `uv tool install` or `pipx`; an editable or local-path install
cannot be copied, so the host's existing installation is used instead.

With an authenticated [GitHub CLI](https://cli.github.com/) on your machine,
the command also sets up the status feed described under
[Progress dashboard](#progress-dashboard). It reuses the secret Gist described
`agent-run status: HOST:/absolute/folder`, or creates one, and passes its ID
to the remote runner. It sends your `gh` token over the SSH connection's
standard input to `~/.config/agent-run/gist-token` (mode 600) on the host,
where the runner reads it to update the Gist. This token carries all scopes of
your `gh` login, and agents on the host run as your user and can read it. To
use a narrower token instead, store a gist-only token in that file yourself and
pass `--status-gist GIST_ID` from a machine without `gh`. An explicit
`--status-gist` keeps an existing dashboard link; the token is still forwarded
when `gh` is available. Set
`AGENT_RUN_DASHBOARD_URL` to your hosted dashboard to print a direct link.

To reuse a fixed set of dashboards, for example bookmarked pages or widgets,
list their Gist IDs on your machine in `~/.config/agent-run/settings.json`:

```json
{"status_gists": ["d354c2f2339196ac210b28651b5767c0", "SECOND_GIST_ID"]}
```

Without `--status-gist`, the command then takes the pool Gist that already
belongs to the project: its description is `agent-run status: HOST:/folder`, or,
for a Gist without such a description, its feed shows the project's folder name.
Otherwise it takes a free Gist and sets its description to the project. A Gist
is free once its run has ended (last status `Accepted`, `Concluded`,
`Interrupted`, or `Stopped`) or its last update is more than 30 minutes old (or three heartbeat
intervals, if longer). A run that is waiting for background jobs therefore
keeps its Gist, and the Gist of a killed run becomes available again. If every
pool Gist is busy, the command names the projects holding them, creates a Gist
for the project, and appends it to
`status_gists` so that later runs can recycle it. A Gist the command creates
without a configured pool starts the pool the same way.

To watch every run in the pool on one page, start the local dashboard:

```sh
agent-run dashboard            # opens http://127.0.0.1:8765/
agent-run dashboard --port 9000 --no-browser
```

It reads `~/.config/agent-run/settings.json` on each refresh, fetches the Gists
through your authenticated `gh`, and offers a selector labelled with each Gist's
current project, status, and host. The page refreshes the selected run every 30
seconds. The server listens only on `127.0.0.1`, serves only Gists in the pool,
and stops with Ctrl-C.

On macOS, keep the dashboard available at all times:

```sh
agent-run dashboard --install     # start at login, restart if it stops
agent-run dashboard --uninstall
```

`--install` writes a LaunchAgent to
`~/Library/LaunchAgents/io.github.agent-runner.dashboard.plist` and starts it,
so `http://127.0.0.1:8765/` (or the `--port` you give) can be bookmarked. The
agent runs the installed `agent-run`, so `uv tool upgrade agent-runner` updates
it; reinstall or log in again to load the new version. Its output goes to
`~/Library/Logs/agent-run-dashboard.log`. While it runs, `agent-run dashboard`
opens the browser on it instead of starting a second server.

After an interruption, rerun the same command. The runner saves the pending
mode, round, pending turn and selected PDF path in `.agent-run/workflow.json`.
Resume with the same mode. An interrupted turn
runs again and can use any work already on disk. Acceptance clears the
checkpoint, so a later invocation starts a new run.

If the folder has no task brief (and, with `--paper`, no manuscript),
`agent-run` opens your terminal editor (`$VISUAL`, `$EDITOR`, `nano`, or `vi`)
to write `TASK.md`. Saving a non-empty brief starts the run; an empty file
stops with an error. On the first run for a project, `agent-run` likewise opens
the standard researcher, supervisor, and reviewer commands and prompts in the
editor and saves them as `agent-run.json` once they are valid; an invalid file
is reopened with the error. Without an interactive terminal, the runner reports
the missing brief instead, and for a new `agent-run.json` it creates the
standard file and asks whether to continue with it. Later runs reuse your
configuration without asking again.

The runner rereads `agent-run.json` before every agent turn, so edited agents,
prompts, or journal apply from the next turn without a restart. If the edited
file is invalid, the runner keeps the previous settings and prints a warning.
Agents read the brief at the start of each turn, so edits to `TASK.md` also
apply from the next turn.

To revise both files in the editor, one after the other:

```sh
agent-run update path/to/project
```

For a local project folder with a `remote` section, `update` also uploads both
files to the cluster, where the running job picks them up at its next turn.
For a project that exists only on the cluster, name the host and folder:

```sh
agent-run update --ssh=cluster --folder=~/projects/project
```

This downloads `TASK.md` and `agent-run.json` to a temporary folder, opens them
in your editor with the same checks, and uploads only the files you changed.

The configured command is run directly, and its configured prompt is appended
as the final argument. Prompts can be a string or an array of lines. Arrays
make longer prompts easier to edit in JSON.

For example:

```json
{
  "journal": "",
  "researcher": [
    "codex", "exec", "--model", "gpt-6-astra",
    "--config", "model_reasoning_effort=\"high\"",
    "--sandbox", "workspace-write"
  ],
  "supervisor": [
    "claude", "-p", "--model", "claude-opus-5-5", "--effort", "high"
  ],
  "reviewer": [
    "codex", "exec", "--model", "gpt-6-astra",
    "--config", "model_reasoning_effort=\"high\"",
    "--sandbox", "workspace-write"
  ],
  "researcher_prompt": [
    "You are the RESEARCHER / AUTHOR.",
    "Write the completed paper to {{pdf_path}}.",
    "{{task_instruction}}",
    "{{feedback_instruction}}"
  ],
  "supervisor_prompt": [
    "You are the SUPERVISOR.",
    "Critically review {{pdf_path}} and write feedback.md.",
    "{{reviewer_feedback_instruction}}"
  ],
  "reviewer_prompt": [
    "You are an independent referee for the target journal.",
    "Review {{pdf_path}} and write reviewer-feedback.md with STATUS: ACCEPT, REVISE, or REJECT."
  ]
}
```

The complete generated file contains the standard prompts. The following
placeholders are replaced just before each agent starts:

- All prompts: `{{pdf_path}}`
- Researcher and supervisor in both phases, and the monitor: `{{task_instruction}}`
- Researcher only: `{{feedback_instruction}}`
- Supervisor only: `{{reviewer_feedback_instruction}}`

The optional `investigation_prompt` and `investigation_supervisor_prompt`
configure the research turns. Older project configurations automatically use
the packaged investigation prompts and keep their existing writing prompts.

Set `"journal"` to a title such as `"Physical Review Letters"` to have the
writing and review agents consult its official guidance. With an empty or
omitted field, the standard target is Physical Review Research. In research
mode, a target journal named in the brief takes precedence over that standard.
Journal instructions start at the manuscript stage.

Agents are not told the current iteration or the research budget.
For compatibility with older project configurations, prompt lines containing
the former `{{iteration}}` placeholder are omitted before an agent starts.
Move any other instructions on those lines to separate lines in your
`agent-run.json`.

The reviewer command and all prompt fields are optional for compatibility with
existing configurations. When omitted, the standard reviewer command or prompt
is used. Add a `reviewer` command in `agent-run.json` to select a different
agent or model for the independent review. The optional `monitor` command and
`monitor_prompt` configure the agent that summarizes each round for the
dashboard (see [Round summaries](#round-summaries)). The optional
`stop_session` command starts an interactive session when a run stops (see
[Talk to a stopped run](#talk-to-a-stopped-run)).

Before independent review, the runner removes both previous feedback files.
The default referee prompt also forbids consulting prior reviews and agent
logs. Each new referee report remains available to the researcher and
supervisor through revision, including any reopened investigation. The runner
removes the previous `feedback.md` before the supervisor starts. If both
reports are present when the researcher starts, supervisor instructions take
priority.

Each command may alternatively be a shell-style string, but argument arrays
are recommended because their quoting is unambiguous. Shell features such as
pipes and redirection are not interpreted.

Then run:

```sh
agent-run path/to/project
```

By default, the terminal shows agent start, heartbeat, and completion messages
without printing every file read, tool result, or generated diff. If an agent
fails, the terminal shows a short excerpt of its recent error output. The full
stdout and stderr are always appended to `.agent-run/agent-run.log` in the
project. Use `--verbose` to stream the full agent output to the terminal as
well.

While an agent is running, `agent-run` prints a heartbeat every 30 seconds with
its role, iteration, PID, and elapsed time. Iteration numbers appear only in
terminal status messages, not in agent prompts or log labels. The log remains
available after a failed or interrupted run.

To change the heartbeat interval or put a time limit on each individual agent:

```sh
agent-run --heartbeat 10 --timeout 3600 path/to/project
```

## Progress dashboard

Open `.agent-run/dashboard.html` in your browser during a run. This standalone
file reloads every 15 seconds. It shows the mode, phase, agent, round, last
update, and the last 20 events from the current invocation. Long-running turns
refresh the last-update timestamp on each runner heartbeat. If a running job
goes ten minutes without an update, the dashboard shows **Updates overdue**.
For heartbeat intervals longer than five minutes, it waits for twice the
configured interval. A fresh update restores the reported status.

### Round summaries

A monitor agent can check after every round whether the run is still on
target. It runs after each supervisor and referee turn, reads the brief,
`plan.md`, `feedback.md`, `research.md`, `jobs.json`, and the recent Git history,
and writes at most 150 words on what the last round did, what is running now,
and whether the work follows the brief. Its report ends with a verdict:
**On target**, **Drifting**, or **Off target**. The dashboard shows the latest
summary and verdict, and the pool dashboard adds the verdict to each run in its
list. Each report also shows the monitor its previous report, so it can say
what changed.

The monitor is configured in `agent-run.json` like the other agents:

```json
"monitor": ["claude", "-p", "--model", "claude-sonnet-5-5"]
```

New configurations include this entry. Existing ones run without a monitor
until you add it; the runner picks it up from the next turn. Remove the entry
or set it to `null` to turn the monitor off. An optional `monitor_prompt`
replaces the standard instructions on what to check; the runner keeps the
report format and the 150-word limit. The monitor does not search the
literature, is told not to edit project files, and is stopped after 20
minutes. If it fails, the runner prints a warning and continues the run.

The monitor gives its report as its final message. An agent that can write
files also saves it to `.agent-run/monitor.md`, which the runner then reads
instead, so a monitor in a read-only sandbox works as well. Every summary is
appended to `.agent-run/monitor.jsonl`, which the dashboard reads again after a
restart. Neither file is committed, and the research agents are not pointed
to them. With a status Gist, each summary is published with the feed, so
anyone with the Gist link can read it.

### Monitor a remote run on GitHub Pages

1. Copy `src/agent_runner/index.html` to the publishing folder of your chosen
   GitHub Pages repository, for example as `agent-monitor/index.html` on your
   personal site. If you already host the dashboard, replace your published
   copy when updating it. GitHub Pages supports free hosting
   from public repositories. [GitHub Pages setup](https://docs.github.com/en/pages/getting-started-with-github-pages/creating-a-github-pages-site)
2. In your browser, [create a Gist](https://gist.github.com/) with a file named
   `status.json` containing `{}`. Copy the ID at the end of its URL. Use a
   separate Gist for each concurrent job.
3. On a cluster without `gh`, create a fine-grained personal access token for
   the Gist's owner with **Account permissions → Gists → Read and write**.
   Provide it to the runner job as `AGENT_RUN_GIST_TOKEN` through your job's
   secret environment. For an interactive Bash session, enter it at a hidden
   prompt with the commands below. The runner updates the Gist over HTTPS
   using Python's standard library. If you already use an authenticated
   GitHub CLI, the runner can use `gh` when the token variable is unset.
   Without the variable, the runner also reads a token from
   `~/.config/agent-run/gist-token`, which `agent-run --ssh` writes.
   [GitHub Gist permissions](https://docs.github.com/en/rest/gists/gists#update-a-gist)

   ```bash
   read -rsp 'GitHub Gist token: ' AGENT_RUN_GIST_TOKEN
   echo
   export AGENT_RUN_GIST_TOKEN
   ```
4. Start the runner with `agent-run . --status-gist GIST_ID`, adding `--paper`
   or `--email=you@example.com` as desired. Supply the same ID when resuming.
5. Open the hosted dashboard and enter the Gist ID, or bookmark the page with
   `?gist=GIST_ID`. The browser reads the feed every two minutes. The runner
   updates it at turn boundaries and about every five minutes during long turns.

The full dashboard and the compact widget identify each project by its folder
name. The runner includes the folder's basename in each status update.

To show the latest ten lines of `.agent-run/agent-run.log` from this
invocation, include `--status-log-tail` when starting or resuming the runner.

```sh
agent-run . --status-gist GIST_ID --status-log-tail
```

The flag adds the excerpt to each dashboard update and clips long lines to
their last 999 characters with a leading ellipsis. Anyone with the Gist link
can read the published lines, including command details and agent output, in
the Gist and its revision history. Otherwise the feed contains only progress
metadata and any [round summaries](#round-summaries). If the runner or host is killed, the page keeps the last published
excerpt. Check the local log for any later lines. If publishing fails, the
runner prints a warning and continues updating the local dashboard.

## Talk to a stopped run

When a run stops with an error, the runner can hand its terminal to an
interactive Claude Code session with
[Remote Control](https://code.claude.com/docs/en/remote-control) enabled. You
can then open the session at [claude.ai/code](https://claude.ai/code) or in
the Claude app and ask what went wrong. The session is configured in
`agent-run.json`:

```json
"stop_session": ["claude", "--model", "claude-opus-5-5"]
```

New configurations include this entry. Existing ones start no session until
you add it; remove the entry or set it to `null` to turn it off. The runner
appends `--remote-control "agent-run: FOLDER stopped"` and a first prompt that
contains the error. Before you connect, the session reads the brief, the
checkpoint, the log, the plan, the feedback files and the Git history,
and summarizes why the run stopped and how it could continue. It is told not
to change files, start calculations or resume the run unless you ask. If you
ask it to resume, it starts the runner again in a new window of the same
`screen` session, so the run outlives the conversation.

The session needs a terminal, which a run started with `agent-run --ssh` has,
and a Claude Code login with access to Remote Control on the host. Claude Code
must also trust the project folder, because its trust dialog can only be
answered in the terminal: run `claude` in the folder once, accept, and exit.
The runner warns at startup when the folder is not trusted. A run
interrupted with Ctrl-C or a signal exits without a session. The runner
releases the project lock first, so `agent-run --ssh` can resume the run while
the session is open. Exit the session to end the runner. With `--email`, the
failure email names the session.

## Email notifications

To receive an email when the external reviewer accepts the paper, the
supervisor ends the project without a paper, or the running loop stops with an
error:

```sh
agent-run . --email="you@example.com"
```

Each subject identifies research or paper mode and whether the job completed
or stopped. The email includes the local dashboard path. The completion email
attaches the accepted PDF. A PDF above 15 MB is compressed with Ghostscript
(`gs`), first with 150 dpi and then with 72 dpi images, and the first copy that
fits is attached as `paper-compressed.pdf`. If no copy fits, `gs` is missing,
or compression fails, the email explains why the PDF is not attached.
Attachments need `sendmail` or an SMTP relay; with only `mail` or `mailx`, the
email notes that the PDF is not attached. A failure email includes
the error, project path, PDF path, and agent log path. Interrupting the loop
with Ctrl-C also sends a failure email. The runner checks mail delivery before
starting the loop; it cannot notify if the process or host is forcibly killed
or mail delivery itself is unavailable.

`agent-run` uses `sendmail` when it is on `PATH` or at `/usr/sbin/sendmail`,
and otherwise falls back to `mail` or `mailx`. Some `mail` implementations exit
successfully even when they could not queue the message, for example when
`/tmp` is full; the runner therefore treats any error output from them as a
failed delivery. No SMTP settings are needed. You can check
delivery from the same shell where the job runs:

```sh
printf 'Cluster mail test\n' | mail -s 'agent-run test' you@example.com
```

If the cluster has no local mail command, configure an SMTP relay in the
environment:

```sh
export AGENT_RUN_SMTP_HOST="smtp.example.com"
export AGENT_RUN_EMAIL_FROM="agent@example.com"
export AGENT_RUN_SMTP_USERNAME="agent@example.com"
# Set AGENT_RUN_SMTP_PASSWORD through your cluster's secret management.
agent-run . --email="you@example.com"
```

SMTP defaults to STARTTLS on port 587. Set `AGENT_RUN_SMTP_SECURITY=ssl` for
implicit TLS (default port 465), or `AGENT_RUN_SMTP_SECURITY=none` for a trusted
relay without authentication (default port 25). `AGENT_RUN_SMTP_PORT` overrides
the default port. Username and password are optional together; authentication
requires TLS. If `AGENT_RUN_SMTP_HOST` is unset, `agent-run` uses `sendmail`,
`mail`, or `mailx`. The message includes the project and PDF paths. If sending
fails, `agent-run` reports an error after the loop finishes. The cluster must
allow connections to the chosen SMTP relay.

For an internal cluster relay that does not require a login, set the host,
sender address, and `AGENT_RUN_SMTP_SECURITY=none`; leave the username and
password unset. Ask the cluster administrator for the relay host and port.

There is no timeout by default because a legitimate research or compilation
step may take a long time. Pressing Ctrl-C stops the current agent and its
child processes cleanly; the log remains available for diagnosis.

If an agent exits because its selected model is temporarily at capacity,
`agent-run` retries that agent up to three times after 15, 30, and 60 seconds.
Partial supervisor or reviewer reports are removed before a retry. Other
failures still stop the run immediately; after the final capacity failure the
runner reports the error and keeps the project files for a later rerun.

`agent-run` reports a startup error if the project root has no `TASK.md` or
`task.md`. In paper mode, a project can also start from an existing
`paper.pdf` or `main.pdf` anywhere in its directory tree. When
both PDF names exist, `paper.pdf` takes precedence regardless of depth;
otherwise `main.pdf` is used throughout the researcher, supervisor, and reviewer
workflow. If multiple PDFs have the preferred name, the shallowest path wins,
with alphabetical path order breaking a tie. The relative path is included in
the manuscript prompts. A project containing only a brief creates `paper.pdf`
at the project root during the writing phase.

After an investigation turn, `agent-run` checks for a nonempty `research.md`.
After a writing turn, it validates the PDF. It commits the researcher's project
changes after either check. It skips the commit
when there are no changes, and excludes `feedback.md`, `reviewer-feedback.md`,
`agent-run.json`, and `.agent-run` from its commits. The former commit
instruction is ignored when loading an older generated `agent-run.json`.

When a marker exists, `agent-run` creates or validates `agent-run.json` before
making Git changes. With valid configuration, it initializes a Git repository
if necessary, creates or switches to the `agent` branch, and runs the
orchestrator with that directory as its project root.

You can also run it as a Python module:

```sh
python3 -m agent_runner path/to/project
```

## Development

Run the test suite with:

```sh
python3 -m unittest discover -s tests
```
