"""Plain text output works in a terminal, a multiplexer or a pipe."""


def clean(value):
    line = str(value).replace("\n", " ").replace("\t", " ")
    return "".join(x for x in line if x.isprintable())


def say(message):
    print(clean(message), flush=True)


def stream(message):
    for line in message.split("\n"):
        say(line)


def check_text(state):
    if not state.get("check"):
        return "No independent check configured"
    ev = state.get("evidence")
    if state["phase"] in ("review", "done") and isinstance(ev, dict) and ev.get("exit_code") == 0:
        return "Independent check passed"
    if state.get("pending", {}) and state["pending"]["action"] == "check":
        return "Check pending"
    if ev and ev.get("exit_code") and ev["patch"] == state["patch"]:
        return "Last check failed"
    return "Check required"


def badge(state, active):
    if state["phase"] == "done":
        return "APPROVED"
    if state["phase"] == "abandoned":
        return "ABANDONED"
    if state["phase"] == "blocked":
        return "NEEDS INPUT"
    if state.get("paused"):
        return "PAUSED"
    if not active:
        return "INTERRUPTED"
    return (
        {"execute": "WRITING", "check": "CHECKING", "review": "REVIEWING"}[state["phase"]]
        if state.get("pending")
        else "PREPARING"
    )


def next_step(state):
    p = state.get("pending")
    if state["phase"] == "blocked":
        return 'relay resume --answer "your decision"'
    if p and p["action"] in ("execute", "check"):
        return "Inspect the working tree before relay resume --retry"
    return "relay resume"
