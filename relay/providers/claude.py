"""Claude turn correlation and process configuration."""

import uuid

from relay.core.model import Stop

from .stdio import Session


class Claude(Session):
    program = "claude"

    def flags(self):
        self.session = str(uuid.uuid4())
        tools = "Read,Glob,Grep" + (",Edit,Write" if self.writing else "")
        return [
            "-p",
            "--verbose",
            "--input-format",
            "stream-json",
            "--output-format",
            "stream-json",
            "--session-id",
            self.session,
            "--no-session-persistence",
            "--restricted",
            "--strict-mcp-config",
            "--disable-slash-commands",
            "--disallowedTools",
            "mcp__*",
            "--tools",
            tools,
            "--permission-mode",
            "acceptEdits" if self.writing else "dontAsk",
            "--permission-prompts",
            "none",
        ] + (["--model", self.model] if self.model else [])

    async def control(self, name):
        rid = str(uuid.uuid4())
        await self.send({"type": "control_request", "request_id": rid, "request": {"subtype": name}})
        while True:
            event = await self.read()
            if event.get("type") == "control_request":
                raise Stop("Claude requested an interactive action. No permission granted.")
            if event.get("type") == "control_response" and event["response"].get("request_id") == rid:
                if event["response"].get("subtype") != "success":
                    raise Stop(f"Claude refused {name}.")
                return

    async def initialize(self):
        await self.control("initialize")

    async def turn(self, prompt):
        rid = str(uuid.uuid4())
        await self.send(
            {
                "type": "user",
                "uuid": rid,
                "session_id": self.session,
                "parent_tool_use_id": None,
                "message": {"role": "user", "content": prompt},
            }
        )
        while True:
            event = await self.read()
            if event.get("type") == "control_request":
                raise Stop("Claude requested an interactive action. No permission granted.")
            if event.get("type") != "result" or event.get("session_id") != self.session:
                continue
            ids = event.get("user_message_uuids")
            if ids is None and event.get("user_message_uuid") is not None:
                ids = [event["user_message_uuid"]]
            if not isinstance(ids, list) or not ids:
                raise Stop("Claude supplied no message ID. Cannot verify this response.")
            if rid not in ids:
                continue
            if ids != [rid] or event.get("is_error") is not False or event.get("subtype") != "success":
                raise Stop("Claude returned an ambiguous or unsuccessful result.")
            if event.get("stop_reason") not in (None, "end_turn"):
                raise Stop("Claude turn ended early.")
            if not isinstance(event.get("result"), str):
                raise Stop("Missing Claude final text.")
            return event["result"], rid
