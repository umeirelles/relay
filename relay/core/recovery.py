"""Resume only at a known boundary, with explicit consent for uncertain effects."""

from .model import TERMINAL, Job, RunOptions, Stop


def recover(s: Job, a: RunOptions, inspect, save):
    pending = s["pending"]
    if s["phase"] in TERMINAL:
        raise Stop("This task has already ended.")
    if s["phase"] == "blocked" and not (a.answer or "").strip():
        raise Stop(s["question"] + '  Use relay resume --answer "your decision".')
    if a.answer is not None and s["phase"] != "blocked":
        raise Stop("This task has no pending question.")
    if pending and pending["action"] in ("execute", "check"):
        if not a.retry:
            raise Stop(
                "An unfinished action may have had side effects. Inspect the checkout, then use relay resume --retry."
            )
        key, _ = inspect(expected=False)
        changed = key != s["patch"]
        if changed and (pending["action"] != "execute" or not a.keep_edits):
            raise Stop(
                "Edits found after interruption. Inspect them. Only a writer can resume with --retry --keep-edits."
            )
        note = (
            "Previous action closed by user. Retrying with partial edits."
            if changed
            else "Retry explicitly authorized."
        )
        save("superseded", note, finish=pending["id"], patch=key, paused=True)
    elif a.retry or a.keep_edits:
        raise Stop("There is no interrupted writer or check to retry.")
    else:
        inspect()
        if pending:
            save(
                "superseded",
                "Previous read-only review ended without an accepted result.",
                finish=pending["id"],
                paused=True,
            )
    if s["phase"] == "blocked":
        role = s["blocked_role"]
        save(
            "answered",
            a.answer.strip(),
            phase="review" if role == "reviewer" else "execute",
            question="",
            reason="",
            paused=False,
        )
    elif a.action == "resume":
        save("resumed", "Restoring saved evidence in new provider sessions", paused=False, reason="")
