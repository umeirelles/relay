"""Explicit, reversible hook installation in a trusted checkout only."""

import json
import os
import shlex
import subprocess
import sys
import tempfile
from hashlib import sha256
from pathlib import Path

from .model import Stop
from .terminal import say
from .workspace import git

FILES = {"claude": ".claude/settings.local.json", "codex": ".codex/hooks.json"}
EVENTS = ("SessionStart", "UserPromptSubmit", "PreToolUse", "Stop", "Interrupt", "SessionEnd")


def configured(provider, home, original):
    root = Path(__file__).resolve().parents[1]
    entry = [str(root)] if root.is_file() or (root / "__main__.py").is_file() else ["-m", "relay"]
    command = "exec " + shlex.join(
        [sys.executable, "-I", "-B", *entry, "_hook", str(home), str(Path.cwd()), provider]
    )
    settings = json.loads(original if original is not None else "{}")
    if not isinstance(settings, dict) or not isinstance(settings.get("hooks", {}), dict):
        raise Stop(f"Invalid hook settings in {FILES[provider]}.")
    hooks = settings.setdefault("hooks", {})
    for event in EVENTS + (("StopFailure",) if provider == "claude" else ()):
        handlers: list[dict[str, str | int | bool]] = [{"type": "command", "command": command}]
        if event == "UserPromptSubmit":
            # A reviewer starting with existing edits waits for the configured check.
            handlers[0]["timeout"] = 86400
        if provider == "claude" and event in ("SessionStart", "Stop"):
            handlers.append(
                dict(type="command", command=command + " listen", asyncRewake=True, timeout=86400)
            )
        groups = hooks.setdefault(event, [])
        if not isinstance(groups, list):
            raise Stop(f"Invalid {event} settings in {FILES[provider]}.")
        groups.append({"hooks": handlers})
    return json.dumps(settings, indent=2, ensure_ascii=False) + "\n"


def replace(path, text):
    if text is None:
        path.unlink(missing_ok=True)
        return
    path.parent.mkdir(exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as temp:
        temp.write(text.encode())
    os.replace(temp.name, path)


def configure(home, action):
    manifest = home / "hooks.json"
    exclude = Path(os.fsdecode(git("rev-parse", "--git-path", "info/exclude").rstrip(b"\n")))
    if exclude.is_symlink():
        raise Stop("Cannot update a symlinked Git exclude file.")
    before = {}
    for provider, filename in FILES.items():
        path = Path(filename)
        if path.is_symlink() or path.parent.is_symlink() or git("ls-files", "--", filename):
            raise Stop(f"Leave tracked or symlinked settings untouched. Cannot configure {filename}.")
        before[provider] = path.read_bytes().decode() if path.exists() else None

    if action == "remove":
        if not manifest.exists():
            raise Stop("No Relay hooks installed in this checkout.")
        saved = json.loads(manifest.read_text())
        for p, text in before.items():
            if text is None or sha256(text.encode()).hexdigest() != saved["installed"][p]:
                raise Stop(
                    f"{FILES[p]} changed since installation. Preserve your edits and remove Relay hooks manually."
                )
        after = saved["before"]
        extra = saved["extra"].encode()
    else:
        if manifest.exists():
            raise Stop("Relay hooks already installed. Run relay hooks remove before reinstalling.")
        after = {p: configured(p, home, text) for p, text in before.items()}
        extra = b""
        for p, filename in FILES.items():
            ignored = subprocess.run(["git", "check-ignore", "-q", "--", filename], check=False)
            if ignored.returncode == 1:
                if before[p] is not None:
                    raise Stop(
                        f"Existing unignored {filename}. Ignore it locally before installing hooks."
                    )
                extra += f"/{filename}\n".encode()
            elif ignored.returncode:
                raise Stop("Could not verify local Git exclusions.")
        if extra:
            extra = b"\n# Relay local hooks\n" + extra

    prior = exclude.read_bytes() if exclude.exists() else None
    try:
        if extra:
            content = prior or b""
            exclude.parent.mkdir(exist_ok=True)
            exclude.write_bytes(
                content + extra if action == "install" else content.replace(extra, b"", 1)
            )
        for p, name in FILES.items():
            replace(Path(name), after[p])
        if action == "install":
            digests = {p: sha256(t.encode()).hexdigest() for p, t in after.items()}
            replace(manifest, json.dumps(dict(before=before, installed=digests, extra=extra.decode())))
        else:
            manifest.unlink()
    except BaseException:
        for p, name in FILES.items():
            replace(Path(name), before[p])
        if extra:
            if prior is None:
                exclude.unlink(missing_ok=True)
            else:
                exclude.write_bytes(prior)
        raise
    if action == "install":
        say(
            "Hooks installed. Launch claude and codex in this checkout root and review any trust prompts."
        )
    else:
        say("Hooks removed. Restart open sessions to unload their configuration.")
