"""Submit one message to an existing Codex thread."""

import asyncio
import json
import uuid

from relay import Stop, __version__


async def queue_message(thread: str, message: str, timeout: float):
    """Use the native queue over stdin so private replies never appear in process arguments."""
    params = dict(
        threadId=thread,
        clientUserMessageId=str(uuid.uuid4()),
        input=[dict(type="text", text=message)],
    )
    init = dict(
        clientInfo=dict(name="relay", version=__version__), capabilities=dict(experimentalApi=True)
    )
    frames = (
        dict(id=1, method="initialize", params=init),
        dict(method="initialized", params={}),
        dict(id=2, method="thread/queue/add", params=params),
    )
    process = await asyncio.create_subprocess_exec(
        "codex",
        "app-server",
        "--stdio",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        limit=8 * 1024 * 1024,
    )
    try:
        async with asyncio.timeout(timeout):
            assert process.stdin and process.stdout
            for frame in frames:
                process.stdin.write(json.dumps(frame).encode() + b"\n")
            await process.stdin.drain()
            async for line in process.stdout:
                response = json.loads(line)
                if "error" in response:
                    error = response["error"]
                    if (
                        response.get("id") == 2
                        and isinstance(error, dict)
                        and "no rollout found for thread id" in str(error.get("message"))
                    ):
                        raise Stop("Codex has no saved thread. Message not queued. Start in Codex.")
                    break
                if response.get("id") == 2:
                    queued = response.get("result", {}).get("queuedSubmission", {})
                    if queued.get("clientUserMessageId") == params["clientUserMessageId"]:
                        return
                    break
        raise Stop("Codex could not queue the message. Check support for thread/queue/add.")
    except TimeoutError as exc:
        raise Stop("Timed out waiting for Codex to queue the message.") from exc
    finally:
        if process.stdin:
            process.stdin.close()
        try:
            await asyncio.wait_for(process.communicate(), 1)
        except TimeoutError:
            process.kill()
            await process.communicate()
