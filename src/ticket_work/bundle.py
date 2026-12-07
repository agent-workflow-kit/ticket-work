"""The bundled plugin: where it is and how its skill marker is read (docs/interface.md, Slot
contract, Bundle).

The plugin ships inside the package (``ticket_work/plugin``). The marker reference file holds one
line that matches the prompt builder's marker grammar; the same string goes to ``Facts`` and to
``validate_artifact``. The reader is pure apart from reading that one file and tolerates any
contents: it raises ``BundleError`` and never anything else for a hostile file.
"""

from __future__ import annotations

import os
import stat
from importlib import resources
from pathlib import Path
from typing import Final

from ticket_work.prompt import _MARKER_RE

PLUGIN_NAME: Final = "ticket-work"
SKILL_NAME: Final = "implement-ticket"
MARKER_RELPATH: Final = Path("skills") / SKILL_NAME / "references" / "marker.md"
_MANIFEST_RELPATH: Final = Path(".claude-plugin") / "plugin.json"
PROFILE_RELPATH: Final = Path("profiles") / "implement.json"
# One marker is at most 256 characters; a file far larger than that is not a marker file.
MAX_MARKER_FILE_BYTES: Final = 1024


class BundleError(Exception):
    """The bundled plugin is unusable; ``reason`` is a short word and never carries file text."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def plugin_dir() -> Path:
    """The bundled plugin directory: ``importlib.resources.files('ticket_work') / 'plugin'`` in an
    installed wheel, the repository's ``plugin/`` in a source checkout."""
    packaged = Path(str(resources.files("ticket_work") / "plugin"))
    source = Path(__file__).resolve().parent.parent.parent / "plugin"
    for candidate in (packaged, source):
        if (candidate / _MANIFEST_RELPATH).is_file():
            return candidate
    raise BundleError("plugin_missing")


def profile_path(plugin: Path | None = None) -> Path:
    return (plugin if plugin is not None else plugin_dir()) / PROFILE_RELPATH


def parse_marker(data: bytes) -> str:
    """The marker in the bytes of a reference file: UTF-8, one line, at most one trailing
    newline, matching ``[A-Za-z0-9._:-]{1,256}``. Anything else raises ``BundleError``."""
    if len(data) > MAX_MARKER_FILE_BYTES:
        raise BundleError("marker_too_large")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise BundleError("marker_not_utf8") from None
    if text.endswith("\n"):
        text = text[:-1]
    if _MARKER_RE.fullmatch(text) is None:
        raise BundleError("marker_invalid")
    return text


def read_marker(plugin: Path | None = None) -> str:
    """Read the marker from the reference file of ``plugin`` (default: the bundled plugin).

    The file is opened without following a symbolic link and must be a regular file."""
    path = (plugin if plugin is not None else plugin_dir()) / MARKER_RELPATH
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError:
        raise BundleError("marker_unreadable") from None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise BundleError("marker_not_regular")
        with os.fdopen(fd, "rb", closefd=False) as f:
            data = f.read(MAX_MARKER_FILE_BYTES + 1)
    except OSError:
        raise BundleError("marker_unreadable") from None
    finally:
        os.close(fd)
    return parse_marker(data)
