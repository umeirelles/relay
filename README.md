# Relay 0.5

One developer request. Two persistent coding sessions. The first agent edits and the second reviews. They can ask questions, disagree and revisit an unchanged patch. Approval ends the job and leaves the changes in your checkout.

## Run the offline demo

Python 3.11+ and Git are required on macOS or Linux. The ZIP runs directly without installation or third-party Python packages.

```sh
python3 Relay-0.5.zip demo
python3 Relay-0.5.zip demo claude
```

The two commands swap roles. Each demo uses two scripted processes in a disposable Git repository. It makes no model calls. Add `--fast` to skip the pauses.

## Start one real task

Both provider CLIs must be installed, compatible and signed in. The authenticated pairing has not been verified. Try a disposable checkout first. When using live agents, task text, code, messages and check output can go to the providers and use quota or incur charges.

Run these from the folder containing the downloaded archive.

```sh
RELAY_ARCHIVE="$PWD/Relay-0.5.zip"
relay() { python3 "$RELAY_ARCHIVE" "$@"; }
relay doctor
```

Choose one of the following in a clean, trusted Git checkout with an existing commit. Keep Relay outside that checkout.

```sh
relay codex claude "Handle empty lists and add a regression test"
relay claude codex "Handle empty lists and add a regression test"
```

The second name is optional. `relay codex "Fix the parser"` picks Claude Code as reviewer. Use `-` instead of task text to read from stdin. To work elsewhere, put `--repo /path/to/project` before the subcommand. From extracted source, `python3 .` also works. For a permanent command, install the extracted project in your virtual environment with `python3 -m pip install .`.

| Option | Effect |
|---|---|
| `--check "python3 -m unittest discover"` | Require a trusted local command to pass before approval. Without it Relay runs no separate test command |
| `--rounds 5` | Maximum new executor turns per invocation, including discussion. Default 5 |
| `--timeout 1200` | Seconds allowed per agent turn or check. Default 1,200 |
| `--codex-model` and `--claude-model` | Select a model for either CLI |

A check runs with your privileges and without an implicit shell. A failing check reaches the reviewer. It also reaches the executor on the return turn. A successful result can be reused during the same run while the Git patch stays identical. Failed checks run again on the next nonempty submission. Use checks whose inputs are covered by the patch. External state, ignored files and environment changes cannot be detected by Git.

## During a run

The terminal shows the conversation as each turn finishes. Ordinary text passes control. The reviewer can end a message with `APPROVED` on its own line. Either role can end with `BLOCKED` to ask for a user decision. Relay supplies these instructions. You just write the task.

| Command | Use |
|---|---|
| `relay chat` | Read the accepted conversation. Redirect stdout to save a copy |
| `relay log` | Inspect the event timeline |
| `relay status` | Inspect the current job and check for changes since approval |
| `relay status --watch` | Follow progress from another terminal. Closing this view leaves the job running |
| `relay status --json` | Get machine-readable status |
| `relay resume` | Continue the same paused job |
| `relay resume --answer "Return zero"` | Answer a pending question and return control to the asking agent |
| `relay abandon` | Close an unfinished job without deleting files |

Ctrl-C stops the owning invocation. After an uncertain writer or check, inspect its effects before `relay resume --retry`. Add `--keep-edits` only to adopt an interrupted writer's partial changes. An unfinished review may be retried against the same patch. Recovery starts new CLI conversations with the original task, accepted messages and relevant checkout evidence. Private model state is unavailable after exit.

## Boundaries

- Only the executor can edit. Claude Code receives read tools, plus Edit and Write as executor. Codex must confirm its assigned sandbox. Use trusted local profiles. These restrictions do not isolate arbitrary code on your computer.
- Approval needs a nonempty UTF-8 text patch of at most 240,000 bytes. It includes new non-ignored files. Staging, changing branches, binary changes, submodule changes or unexpected edits during review or checks stop the run. Relay does not commit, push or start another task.
- The Git metadata directory contains `relay-05/runs.sqlite3`, provider diagnostics and any check logs. They can contain sensitive data. There are no per-turn transcript or diff files. Version 0.4 jobs remain separate. Finish them with their original version.
- See [ARCHITECTURE.md](ARCHITECTURE.md) for the backend and regression tests.
