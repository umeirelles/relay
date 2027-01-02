# Relay

Relay connects two existing Codex or Claude Code chats in one Git checkout.
**Pick the reviewer first and the implementer second.** Both can use the same
CLI. Relay forwards final replies verbatim and preserves each chat’s tools,
permissions and history.

## Install

Use Herdr with the agents you already sign in to. Relay needs no separate login.

- **Current preview** on macOS or Linux with Git and Python 3.11+ — `pipx install git+https://github.com/umeirelles/relay.git`
- **Homebrew** on macOS or Linux — `brew install umeirelles/tap/relay`

Check `relay --version`. These instructions cover 0.5.1. If Homebrew still
provides 0.5.0, use the preview or run `python3 /path/to/relay-05` from source.

## Connect two chats

1. Check `herdr integration status`. Enable the integrations you need with
   `herdr integration install codex` or `herdr integration install claude`.
2. In a third pane at the project root, run `relay`. On first use, review
   the prompt to install local hooks. Leave the picker open.
3. Use **↑/↓** and **Enter** to choose the reviewer, then the implementer.
   The picker refreshes automatically and skips busy chats. Press **y** to
   connect, **←** to go back or **q** to cancel.

If a chat is missing, check its hook permissions and reopen it at the same
project root with `claude --resume` or `codex --no-daemon resume`. For new
chats, start `claude` or `codex --no-daemon` in each agent pane.

## Start a review

Type in either chat or use `--message` to start with the reviewer.
`--reviewer` filters the picker. After setup, two IDs bypass the picker
and confirmation.

```sh
relay --reviewer codex --message "Plan the change, ask Claude to implement it, then review."
relay B1 A2   # Codex reviews, Claude implements
relay A2 B1   # Claude reviews, Codex implements
relay B1 B2   # Codex reviews Codex
relay A1 A2   # Claude reviews Claude
```

## While linked

Talk privately to the reviewer while the implementer works. If a report arrives
mid-conversation, Relay waits, delivers it to the reviewer, then forwards the
review automatically. Keep Claude’s prompt clear for delivery.

| In the Relay pane | Action |
|---|---|
| **s + Enter** | Send the latest private reviewer reply now, or retry a held reply when prompted. |
| **Enter** | Pause forwarding or discard a held reply. |
| **Ctrl+C** | Disconnect and leave both chats open. |

To prevent acknowledgment loops, ask the reviewer to end with `RELAY_PAUSE`
alone on the last line. That reply stays local. Type in either idle chat to
resume. Live turns share messages with providers and consume quota.

After disconnecting, run `relay remove` to restore the previous hook settings.
