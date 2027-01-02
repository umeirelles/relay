# Repository Guidelines

## Relay workflow

Run `relay` in a trusted Git checkout. Ask before installing local hooks on
first use. Refresh the picker as Herdr panes register. Require two distinct,
idle sessions in this checkout. Select the reviewer first, the implementer
second, then confirm with **y**. Either CLI can play either role. After setup,
`relay B1 A2` connects directly with B1 reviewing A2. Use `--reviewer` only
with the picker. Run `relay remove` after disconnecting to restore settings.

Send `--message` to the reviewer. Otherwise either terminal can start. Forward
final replies verbatim and preserve each session’s tools and permissions.
Keep reviewer side conversations private while the implementer works. Only
**s + Enter** sends the latest private reply. Deliver the implementer’s report
when the reviewer is ready and forward the resulting review automatically.
A final standalone `RELAY_PAUSE` keeps the reply local and the pair linked.

## Code organization

- `relay/cli.py` handles commands. `workspace.py` locks the checkout,
  `hook_config.py` installs reversible hooks and `link.py` selects the pair.
- In `relay/providers/`, `hooks.py` observes native events and `registry.py`
  matches session and request IDs in SQLite. Ignore stale replies. Never
  infer completion from silence or terminal text.
- `linked.py` coordinates delivery. Verify the pane in `herdr.py` before using
  the Codex queue or Claude prompt. Pause on uncertain delivery without
  retrying or disconnecting. Keep private content and provider IDs out of logs.

## Development and testing

Check Git status and recent commits. Preserve unrelated edits. Use the Python
3.11+ standard library, four spaces, `snake_case` functions and `PascalCase`
classes. Test selection and turn handling in `tests/test_registry.py`. Exercise
the picker, hooks and delivery through the CLI in `tests/test_link.py`. Cover
both mixed pairs and same-CLI pairs. Keep tests offline with simulated panes.

Run `python3 -B . --help` to check command examples. Run the full suite before
committing. Ruff is optional.

```sh
python3 -B -m unittest discover -s tests
ruff check --no-cache .
ruff format --check --no-cache .
```

## Commits and pull requests

Use imperative subjects. Explain the behavior change and distinguish scripted
checks from live trials. Live turns consume quota. Check Herdr integrations
and use a disposable checkout. See `README.md` for setup and controls.
