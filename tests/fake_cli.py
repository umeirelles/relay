"""Offline Codex and Claude stand-ins. The test runner puts two copies on a private PATH."""

import json
import os
import subprocess
import sys
import time
from pathlib import Path

from relay.demo.simulator import responses

name = Path(sys.argv[0]).name
args = sys.argv[1:]
case = os.environ.get("RELAY_CASE", "normal")
if "--version" in args:
    print(name, "simulated")
    sys.exit(0)
if args[:2] == ["login", "status"]:
    sys.exit(0)
if args[:2] == ["auth", "status"]:
    print(json.dumps({"loggedIn": case != "signed_out"}))
    sys.exit(0)


def argument(flag):
    return args[args.index(flag) + 1]


def respond(prompt, review, count):
    calls = Path(".git/calls")
    previous = calls.read_text().splitlines() if calls.exists() else []
    n = sum(" execute " in line for line in previous) + int(not review)
    with calls.open("a") as stream:
        print(name, "review" if review else "execute", n, file=stream)
    with Path(".git/prompts").open("a") as stream:
        print(json.dumps(dict(name=name, text=prompt)), file=stream)
    if count == 1:
        assert ("You are the read-only reviewer." if review else "You are the executor.") in prompt
    else:
        assert "Work together on this task" not in prompt
    if (case == "hold_writer" and not review) or (case == "hold_reviewer" and review):
        if not review:
            Path("mean.py").write_text("def mean(xs):\n    return sum(xs) / len(xs)\n")
        Path(".git/waiting").touch()
        time.sleep(2)
    if case == "timeout":
        time.sleep(30)
    if case == "fail":
        sys.exit(7)
    if case == "bad_json" and review:
        print("APPROVED")
        sys.exit(0)
    if case == "question" and n > 1:
        assert "Use zero." in prompt

    target = Path("mean.py")
    request = "What should we do for the empty list?\n\nI think 0 fits here. Você concorda?"
    opinion = "Yes, return 0 for an empty list.\nKeep the public name."
    note = f"Implementation {n} ready for inspection."
    feedback = "The empty list causes a division by zero.\n\nCould you return 0?"
    if not review:
        if case == "blocked" or (case == "question" and n == 1):
            return "Need a decision about empty lists.\nBLOCKED"
        if case == "writer_approval":
            return "All done.\nAPPROVED"
        if case == "failed_writer":
            target.write_text("def mean(xs):\n    return 0\n")
            return "I ran out of disk space.\nFAILED"
        if case == "talk" and n == 1:
            return request
        if case == "talk":
            assert opinion in prompt
        if case == "check" and n > 1:
            assert "empty list fails" in prompt and "User check exited 1" in prompt
        if case == "normal" and n > 1:
            assert feedback in prompt
        if case == "recovered":
            assert "sum(xs)" in prompt
        if case == "debate" and n > 1:
            assert "empty list" in prompt
            return f"The existing guard already handles it. See line 2, round {n}."
        if case != "empty":
            fixed = n > 1 or case == "debate"
            target.write_text(
                "def mean(xs):\n    return sum(xs) / len(xs)"
                + (" if xs else 0" if fixed else "")
                + "\n"
            )
            Path("new file.md").write_text("Review the new documentation.\n")
            Path("obsolete").unlink(missing_ok=True)
        if case == "stage":
            subprocess.run(["git", "add", "mean.py"], check=True)
        if case == "binary":
            Path("image.bin").write_bytes(b"\0x\0")
        return note

    if case == "talk" and n == 1:
        assert request in prompt and "diff --git" not in prompt
        return opinion
    if case == "empty":
        return "APPROVED"
    if case == "failed_reviewer":
        return "I could not read the fixture.\nFAILED"
    if case == "debate" and n > 1:
        assert "existing guard" in prompt and "diff --git" not in prompt
        if n == 3:
            return "You're right, the guard covers it.\nAPPROVED"
    else:
        assert note in prompt
        if count == 1 or (n == 2 and case != "stalled"):
            assert "diff --git a/new file.md" in prompt and "deleted file mode" in prompt
    if case == "check" and n == 1:
        assert "empty list fails" in prompt and "User check exited 1" in prompt
        return "The check confirms the empty list problem. Could you fix it?"
    if case == "check":
        assert "User check exited 0" in prompt and "verified" in prompt
    if case == "mutate":
        target.write_text("Reviewer changed the implementation.\n")
    if case == "contradiction":
        return "Please stop.\nBLOCKED\nAPPROVED"
    if case == "duplicate":
        return "Looks fine.\nAPPROVED\nAPPROVED"
    if case == "blocked_review":
        return "Which convention should I review against?\nBLOCKED"
    if case == "invalid":
        return "I would call this APPROVED in prose."
    if case == "code_only":
        return "Example output\n" + chr(96) * 3 + "\nAPPROVED"
    if case in ("stalled", "debate") or (n == 1 and case in ("normal", "three")):
        return feedback
    if case == "three" and n == 2:
        return "Could you explain the empty list case?"
    if case == "normal":
        assert "if xs else 0" in prompt
    return "Verified the requested behavior.\nAPPROVED"


if name == "claude":
    assert "--restricted" in args and "--strict-mcp-config" in args
    assert argument("--disallowedTools") == "mcp__*"
    assert "--json-schema" not in args
    if argument("--permission-mode") == "dontAsk":
        assert set(argument("--tools").split(",")) == {"Read", "Glob", "Grep"}
else:
    assert args[0] == "app-server"


def perturb(review, frames):
    """Inject bad provider behavior only in the test executables."""
    if not review:
        return frames
    first = frames[0]
    if name == "claude" and first.get("type") == "result":
        if case == "claude_error":
            first["is_error"] = True
        if case == "missing":
            del first["result"]
        if case in ("nonterminal", "truncated"):
            first["stop_reason"] = "tool_use" if case == "nonterminal" else "max_tokens"
        if case == "noid":
            del first["user_message_uuids"]
        if case == "late":
            return [dict(first, user_message_uuids=["stale-id"]), dict(first, is_error=True)]
    if name == "codex" and "sandbox" in first["result"] and case == "writable":
        first["result"]["sandbox"]["type"] = "workspaceWrite"
    if len(frames) == 3:
        _, item, done = frames
        if case == "interrupted":
            done["params"]["turn"]["status"] = "interrupted"
        if case == "commentary":
            item["params"]["item"]["phase"] = "commentary"
        if case == "two_finals":
            return [first, item, item, done]
        if case == "early":
            return [item, done, first]
        if case == "child":
            child_item = dict(item, params=dict(item["params"], threadId="child"))
            child_done = dict(
                done, params=dict(done["params"], threadId="child", turn=dict(done["params"]["turn"]))
            )
            done["params"]["turn"]["status"] = "failed"
            return [first, child_item, child_done, item, done]
    return frames


for review, frames in responses(name, args, respond):
    for frame in perturb(review, frames):
        print(json.dumps(frame), flush=True)
