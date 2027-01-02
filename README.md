# Relay

Relay forwards final replies between two Codex or Claude Code chats in Herdr.
Both keep their tools, permissions and history. Either CLI can play either role.

## Install

Install Relay 0.5.1 with Homebrew on macOS or Linux.

```sh
brew update
brew install umeirelles/tap/relay
relay --version
```

For pipx with Git and Python 3.11+, run
`pipx install git+https://github.com/umeirelles/relay.git`.

Relay uses your existing CLI logins. Check `herdr integration status` and
enable missing integrations with `herdr integration install codex` or
`herdr integration install claude`.

## Connect two chats

1. At the same Git project root, use two existing Herdr chats or start
   new ones with `claude` or `codex --no-daemon`.
2. Run `relay` in a third pane there. On first use, review the prompt to
   install local hooks. The picker refreshes as chats register.
3. Use **↑/↓** and **Enter** to select the **reviewer first**, then the
   **implementer**. Press **y** to connect, **←** to go back or **q** to cancel.

Only idle chats are selectable. If a chat is missing, check its hook permissions
and resume it at the project root with `claude --resume` or `codex --no-daemon resume`.

## Start a review

Start in either chat or send `--message` to the reviewer. `--reviewer` filters
the picker. After setup, two IDs skip selection and confirmation.

```sh
relay --reviewer codex --message "Plan the change, ask Claude to implement it, then review."
relay B1 A2   # Codex reviews, Claude implements
relay A2 B1   # Claude reviews, Codex implements
relay B1 B2   # Codex reviews Codex
relay A1 A2   # Claude reviews Claude
```

## While linked

Talk privately to the reviewer while the implementer works. Relay delivers
the report when the reviewer is ready, then forwards the review automatically.
Keep Claude’s prompt clear for delivery.

| In the Relay pane | Action |
|---|---|
| **s + Enter** | Send the latest private reviewer reply now, or retry a held reply when prompted. |
| **Enter** | Pause forwarding or discard a held reply. |
| **Ctrl+C** | Disconnect and leave both chats open. |

To prevent loops, ask the reviewer to end with `RELAY_PAUSE` on its own line.
That reply stays local. Type in either idle chat to resume. Live turns share
messages with providers and consume quota.

## Upgrade or remove hooks

To upgrade from 0.5.0, disconnect with **Ctrl+C**, then run `brew update`
and `brew upgrade umeirelles/tap/relay`. In each checkout with old hooks,
run `relay remove`, then `relay` to install the new hooks. Reopen the chats.

Before uninstalling, run `relay remove` in each configured checkout. This
restores previous settings and preserves chat history, including earlier instructions.
