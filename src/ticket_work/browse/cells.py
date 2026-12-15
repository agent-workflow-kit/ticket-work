"""Terminal cell widths for already sanitized text, without Rich (the view model must import
without the Textual extra). Wide and fullwidth characters take two cells, combining marks none,
everything else one; the sanitizer has already turned controls and invisible characters into
visible ``<U+XXXX>`` markers, so none of them reaches here."""

from __future__ import annotations

import unicodedata

ELLIPSIS = "…"


# Neutral characters that terminals (and Rich's table) draw in two cells although the east asian
# width of the running Python says narrow; named here so the answer never depends on the version
# of ``unicodedata`` and is never below Rich's. Counting a character too wide is safe (a cell
# short at the edge), counting it too narrow overflows the line.
_WIDE_RANGES = (
    (0x2630, 0x2637),  # trigrams
    (0x268A, 0x268F),  # monogram and digram symbols
    (0x4DC0, 0x4DFF),  # hexagram symbols
    (0x1D300, 0x1D356),  # tai xuan jing symbols
    (0x1D360, 0x1D376),  # counting rod numerals
)


def char_width(ch: str) -> int:
    if unicodedata.combining(ch) or unicodedata.category(ch) in ("Mn", "Me"):
        return 0
    code = ord(ch)
    if any(low <= code <= high for low, high in _WIDE_RANGES):
        return 2
    return 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1


def cell_len(text: str) -> int:
    return sum(char_width(ch) for ch in text)


def cut(text: str, width: int, *, left: bool = False) -> str:
    """``text`` in at most ``width`` cells; a longer text ends in ``…`` (starts with it when
    ``left``, so the end of an id stays visible). Never splits a wide character."""
    if width <= 0:
        return ""
    if cell_len(text) <= width:
        return text
    room = width - 1  # the ellipsis takes one cell
    chars = list(reversed(text)) if left else list(text)
    kept: list[str] = []
    used = 0
    for ch in chars:
        w = char_width(ch)
        if used + w > room:
            break
        kept.append(ch)
        used += w
    if left:
        kept.reverse()
        while kept and char_width(kept[0]) == 0:  # a mark whose base was cut off
            kept.pop(0)
        return ELLIPSIS + "".join(kept)
    return "".join(kept) + ELLIPSIS


def pad(text: str, width: int) -> str:
    """``text`` (already at most ``width`` cells) padded with spaces to exactly ``width``."""
    return text + " " * max(0, width - cell_len(text))


def fit(text: str, width: int) -> str:
    """Cut to ``width`` and pad to exactly ``width`` cells."""
    return pad(cut(text, width), width)
