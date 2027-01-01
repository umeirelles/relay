# Relay 0.5

One developer request. Two persistent coding sessions. The first agent edits and the second reviews. They can ask questions, disagree and revisit an unchanged patch. Approval ends the job and leaves the changes in your checkout.

## Run the offline demo

Run from the project root with Python 3.11+ and Git on macOS or Linux. Relay has no third-party runtime dependencies.

```sh
python3 . demo
python3 -m relay demo claude
```

The two commands swap roles. Each demo uses two scripted processes in a disposable Git repository. It makes no model calls. Add `--fast` to skip the pauses.

## Start one real task

Both provider CLIs must be installed, compatible and signed in. The authenticated pairing has not been verified. Try a disposable checkout first. When using live agents, task text, code, messages and check output can go to the providers and use quota or incur charges.

Install the command in your virtual environment from the project root.

```sh
python3 -m pip install .
relay doctor
```

Choose one of the following in a clean, trusted Git checkout with an existing commit. Keep Relay outside that checkout.

```sh
relay codex claude "Handle empty lists and add a regression test"
relay claude codex "Handle empty lists and add a regression test"
```

The second name is optional. `relay codex "Fix the parser"` picks Claude Code as reviewer. Use `-` instead of task text to read from stdin. To work elsewhere, put `--repo /path/to/project` before the subcommand. For the ZIP distribution, replace `relay` with `python3 /path/to/Relay-0.5.zip`.

| Option | Effect |
|---|---|
| `--check "python3 -m unittest discover"` | Require a trusted local command to pass before approval. Without it Relay runs no separate test command |
| `--rounds 5` | Maximum new executor turns per invocation, including discussion. Default 5 |
| `--timeout 1200` | Seconds allowed per agent turn or check. Default 1,200 |
| `--codex-model` and `--claude-model` | Select a model for either CLI |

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

Use `relay --debug codex "Fix the parser"` or `relay --debug resume` to send live process and event diagnostics to stderr. Normal output still contains the task and conversation. The debug stream includes provider startup and cleanup, even when a turn fails.

`relay log --json` groups events under a job ID. Match dispatches to outcomes by `attempt`. A retry gets a fresh ID. `duration_ms` measures each provider call or check with a monotonic clock. `measured_ms` sums recorded runs, excluding time waiting for you to resume. A hard kill may leave only a dispatch. Older journals remain readable without inventing missing timings.

All three log views omit task text, replies, commands, check output and raw errors. Session and request references are short fingerprints. Use `relay chat` for the conversation. The local journal, provider stderr and check files still contain private content and stay in the checkout’s Git metadata. Relay does not upload or automatically prune these files.

## Boundaries

- Only the executor can edit. Claude Code receives read tools, plus Edit and Write as executor. Codex must confirm its assigned sandbox. Use trusted local profiles. These restrictions do not isolate arbitrary code on your computer.
- Approval needs a nonempty UTF-8 text patch of at most 240,000 bytes. It includes new non-ignored files. Staging, changing branches, binary changes, submodule changes or unexpected edits during review or checks stop the run. Relay does not commit, push or start another task.
- The Git metadata directory contains `relay-05/runs.sqlite3`, provider diagnostics and any check logs. They can contain sensitive data. There are no per-turn transcript or diff files. Version 0.4 jobs remain separate. Finish them with their original version.

## Backend

`cli.py` opens the checkout and starts one job. `workflow.py` coordinates the agents, the checkout and the journal. `conversation.py` parses replies and sends each live role only new messages. The reviewer gets a new diff when the patch changes. Older `HANDOFF` and `FAILED` footers remain readable.

- Each session in `providers/` manages its own CLI process and identifies its replies. A turn ends on a successful native result for the expected session and request. Only one agent has the turn at a time.
- `Job` in `model.py` validates each transition, including retries and approvals. The coordinator adopts the new snapshot only after `storage.py` saves it with its event in one SQLite transaction.
- `workspace.py` owns the lock, Git snapshots and optional check. After both CLIs close, Relay verifies the reviewed patch again before saving approval.
- `terminal.py` displays turns, history and status. `demo.py` runs the same workflow with scripted providers in a temporary checkout.

## Verify from source

```sh
python3 -B -m unittest discover -s tests -v
ruff check .
ruff format --check .
```

The tests use real Git repositories and scripted CLI subprocesses. They run offline. Ruff is optional.
