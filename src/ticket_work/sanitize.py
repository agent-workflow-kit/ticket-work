"""The one output sanitizer (docs/interface.md, Output sanitizing).

Control characters, invisible format characters and bidi controls become visible ``<U+XXXX>``
markers, and the text is cut to a limit with a ``<truncated>`` marker. Every print of text that
may hold untrusted or user-supplied content goes through ``sanitize_text``. ``--json`` output is
not sanitized.
"""

from __future__ import annotations

import re
import unicodedata

LINE_LIMIT = 4096
BODY_LIMIT = 65536
TRUNCATED = "<truncated>"

_CATEGORIES = frozenset({"Cc", "Cf", "Cs", "Co", "Cn", "Zl", "Zp"})
# Invisible letters and marks that are not in the categories above.
_EXPLICIT = frozenset(
    {0x034F, 0x115F, 0x1160, 0x16FE4, 0x17B4, 0x17B5, 0x2800, 0x3164, 0xFFA0, 0xFFFC}
    | set(range(0x180B, 0x1810))
    | set(range(0xFE00, 0xFE10))
    | set(range(0xE0100, 0xE01F0))
)
# Printable ASCII never needs a lookup; every other run goes through the table.
_NON_PRINTABLE_ASCII_RUN = re.compile(r"[^\x20-\x7e]+")
_NEWLINES = re.compile(r"\r\n|\r")
# A cut never leaves the start of a ``<U+XXXX>`` marker at the end of the text.
_MARKER_PREFIX = re.compile(r"<(?:U(?:\+[0-9A-F]{0,6})?)?$")


def is_invisible(ch: str) -> bool:
    """Whether the sanitizer turns ``ch`` into a visible marker (controls included)."""
    return ord(ch) in _EXPLICIT or unicodedata.category(ch) in _CATEGORIES


def _replacement(ch: str, *, body: bool) -> str:
    cp = ord(ch)
    if ch in "\n\t":
        return ch if body else " "
    if cp in _EXPLICIT or unicodedata.category(ch) in _CATEGORIES:
        return f"<U+{cp:04X}>"
    return ch


def _sanitize(text: str, *, body: bool) -> str:
    if not isinstance(text, str):
        raise TypeError(f"sanitizer needs str, got {type(text).__name__}")
    text = _NEWLINES.sub("\n", text)
    return _NON_PRINTABLE_ASCII_RUN.sub(
        lambda m: "".join(_replacement(c, body=body) for c in m.group()), text
    )


def sanitize_line(text: str) -> str:
    """Single-line class: LF, CR and tab each become one space (CRLF counts once)."""
    return _sanitize(text, body=False)


def sanitize_body(text: str) -> str:
    """Body class: LF and tab stay, CR and CRLF become LF."""
    return _sanitize(text, body=True)


def cap_text(text: str, cap: int) -> tuple[str, bool]:
    """Cut already sanitized ``text`` to at most ``cap`` characters, ending in ``<truncated>``.

    Never leaves part of a ``<U+XXXX>`` marker. Returns the text and whether it was cut."""
    if len(text) <= cap:
        return text, False
    head = _MARKER_PREFIX.sub("", text[: max(cap - len(TRUNCATED), 0)])
    return (head + TRUNCATED)[: max(cap, 0)], True


def sanitize_text(text: str, *, body: bool = False, limit: int | None = None) -> str:
    """Sanitize, then cut to ``limit`` (default: the line or body limit)."""
    if limit is None:
        limit = BODY_LIMIT if body else LINE_LIMIT
    # Sanitizing never shortens text by more than half (CRLF to one character), so a prefix of
    # 2 * limit + 1 characters is enough to know that the result is over the limit.
    clean = _sanitize(text[: 2 * limit + 1], body=body)
    return cap_text(clean, limit)[0]
