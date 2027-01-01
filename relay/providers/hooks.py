"""Translate native CLI hooks and their responses at the process boundary."""

import fcntl
import json
import os
import re
import sys
import time
from pathlib import Path

from relay.model import Stop, reference

from .registry import SessionKey, SessionRegistry, alive

WAKE = re.compile(r"\brelay-wake-[a-f0-9]{32}\b")


def unwrap(text):
    # Only unwrap a complete matching Claude paste envelope.
    match = re.fullmatch(
        r'\s*<pasted_content id="([\da-f]+)">\n(.*)\n</pasted_content id="\1">\s*', text, re.S
    )
    return match[2] if match else text


def context(message, label):
    return dict(
        systemMessage=f"Relay · {label}",
        hookSpecificOutput=dict(hookEventName="UserPromptSubmit", additionalContext=message),
    )


def submit(registry: SessionRegistry, key: SessionKey, request, prompt):
    notification = "<task-notification>" in prompt
    wake = (
        WAKE.search(prompt)
        if key.provider == "claude" and notification
        else WAKE.fullmatch(prompt.strip())
    )
    marker = wake[0] if wake and (key.provider == "codex" or notification) else None
    if key.provider == "claude":
        prompt = unwrap(prompt)
    try:
        result = registry.submit(key, request, prompt, marker, bool(wake or notification))
        if result is None:
            return {}
        if result.kind == "registered":
            return {"systemMessage": f"Relay · Session {result.label}"}
        if result.kind == "first":
            role, message = registry.first_context(result.label, request)
            return context(message, f"{result.label} · {role}")
        return context(result.message, f"{result.label} · Incoming handoff")
    except Stop as exc:
        return {"decision": "block", "reason": str(exc)}


def event(registry: SessionRegistry, key: SessionKey, data: dict):
    name = data["hook_event_name"]
    request = data.get("turn_id" if key.provider == "codex" else "prompt_id")
    if name == "SessionStart":
        label = registry.register(key, compact=data.get("source") == "compact")
        return {"systemMessage": f"Relay · Session {label}"}
    if name == "UserPromptSubmit":
        return submit(registry, key, request, data.get("prompt", ""))
    if name == "PreToolUse" and registry.reviewing(key):
        return dict(
            hookSpecificOutput=dict(
                hookEventName="PreToolUse",
                permissionDecision="deny",
                permissionDecisionReason="Relay review is read-only. Review the supplied patch without tools.",
            )
        )
    if name == "Stop" and request:
        registry.finish(
            key,
            request,
            data.get("last_assistant_message"),
            background=bool(data.get("background_tasks")),
        )
    if name in ("Interrupt", "StopFailure", "SessionEnd"):
        registry.finish(key, request, closed=name == "SessionEnd")
    return {}


def listen(registry: SessionRegistry, home: Path, key: SessionKey):
    # Claude's asynchronous SessionStart and Stop hooks may overlap. Only one may wake it.
    with (home / ("listener-" + reference(key.native))).open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return 0
        while alive(key.pid) and (home / "hooks.json").exists():
            token = registry.claim_wakeup(key)
            if token:
                print(token, file=sys.stderr)
                return 2
            time.sleep(0.25)
    return 0


def hook(home, root, provider, mode="event"):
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
        if mode == "listen":
            return listen(registry, home, key)
        print(json.dumps(event(registry, key, data)))
    return 0
