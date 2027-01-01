"""Setup for a disposable offline run."""

import json
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

from relay.model import Stop
from relay.workspace import git


def demo(args, dispatch, say):
    """Use bundled protocol simulators only, with a private Git repo and home."""
    entry = Path(__file__).resolve().parents[1]
    command = [str(entry)] if entry.is_file() or (entry / "__main__.py").is_file() else ["-m", "relay"]
    simulator = [sys.executable, "-I", "-B", *command, "_simulate", "fast" if args.fast else "paced"]
    say("OFFLINE DEMO    /    simulated providers and a temporary Git checkout")
    git_bin = shutil.which("git")
    if not git_bin:
        raise Stop("Install Git to run the demo.")
    original = Path.cwd()
    environment = dict(os.environ)
    with tempfile.TemporaryDirectory(prefix="relay-demo-") as tmp:
        try:
            os.environ.clear()
            os.environ.update(
                HOME=tmp,
                PATH=str(Path(git_bin).parent) + os.pathsep + os.defpath,
                TMPDIR=tmp,
                GIT_CONFIG_NOSYSTEM="1",
                GIT_CONFIG_GLOBAL=os.devnull,
                LANG="en_US.UTF-8",
            )
            repo = Path(tmp) / "arithmetic"
            repo.mkdir()
            os.chdir(repo)
            git("init", "-q")
            Path("mean.py").write_text("def mean(xs):\n    pass\n", encoding="utf-8")
            git("add", "mean.py")
            git(
                "-c",
                "core.hooksPath=/dev/null",
                "-c",
                "commit.gpgsign=false",
                "-c",
                "user.name=Relay",
                "-c",
                "user.email=offline@example.invalid",
                "commit",
                "-qm",
                "demo",
            )
            args.action = args.writer
            args.task = "Implement the arithmetic mean. Return zero for an empty list."
            args.repo = repo
            args.check = None
            args.rounds, args.timeout = 3, 30
            args.claude_model = args.codex_model = None
            dispatch(args, simulator)
        finally:
            os.chdir(original)
            os.environ.clear()
            os.environ.update(environment)


def responses(program, flags, respond):
    """Yield one batch of native events per request. Tests can interrupt or reorder them."""
    claude = program == "claude"
    session = flags[flags.index("--session-id") + 1] if claude else f"demo-{os.getpid()}"
    review = claude and flags[flags.index("--permission-mode") + 1] == "dontAsk"
    count = 0
    for raw in sys.stdin:
        frame = json.loads(raw)
        if claude:
            if frame["type"] == "control_request":
                response = dict(request_id=frame["request_id"], subtype="success")
                yield review, [dict(type="control_response", response=response)]
                continue
            assert frame["session_id"] == session
            count += 1
            answer = respond(frame["message"]["content"], review, count)
            yield (
                review,
                [
                    dict(
                        type="result",
                        session_id=session,
                        user_message_uuids=[frame["uuid"]],
                        subtype="success",
                        is_error=False,
                        result=answer,
                    )
                ],
            )
            continue

        method, params = frame["method"], frame["params"]
        if method == "initialized":
            continue
        rid = frame["id"]
        if method == "thread/start":
            review = params["sandbox"] == "read-only"
            assert params["approvalPolicy"] == "never"
            result = dict(
                thread=dict(id=session),
                approvalPolicy="never",
                sandbox=dict(type="readOnly" if review else "workspaceWrite", networkAccess=False),
            )
        elif method == "turn/start":
            assert params["threadId"] == session and "outputSchema" not in params
            count += 1
            answer = respond(params["input"][0]["text"], review, count)
            turn = f"T{count}"
            item = dict(type="agentMessage", phase="final_answer", text=answer)
            yield (
                review,
                [
                    dict(id=rid, result={"turn": {"id": turn}}),
                    dict(
                        method="item/completed", params=dict(threadId=session, turnId=turn, item=item)
                    ),
                    dict(
                        method="turn/completed",
                        params=dict(threadId=session, turn=dict(id=turn, status="completed")),
                    ),
                ],
            )
            continue
        elif method in ("initialize", "mcpServerStatus/list"):
            result = {} if method == "initialize" else {"data": []}
        else:
            raise RuntimeError(f"Unexpected method {method}")
        yield review, [dict(id=rid, result=result)]


def simulate(pace, program, flags):
    if not (Path(".git") / "relay-05").is_dir() or not Path.cwd().parent.name.startswith("relay-demo-"):
        raise SystemExit("Expected the temporary demo checkout.")

    question = "I added the calculation. Can you check the edge cases?"
    feedback = "An empty list still divides by zero. Could you return 0 there?"
    fix = "I added the guard before the division. Can you take another look?"

    def reply(prompt, review, count):
        if pace != "fast":
            time.sleep(1)
        if count > 2 or (count == 1) != ("Implement the arithmetic mean." in prompt):
            raise RuntimeError("Unexpected session restart or repeated task.")
        if review:
            if (question if count == 1 else fix) not in prompt:
                raise RuntimeError("Missing executor message.")
            if count == 1:
                return feedback
            if "if xs else 0" not in prompt:
                raise RuntimeError("Missing patch.")
            return "The guard handles empty lists and preserves the calculation for other inputs.\nAPPROVED"
        if count == 2 and feedback not in prompt:
            raise RuntimeError("Missing reviewer message.")
        guard = " if xs else 0" if count == 2 else ""
        Path("mean.py").write_text(f"def mean(xs):\n    return sum(xs) / len(xs){guard}\n")
        return question if count == 1 else fix

    for _, frames in responses(program, flags, reply):
        for frame in frames:
            print(json.dumps(frame), flush=True)
