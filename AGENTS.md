# Repository Guidelines

## Relay workflows

Relay handles one task per checkout. Approval leaves edits unstaged. Relay never
commits, pushes or queues tasks. See `README.md` for setup and recovery.

- With `relay link --reviewer codex --message "Fix the parser"`, Codex plans
  and reviews. Claude implements. Confirm before sharing existing edits for review.
- Without `--message`, either terminal can start. Roles stay fixed. Link one idle
  Claude and one idle Codex. Ignore other conversations.
- `relay codex "task"` starts managed sessions with Codex implementing.
  `relay claude "task"` swaps roles.

## Architecture and invariants

- `relay/link.py` handles selection and consent. In `relay/providers/`, `hooks.py`
  translates events, `registry.py` restricts delivery to the pair and
  `linked.py` dispatches turns. Match successful native completions to the active
  session and request. Ignore stale replies. Never infer completion from silence or terminal text.
- `conversation.py` forwards ordinary prose intact. Allow questions, disagreement
  and unchanged patches. Avoid mandatory templates and progress heuristics.
  Only reviewers may end with `APPROVED` on its own line. Either agent can
  request input with `BLOCKED`. Preserve legacy `HANDOFF` and `FAILED`.
- `model.py` validates transitions. `workflow.py` coordinates both modes. Journal
  dispatch before acting. Adopt state only after `storage.py` commits state and
  event together in SQLite. Preserve the original error if saving fails.
- `workspace.py` locks the checkout. Reverify the same nonempty patch after
  managed sessions close or linked sessions detach. Require configured checks
  to pass. Reuse passes only within one run for identical patches. Show failures to both agents.
- Resume in fresh sessions and recheck pending reviews. Interrupted writes and
  checks require `--retry`. Reserve `--keep-edits` for interrupted writers.
  Match `terminal.py` recovery advice to the checkout. Exclude private content
  and raw provider IDs from traces.

## Development and testing

Check Git status and recent commits. Preserve unrelated edits. Prefer existing
modules and the Python 3.11+ standard library. Use four spaces, `snake_case`
functions and `PascalCase` classes. Explain non-obvious decisions.

Test failures directly in `tests/test_*.py`. Reserve subprocesses for process
behavior, handoffs and recovery. Run the full suite before committing. Ruff is optional.

```sh
python3 -B -m unittest discover -s tests
ruff check --no-cache .
ruff format --check --no-cache .
```

## Commits and pull requests

Use imperative subjects. Describe changes and distinguish scripted tests from
live trials. Live calls consume quota. Run `relay doctor` first, then verify
both role orders, stable session references in `relay log --verbose`, automatic
handoffs and approval in a disposable checkout.
