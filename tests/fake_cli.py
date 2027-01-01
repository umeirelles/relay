"""Offline Codex and Claude stand-ins. The test runner puts two copies on a private PATH."""

import json
import os
import sys
import time
from pathlib import Path

from relay.demo import responses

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
        print(json.dumps(prompt), file=stream)
    if count == 1:
        assert ("You are the read-only reviewer." if review else "You are the executor.") in prompt
    else:
        assert "Work together on this task" not in prompt
    if (case == "hold_writer" and not review) or (case == "hold_reviewer" and review):
        if not review:
            Path("mean.py").write_text("def mean(xs):\n    return sum(xs) / len(xs)\n")
        waiting = Path(".git/waiting")
        waiting.touch()
        deadline = time.monotonic() + 15
        while waiting.exists() and time.monotonic() < deadline:
            time.sleep(0.03)
        sys.exit(0)
    if case == "timeout":
        time.sleep(30)
    if case == "fail":
        sys.exit(7)
    if case == "bad_json" and review:
        print("APPROVED")
        sys.exit(0)

    target = Path("mean.py")
    request = "What should we do for the empty list?\n\nI think 0 fits here. Você concorda?"
    opinion = "Yes, return 0 for an empty list.\nKeep the public name."
    note = f"Implementation {n} ready for inspection."
    feedback = "The empty list causes a division by zero.\n\nCould you return 0?"
    if not review:
        if case == "question" and n == 1:
            return "Need a decision about empty lists.\nBLOCKED"
        if case == "failed_writer":
            target.write_text("def mean(xs):\n    return 0\n")
            return "I ran out of disk space.\nFAILED"
        if case == "talk" and n == 1:
            return request
        if case == "debate" and n > 1:
            return f"The existing guard already handles it. See line 2, round {n}."
        fixed = n > 1 or case == "debate"
        target.write_text(
            "def mean(xs):\n    return sum(xs) / len(xs)" + (" if xs else 0" if fixed else "") + "\n"
        )
        Path("new file.md").write_text("Review the new documentation.\n")
        Path("obsolete").unlink(missing_ok=True)
        return note

    if case == "talk" and n == 1:
        return opinion
    if case == "failed_reviewer":
        return "I could not read the fixture.\nFAILED"
    if case == "debate" and n == 3:
        return "You're right, the guard covers it.\nAPPROVED"
    if case == "mutate":
        target.write_text("Reviewer changed the implementation.\n")
    if case == "contradiction":
        return "Please stop.\nBLOCKED\nAPPROVED"
    if case == "blocked_review":
        return "Which convention should I review against?\nBLOCKED"
    if case == "debate" or (case == "normal" and n == 1) or (case == "three" and n <= 2):
        return feedback
    return "Verified the requested behavior.\nAPPROVED"


if name == "claude":
    assert "--restricted" in args and "--strict-mcp-config" in args
    assert argument("--disallowedTools") == "mcp__*"
    assert "--json-schema" not in args
    if argument("--permission-mode") == "dontAsk":
        assert set(argument("--tools").split(",")) == {"Read", "Glob", "Grep"}
else:
    assert args[0] == "app-server"


for review, frames in responses(name, args, respond):
    for frame in frames:
        if case == "writable" and review and "sandbox" in frame.get("result", {}):
            frame["result"]["sandbox"]["type"] = "workspaceWrite"
        print(json.dumps(frame), flush=True)
