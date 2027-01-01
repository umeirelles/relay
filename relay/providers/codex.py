"""Codex turn correlation and process configuration."""

import uuid
from collections import deque
from pathlib import Path

from relay import __version__
from relay.model import Stop

from .session import Session, identity


class Codex(Session):
    program = "codex"

    def flags(self):
        return [
            "app-server",
            "--stdio",
            "-c",
            'web_search="disabled"',
            "-c",
            "agents.enabled=false",
            "-c",
            "features.multi_agent_v2=false",
            "-c",
            "features.hooks=false",
        ]

    async def rpc(self, method, params, early=None):
        request_id = str(uuid.uuid4())
        if method == "turn/start":
            self._request = request_id
        await self.send({"id": request_id, "method": method, "params": params})
        while True:
            frame = await self.read()
            if "method" in frame and "id" in frame:
                raise Stop("Codex requested an interactive action. No permission granted.")
            if frame.get("id") == request_id:
                if "error" in frame or not isinstance(frame.get("result"), dict):
                    raise Stop(f"Codex rejected {method}. Check local CLI compatibility and login.")
                return frame["result"]
            if early is not None and frame.get("method") in ("item/completed", "turn/completed"):
                if len(early) >= 256:
                    raise Stop("Too many early Codex events.")
                early.append(frame)

    async def initialize(self):
        await self.rpc("initialize", {"clientInfo": {"name": "relay", "version": __version__}})
        await self.send({"method": "initialized", "params": {}})
        params = dict(
            cwd=str(Path.cwd()),
            approvalPolicy="never",
            ephemeral=True,
            sandbox="workspace-write" if self.writing else "read-only",
        )
        if self.model:
            params["model"] = self.model
        result = await self.rpc("thread/start", params)
        self._session = identity(result["thread"]["id"], "Codex thread ID")
        sandbox = result.get("sandbox", {})
        if (
            sandbox.get("type") != ("workspaceWrite" if self.writing else "readOnly")
            or result.get("approvalPolicy") != "never"
            or sandbox.get("networkAccess")
        ):
            raise Stop("Codex did not confirm the requested sandbox and approval policy.")
        if not self.writing:
            servers = await self.rpc("mcpServerStatus/list", {"threadId": self._session})
            if servers.get("data") != [] or servers.get("nextCursor"):
                raise Stop("Codex reviewer has external MCP servers. Use an isolated CLI profile.")

    async def _turn(self, prompt):
        # Completion events can arrive before turn/start returns the ID needed to match them.
        early: deque[dict] = deque()
        response = await self.rpc(
            "turn/start",
            {
                "threadId": self._session,
                "input": [{"type": "text", "text": prompt}],
            },
            early,
        )
        turn_id = identity(response["turn"]["id"], "Codex turn ID")
        self._request = turn_id
        answer = None
        has_final = False
        while True:
            frame = early.popleft() if early else await self.read()
            if "method" in frame and "id" in frame:
                raise Stop("Codex requested an interactive action. No permission granted.")
            data = frame.get("params", {})
            if data.get("threadId") != self._session:
                continue
            method = frame.get("method")
            if method == "item/completed" and data.get("turnId") == turn_id:
                item = data["item"]
                if item.get("type") != "agentMessage":
                    continue
                if item.get("phase") == "final_answer":
                    if has_final:
                        raise Stop("Codex returned competing final answers. No handoff.")
                    answer = item.get("text")
                    has_final = True
                elif item.get("phase") is None and not has_final:
                    answer = item.get("text")
            # A turn can still fail or be cancelled after its final message arrives.
            if method == "turn/completed" and data["turn"].get("id") == turn_id:
                done = data["turn"]
                if (
                    done.get("status") != "completed"
                    or done.get("error")
                    or done.get("rootTurnId") not in (None, turn_id)
                ):
                    raise Stop("Codex turn incomplete or interrupted. No handoff.")
                if not isinstance(answer, str):
                    raise Stop("Codex returned no final answer.")
                return answer, turn_id
