"""Observe CLI turns. A session label is the only output shown by these hooks."""

import json
import os
import re
import sys
from pathlib import Path

from .registry import SessionKey, SessionRegistry


def claude_prompt(prompt: str) -> tuple[str, str | None]:
    """Return pasted text or the task ID of a native Claude notification."""
    paste = re.fullmatch(
        r'\s*<pasted_content id="([\da-f]+)">\n(.*)\n</pasted_content id="\1">\s*', prompt, re.S
    )
    if paste:
        return paste[2], None
    text = prompt.lstrip()
    if text.startswith("<task-notification>"):
        task = re.match(r"<task-notification>\s*<task-id>([^<\s]+)</task-id>", text)
        return prompt, task[1] if task else ""
    # A delegated agent can return its report before the matching task notification.
    if text.startswith(("Another Claude session sent a message:", "<agent-message ")):
        agent = re.match(
            r"(?:Another Claude session sent a message:\s*)?"
            r'<agent-message from="([^"\s]+)">\s*\[Subagent hand-back\]',
            text,
        )
        return prompt, agent[1] if agent else ""
    return prompt, None


def event(registry: SessionRegistry, key: SessionKey, data: dict):
    name = data["hook_event_name"]
    request = data.get("turn_id" if key.provider == "codex" else "prompt_id")
    label = None
    if name == "SessionStart":
        label = registry.register(key, compact=data.get("source") == "compact")
    elif name == "UserPromptSubmit":
        prompt = data.get("prompt", "")
        notification = None
        if key.provider == "claude":
            prompt, notification = claude_prompt(prompt)
        label = registry.submit(key, request, prompt, notification=notification)
    elif name == "Stop" and request:
        # A successful turn may have no text. Keep None reserved for failed
        # or interrupted turns in the registry.
        reply = data.get("last_assistant_message")
        tasks = data.get("background_tasks")
        if not tasks:
            registry.finish(key, request, "" if reply is None else reply)
        elif (
            key.provider == "claude"
            and isinstance(tasks, list)
            and all(
                isinstance(task, dict)
                and task.get("status") == "running"
                and isinstance(task.get("id"), str)
                and task["id"]
                for task in tasks
            )
        ):
            registry.finish(key, request, background=[task["id"] for task in tasks])
        else:
            registry.finish(key, request)
    elif name in ("Interrupt", "StopFailure", "SessionEnd"):
        registry.finish(key, request, closed=name == "SessionEnd")
    return {"systemMessage": f"Relay · Session {label}"} if label else {}


def hook(home, root, provider):
    data = json.load(sys.stdin)
    if (
        data.get("agent_id")
        or not data.get("session_id")
        or not (home / "hooks.json").is_file()
        or Path(data["cwd"]).resolve() != root
    ):
        print("{}")
        return 0
    key = SessionKey(provider, data["session_id"], os.getppid())
    with SessionRegistry(home) as registry:
        print(json.dumps(event(registry, key, data)))
    return 0
