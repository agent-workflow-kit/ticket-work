"""ticket-work: Own the lifecycle of a worked ticket: claim, transition, launch an implement
agent, link the PR, and follow it to done."""

from importlib.metadata import PackageNotFoundError, version

try:
    __version__ = version("ticket-work")
except PackageNotFoundError:  # running from a source tree that was never installed
    __version__ = "0.0.0"
