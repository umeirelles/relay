# Relay

Link two Claude Code or Codex chats in any terminal. Either CLI can review
or implement, including two sessions of the same CLI.

## Install

Install once with Homebrew on macOS or Linux.

```sh
brew install umeirelles/tap/relay
relay --version
```

From source, use `pipx install .` with Git and Python 3.11+.

From 0.5.x, disconnect and run `relay remove` in each affected checkout.
Then run `brew update` and `brew upgrade umeirelles/tap/relay`.

## Connect

1. Run `relay` at the Git project root. Review the local hooks on first use.
   Each checkout can run its own pair.
2. Open two chats there with `claude` or `codex`. For existing chats, check
   `/hooks`. If a chat is missing, resume it with `claude --resume` or
   `codex resume`. Codex may need one normal prompt after hook approval.
3. Use **↑/↓** to highlight a chat. Press **Enter** when ready to select
   the **reviewer**, then the **implementer**. Confirm with **y**.

Start in either chat or use `--message` to prompt the reviewer. Relay forwards
the entire final reply unchanged. After setup, two IDs skip the picker and
confirmation.

```sh
relay --reviewer codex --message "Plan the fix, ask Claude to implement it, then review."
relay B1 A2    # Codex reviews Claude
relay A2 A1    # Claude reviews Claude
```

## While linked

Talk privately to the reviewer while the implementer works. Relay delivers
the report when the reviewer is free, then forwards the review automatically.
Live turns use your CLI accounts and quota.

| Relay terminal | Action |
|---|---|
| **s + Enter** | Send the latest private reviewer reply, or retry a held reply when prompted. |
| **Enter** | Pause forwarding or discard an unsent reply. |
| **Ctrl+C** | Disconnect and leave both chats open. |

Ask the reviewer to end with `RELAY_PAUSE` alone on the last line when done.
That reply stays local. When forwarding pauses, the same pair stays selected.
Once both chats are idle, type in either one. **Forwarding resumed** shows
which chat is active.

## Delivery

- **Codex** uses its native queue. If a new chat has no saved thread,
  type your first prompt directly in Codex. For ambiguous sessions, use
  separate `codex --no-daemon` processes.
- **Claude** uses its [peer inbox](https://code.claude.com/docs/en/cross-session-messaging#the-sessions-inbox-socket).
  Claude Code labels incoming replies as messages from another Claude session,
  even when Codex wrote them. It adds a notice explaining that peer messages
  cannot approve permission prompts. Check **Peer address** in `/status`.
  Pausing cannot recall a pending message. The [message format](https://github.com/anthropics/claude-code/issues/103048)
  is undocumented and may change.

Run `relay log` in the same checkout for the last 200 local events,
including pause reasons. Logs exclude message text and private exchanges.

Run `relay remove` in each configured checkout before uninstalling.
