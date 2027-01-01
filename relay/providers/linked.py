"""Deliver turns to a fixed selection without taking ownership of the two CLIs."""

import subprocess
import uuid

from relay.model import Receipt, Stop

from .registry import Selection, SessionRegistry


class LinkedPair:
    def __init__(
        self, registry: SessionRegistry, selection: Selection, timeout: float, *, native_prompt: bool
    ):
        self.registry = registry
        self.selection = selection
        self.timeout = timeout
        self.sessions: list[dict] = [member.diagnostics() for member in selection.members]
        self.native_prompt = native_prompt

    def send(self, name: str, prompt: str) -> tuple[str, Receipt]:
        member = self.selection.for_provider(name)
        if member == self.selection.reviewer:
            prompt = "Work from the supplied context without using tools.\n" + prompt
        if self.native_prompt:
            self.registry.dispatch(member, prompt, None)
            self.native_prompt = False
        else:
            token = "relay-wake-" + uuid.uuid4().hex
            self.registry.dispatch(member, prompt, token)
            if name == "codex":
                # The submit hook supplies the private prompt. Only queue a one-use marker.
                result = subprocess.run(
                    ["codex", "queue", "--thread", member.native, "--message", token],
                    capture_output=True,
                    timeout=min(self.timeout, 15),
                )
                if result.returncode:
                    raise Stop("Codex could not queue this handoff. Check codex queue --help.")
        return self.registry.reply(member, self.timeout)

    def failure_details(self, action):
        return {}

    def __enter__(self):
        return self

    def __exit__(self, kind, exc, tb):
        # Detach before the coordinator's final patch verification.
        if not self.registry.detach() and exc is None:
            raise Stop("Link interrupted before approval.")
