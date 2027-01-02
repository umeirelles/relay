# Repository Guidelines

## Pairing and delivery

Run `relay` in a trusted Git checkout. Ask before installing local hooks.
Show only this checkout’s live, hook-registered chats. Require two distinct
idle chats with verified delivery. Select reviewer first and implementer
second. Confirm with **y**. After setup, `relay B1 A2` connects directly with
B1 reviewing A2. Use `--reviewer` only to filter the picker.

Send `--message` to the reviewer. Otherwise either chat can start. Preserve
tools and permissions. Forward final replies verbatim without adding instructions.
Keep side conversations private while the implementer works. **s + Enter**
sends only the latest private reviewer reply. Deliver the implementer’s report
when the reviewer is ready and forward the resulting review automatically.
A final standalone `RELAY_PAUSE` keeps the reply local and the pair linked.

## Code organization

- `relay/cli.py` handles setup and commands. `workspace.py` locks the checkout,
  `hook_config.py` manages reversible hooks and `link.py` implements the picker.
- In `relay/providers/`, `hooks.py` observes native events and `registry.py`
  matches session and request IDs in SQLite. Ignore stale replies. Never
  infer completion from silence or terminal text.
- `linked.py` coordinates handoffs. `delivery.py` validates both destinations.
  Use the native queue in `codex.py` and the local peer inbox in `claude.py`.
  Never send keystrokes, change inbound policy or use a session token.
- Match Claude’s socket owner and peer PID to the registered session. Only
  the matching `UserPromptSubmit` confirms receipt. Pause uncertain deliveries
  without resending. Keep private content, socket paths and provider IDs out
  of `relay log`. Never log private exchanges in `diagnostics.py`.

## Development and testing

Check status and recent commits. Preserve unrelated edits. Use the Python
3.11+ standard library, four spaces, `snake_case` functions and `PascalCase`
classes. Test turn handling in `tests/test_registry.py` and terminal behavior
in `tests/test_link.py`. Simulate mixed and same-CLI pairs offline. Exercise
late hooks, changed identities and unconfirmed delivery with local sockets.

Run the suite before committing. Ruff is optional.

```sh
python3 -B -m unittest discover -s tests
ruff check --no-cache .
ruff format --check --no-cache .
```

## Commits and releases

Use imperative commit subjects. In pull requests, explain behavior changes
and distinguish scripted checks from live trials. Live turns consume quota.
Use a disposable checkout for trials.

Check README examples against `python3 -B . --help`. Keep versions in
`pyproject.toml` and `relay/__init__.py` aligned. The
[Homebrew formula](https://github.com/umeirelles/homebrew-tap/blob/main/Formula/relay.rb)
pins a source commit and checksum. Verify fresh installation, upgrades and
`brew test umeirelles/tap/relay` when updating the formula.
