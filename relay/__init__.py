"""Relay forwards replies between two existing terminal sessions."""

__version__ = "0.6.1"


class Stop(Exception):
    """A user-facing error that Relay can report without a traceback."""


def say(message: str):
    """Keep terminal output on one line and strip control characters."""
    line = message.replace("\n", " ").replace("\t", " ")
    print("".join(char for char in line if char.isprintable()), flush=True)
