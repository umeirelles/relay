"""CLI discovery and login checks without starting a model."""

import json
import os
import shutil
import subprocess as sp


def doctor(say, *, diagnostics=True):
    """Check credentials locally without printing account details or starting a model."""
    ok = True
    for agent, login in (("codex", ["login", "status"]), ("claude", ["auth", "status", "--json"])):
        if not shutil.which(agent):
            say(f"  {agent:<8} missing from PATH")
            ok = False
            continue
        auth = sp.run([agent, *login], text=True, capture_output=True, timeout=20)
        ready = auth.returncode == 0
        if agent == "claude":
            try:
                ready = ready and json.loads(auth.stdout).get("loggedIn") is True
            except (ValueError, AttributeError):
                ready = False
        else:
            ready = ready or bool(os.environ.get("CODEX_API_KEY"))
        instruction = "codex login" if agent == "codex" else "claude auth login"
        status = "ready" if ready else f"login unverified. Check with {instruction}"
        if diagnostics:
            version = sp.run([agent, "--version"], text=True, capture_output=True, timeout=20)
            say(f"  {agent:<8} {version.stdout.strip()}  ·  {status}")
        elif not ready:
            say(f"  {agent}   {status}")
        ok &= ready
    return ok
