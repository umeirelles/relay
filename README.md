# Relay 0.5

Relay connects Codex and Claude Code for one task in a Git checkout. By default,
when you link two open sessions, Codex plans and reviews while Claude implements.
Relay passes messages between them automatically. Approval ends the task and
leaves your changes unstaged.

## Install Relay

Choose one installation method. Both put the `relay` command on your path
without requiring a source checkout or `uv`.

### Homebrew on macOS or Linux

The [Homebrew formula](https://github.com/umeirelles/homebrew-tap/blob/main/Formula/relay.rb)
includes Python and Git as dependencies. Use the full name to select this CLI.

```sh
brew install umeirelles/tap/relay
```

To upgrade, run `brew update` followed by `brew upgrade umeirelles/tap/relay`.

### Linux with pipx

Use Python 3.11+ and Git. On Debian 12+ or Ubuntu 24.04+, install the prerequisites
if needed. On other distributions, follow the [pipx installation guide](https://pipx.pypa.io/stable/how-to/install-pipx.html).

```sh
sudo apt update
sudo apt install git pipx
pipx ensurepath
```

Open a new terminal, then install the latest code from the public repository.

```sh
pipx install git+https://github.com/umeirelles/relay.git
```

To upgrade, run `pipx upgrade relay-local-preview`. The package installs a
command named `relay`.

### Verify the installation

```sh
relay --version
relay demo --fast
```

The offline demo uses scripted agents in a disposable Git checkout. It needs
no accounts and makes no model calls. Expect `APPROVED` at the end. Use
`relay demo claude --fast` to swap roles.

Relay uses your existing Codex and Claude Code logins. `relay doctor` checks
both CLI versions and login status without starting a model. If needed, run
`codex login` or `claude auth login`, then repeat the check.

**Preview status.** Scripted tests cover both role orders. Live authenticated
handoffs for this build remain unverified. Try a disposable checkout first.
Live runs can send task text, code, messages and check output to both providers
and use quota or incur charges.

## Link two open terminals (preview)

Use three terminals, tabs or panes in the **same project root**. Relay uses
CLI hooks, so it needs no terminal-specific integration. Linking requires
`codex queue` and Claude Code's `asyncRewake` support.

### Set up the checkout once

In the shell where Relay is installed, switch to a trusted Git checkout with
at least one commit and run `relay hooks install`. Review any trust prompts.

| Terminal | What to run |
|---|---|
| 1 | Start `claude` or keep your current Claude Code conversation open |
| 2 | Start `codex` or keep your current Codex conversation open |
| 3 | Run `relay sessions` to see session IDs and availability, then run one of the commands below |

If a conversation predates hook installation, it may register on its next
normal prompt. If it stays missing, finish the turn and reopen the saved chat
from the project root with `claude --resume` or `codex resume`.

### Start a new task with the reviewer

```sh
relay link --reviewer codex --message "Handle empty lists in mean and add a regression test"
```

Pick one idle Claude session and one idle Codex session and confirm the pair.
`--reviewer` assigns the role. `--message` sends the first turn to that reviewer.
Use `--reviewer claude` to swap roles.

1. On a clean checkout, Codex sends Claude an implementation plan and suggested checks.
2. Claude edits the files. Relay sends the reply, Git diff and any check results to Codex.
3. Codex requests fixes or approves. Relay forwards each request back to Claude automatically.

The linked reviewer works from its existing context and the material Relay
supplies. Relay blocks reviewer tool calls exposed through hooks. The reviewer
can ask the implementer for missing code context.

### Review work already in progress

If five sessions are open and you want only Claude `A2` and Codex `B3`, pass
their IDs from `relay sessions` to skip the picker.

```sh
relay link A2 B3 --reviewer codex --message "Review the changes"
```

Relay lists unstaged edits and untracked files. Confirm only if the whole diff
belongs to this task and can be shared with both agents. Codex reviews that
diff and any `--check` result first. It can approve immediately or give Claude
a plan for the remaining work. Earlier chat history stays in each CLI.

### Type the first message in either terminal

```sh
relay link --reviewer codex
```

Without `--message`, Relay waits for your first prompt after linking. Type in
Codex to start with planning or review, or in Claude to start with implementation.
Roles stay fixed. Include any context the other agent needs. This also keeps
the task text out of your shell's command history.

### While linked

- Keep terminal 3 running. Once the task starts, let the agents take turns.
  An unexpected prompt in a linked session can interrupt the link.
- One link per checkout. Other sessions can stay open. Relay records their
  availability, never their conversations. All sessions share the same files.
  Avoid concurrent edits. Changes during review invalidate approval.
- Approval disconnects the pair. Ctrl+C in terminal 3 disconnects early.
  Both CLIs stay open and work already underway may continue. Check `relay status`
  before continuing an interrupted job. `relay resume` uses fresh managed sessions.

After disconnecting, run `relay hooks remove` to restore the original local
settings if the installed files are unchanged. Restart open sessions afterward.
The installer uses `.claude/settings.local.json`, `.codex/hooks.json` and local
Git exclusions. The registry and settings backup live in the checkout's Git metadata.

Before switching installers or uninstalling Relay, remove the hooks in each
checkout where you installed them. Then use `brew uninstall umeirelles/tap/relay`
or `pipx uninstall relay-local-preview` with the original installer.

## Start a task in Relay-managed sessions

Choose one of the following in a clean, trusted Git checkout with an existing commit. Keep Relay outside that checkout.

```sh
relay codex claude "Handle empty lists and add a regression test"
relay claude codex "Handle empty lists and add a regression test"
```

The first provider implements and takes the first turn. The second name is
optional. `relay codex "Fix the parser"` picks Claude Code as reviewer. Use
`-` to read the task from stdin. To work elsewhere, put `--repo /path/to/project`
before the subcommand. For the ZIP distribution, replace `relay` with
`python3 /path/to/Relay-0.5.zip`.

## Checks and limits

| Option | Available on | Effect |
|---|---|---|
| `--check "python3 -m unittest discover"` | `link`, `codex`, `claude` | Require this command to pass before approval. Relay runs no separate check by default |
| `--rounds 5` | `link`, `codex`, `claude`, `resume` | Limit implementer turns per run (default 5). The reviewer's opening plan does not count |
| `--timeout 1200` | `link`, `codex`, `claude`, `resume` | Set seconds per turn or check (default 1,200). Linking also applies this limit to the first prompt |
| `--codex-model` and `--claude-model` | `codex`, `claude` | Select models when starting a managed task |

A check runs with your privileges and without an implicit shell. A failing check reaches the reviewer. It also reaches the executor on the return turn. Relay reuses a pass only within one run while the Git patch stays identical. Resuming a review of a nonempty patch reruns the configured check before the reviewer takes a turn. Failed checks run again on the next nonempty submission. Use checks whose inputs are covered by the patch. External state, ignored files and environment changes cannot be detected by Git.

## During a run

The terminal shows the conversation as each turn finishes. Ordinary text passes control. The reviewer can end a message with `APPROVED` on its own line. Either role can end with `BLOCKED` to ask for a user decision. Relay supplies these instructions. You just write the task.

| Command | Use |
|---|---|
| `relay chat` | Read the accepted conversation. Redirect stdout to save a copy |
| `relay log` | See the latest job’s turns, checks, outcomes and timing |
| `relay log --verbose` | Add revision, attempt, process and patch IDs plus provider references |
| `relay log --json` | Export the same trace as one JSON object, ordered by revision |
| `relay status` | Inspect the job, compare the checkout with the saved patch and see how to continue |
| `relay status --watch` | Follow progress from another terminal. Closing this view leaves the job running |
| `relay status --json` | Get machine-readable status |
| `relay resume` | Continue the same paused job |
| `relay resume --answer "Return zero"` | Answer a pending question and return control to the asking agent |
| `relay abandon` | Close an unfinished job without deleting files |

Ctrl-C stops the owning invocation. After an uncertain writer or check, inspect its effects before `relay resume --retry`. Add `--keep-edits` only to adopt an interrupted writer's partial changes. An unfinished review may be retried against the same patch. Recovery starts new CLI conversations with the original task, accepted messages and relevant checkout evidence. Private model state is unavailable after exit.

### Troubleshooting

**Seeing “Stop hook feedback” in Claude Code?** A `Stop` hook tells Relay when
an agent finishes a turn. Relay uses Claude Code's background hook or
`codex queue` to wake the selected partner. The partner's prompt hook supplies
the message. You can follow the exchange in terminal 3 or read `relay chat`.

Use `relay --debug codex "Fix the parser"` or `relay --debug resume` to send live process and event diagnostics to stderr. Normal output still contains the task and conversation. The debug stream includes provider startup and cleanup, even when a turn fails.

`relay log --json` groups events under a job ID. Match dispatches to outcomes by `attempt`. A retry gets a fresh ID. `duration_ms` measures each provider call or check with a monotonic clock. `measured_ms` sums recorded runs, excluding time waiting for you to resume. A hard kill may leave only a dispatch. Older journals remain readable without inventing missing timings.

All three log views omit task text, replies, commands, check output and raw errors. Session and request references are short fingerprints. Use `relay chat` for the conversation. The local journal, provider stderr and check files still contain private content and stay in the checkout’s Git metadata. Relay does not upload or automatically prune these files.

## Boundaries

- Only the implementer should edit. Linked sessions retain their existing permissions.
  Use trusted profiles and set the reviewer to read-only. In managed sessions,
  Claude Code receives read tools, plus Edit and Write as implementer. Codex must
  confirm its assigned sandbox. These restrictions do not isolate arbitrary code on your computer.
- Approval needs a nonempty UTF-8 text patch of at most 240,000 bytes. It includes new non-ignored files. Staging, changing branches, binary changes, submodule changes or unexpected edits during review or checks stop the run. Relay does not commit, push or start another task.
- The Git metadata directory contains `relay-05/runs.sqlite3`, provider diagnostics and any check logs. They can contain sensitive data. There are no per-turn transcript or diff files. Version 0.4 jobs remain separate. Finish them with their original version.

## Backend

`cli.py` opens the checkout and starts one job. `workflow.py` coordinates the agents, the checkout and the journal. `conversation.py` parses replies and sends each live role only new messages. The reviewer gets a new diff when the patch changes. Older `HANDOFF` and `FAILED` footers remain readable.

- Managed sessions in `providers/` own their CLI processes. A turn ends on a successful native result for the expected session and request. Only one agent has the turn at a time.
- For open terminals, `providers/hooks.py` translates native events. `SessionRegistry` tracks availability and restricts delivery to one selected pair per checkout. `LinkedPair` and the managed `Pair` share the coordinator's `AgentPair` interface.
- `Job` in `model.py` validates each transition, including retries and approvals. The coordinator adopts the new snapshot only after `storage.py` saves it with its event in one SQLite transaction.
- `workspace.py` owns the lock, Git snapshots and optional check. After managed sessions close or linked sessions detach, Relay verifies the reviewed patch again before saving approval.
- `terminal.py` displays turns, history and status. `demo.py` runs the same workflow with scripted providers in a temporary checkout.

## Verify from source

From the Relay source directory, run `python3 . demo --fast` with Python 3.11+
and Git. To install the CLI for development, use a virtual environment.

```sh
python3 -m venv .venv
source .venv/bin/activate
python3 -m pip install -e .
```

Run the offline suite and optional style checks.

```sh
python3 -B -m unittest discover -s tests -v
ruff check .
ruff format --check .
```

The tests use real Git repositories and scripted CLI subprocesses. They run offline. Ruff is optional.
