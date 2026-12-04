"""The one output sanitizer (docs/interface.md, Output sanitizing)."""

from __future__ import annotations

import random
import re
import unicodedata

import pytest

from ticket_work.sanitize import (
    BODY_LIMIT,
    LINE_LIMIT,
    TRUNCATED,
    cap_text,
    sanitize_body,
    sanitize_line,
    sanitize_text,
)

MARKER = re.compile(r"<U\+[0-9A-F]{4,6}>")
FORBIDDEN_CATEGORIES = {"Cc", "Cf", "Cs", "Co", "Cn", "Zl", "Zp"}


def _has_forbidden(text: str) -> bool:
    return any(unicodedata.category(c) in FORBIDDEN_CATEGORIES for c in text)


@pytest.mark.parametrize(
    "text",
    ["", "plain ascii 123 ~!@", "café", "日本語", "emoji \U0001f600", "a b"],
)
def test_printable_text_is_unchanged(text: str) -> None:
    assert sanitize_line(text) == text
    assert sanitize_body(text) == text


@pytest.mark.parametrize(
    ("char", "marker"),
    [
        ("\x00", "<U+0000>"),
        ("\x07", "<U+0007>"),
        ("\x1b", "<U+001B>"),
        ("\x7f", "<U+007F>"),
        ("\x80", "<U+0080>"),
        ("\x9b", "<U+009B>"),  # the single-character CSI
        ("­", "<U+00AD>"),  # soft hyphen (Cf)
        ("​", "<U+200B>"),  # zero width space
        ("‍", "<U+200D>"),
        ("‎", "<U+200E>"),  # left-to-right mark
        ("‮", "<U+202E>"),  # right-to-left override
        ("⁦", "<U+2066>"),  # isolates
        ("⁩", "<U+2069>"),
        (" ", "<U+2028>"),  # line separator (Zl)
        (" ", "<U+2029>"),  # paragraph separator (Zp)
        ("﻿", "<U+FEFF>"),  # byte order mark
        ("￹", "<U+FFF9>"),  # interlinear annotation
        ("￼", "<U+FFFC>"),  # object replacement
        ("͏", "<U+034F>"),  # combining grapheme joiner
        ("ㅤ", "<U+3164>"),  # hangul filler
        ("⠀", "<U+2800>"),  # braille blank
        ("️", "<U+FE0F>"),  # variation selector
        ("\U000e0041", "<U+E0041>"),  # tag character
        ("\U000e0100", "<U+E0100>"),  # variation selector supplement
        ("", "<U+E000>"),  # private use
        ("￿", "<U+FFFF>"),  # noncharacter
        ("\U0010ffff", "<U+10FFFF>"),
        ("\ud800", "<U+D800>"),  # a lone surrogate
    ],
)
def test_invisible_and_control_characters_become_markers(char: str, marker: str) -> None:
    assert sanitize_line(f"a{char}b") == f"a{marker}b"
    assert sanitize_body(f"a{char}b") == f"a{marker}b"


def test_line_class_turns_newlines_and_tabs_into_one_space_each() -> None:
    assert sanitize_line("a\nb\tc\rd") == "a b c d"
    assert sanitize_line("a\r\nb") == "a b"
    assert sanitize_line("a\n\nb") == "a  b"


def test_body_class_keeps_lf_and_tab_and_normalizes_cr() -> None:
    assert sanitize_body("a\nb\tc") == "a\nb\tc"
    assert sanitize_body("a\r\nb\rc") == "a\nb\nc"


def test_ansi_escape_sequence_is_made_visible() -> None:
    assert sanitize_line("\x1b[31mred\x1b[0m") == "<U+001B>[31mred<U+001B>[0m"


def test_a_literal_marker_is_left_alone_so_the_function_is_idempotent() -> None:
    text = "<U+001B> and <truncated>"
    assert sanitize_line(text) == text


def test_non_string_input_is_a_type_error() -> None:
    with pytest.raises(TypeError):
        sanitize_line(b"bytes")  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        sanitize_body(None)  # type: ignore[arg-type]


def test_fuzz_output_never_holds_a_forbidden_character_and_is_idempotent() -> None:
    rng = random.Random(7)
    pools = [
        range(0x00, 0x200),
        range(0x2000, 0x2070),
        range(0xD800, 0xE000),
        range(0xFE00, 0x10000),
        range(0xE0000, 0xE0200),
        range(0x10FFF0, 0x110000),
    ]
    for _ in range(300):
        text = "".join(chr(rng.choice(rng.choice(pools))) for _ in range(rng.randint(0, 60)))
        for fn in (sanitize_line, sanitize_body):
            out = fn(text)
            allowed = {"\n", "\t"} if fn is sanitize_body else set()
            assert not _has_forbidden("".join(c for c in out if c not in allowed))
            assert fn(out) == out


def test_cap_text_leaves_short_text_alone() -> None:
    assert cap_text("abc", 3) == ("abc", False)
    assert cap_text("", 0) == ("", False)


def test_cap_text_cuts_to_the_cap_and_ends_with_the_marker() -> None:
    out, cut = cap_text("x" * 100, 30)
    assert cut
    assert len(out) == 30
    assert out.endswith(TRUNCATED)
    assert out == "x" * (30 - len(TRUNCATED)) + TRUNCATED


@pytest.mark.parametrize("cap", range(0, 40))
def test_cap_text_never_cuts_inside_a_marker(cap: int) -> None:
    text = sanitize_line("\x01‮" * 40)
    out, cut = cap_text(text, cap)
    assert cut
    assert len(out) <= cap
    body = out[: -len(TRUNCATED)] if out.endswith(TRUNCATED) else ""
    assert MARKER.sub("", body) == ""


def test_cap_text_with_a_cap_smaller_than_the_marker() -> None:
    out, cut = cap_text("x" * 50, 4)
    assert cut
    assert len(out) <= 4


def test_sanitize_text_cuts_a_line_at_the_line_limit() -> None:
    out = sanitize_text("y" * (LINE_LIMIT + 1))
    assert len(out) == LINE_LIMIT
    assert out.endswith(TRUNCATED)
    assert sanitize_text("y" * LINE_LIMIT) == "y" * LINE_LIMIT


def test_sanitize_text_body_limit_and_class() -> None:
    assert sanitize_text("a\nb", body=True) == "a\nb"
    assert sanitize_text("a\nb") == "a b"
    out = sanitize_text("z" * (BODY_LIMIT + 5), body=True)
    assert len(out) == BODY_LIMIT


def test_sanitize_text_counts_the_markers_against_the_limit() -> None:
    out = sanitize_text("\x01" * LINE_LIMIT)
    assert len(out) <= LINE_LIMIT
    assert out.endswith(TRUNCATED)


def test_sanitize_text_huge_input_is_cut_without_reading_it_all() -> None:
    out = sanitize_text("\r\n" * (LINE_LIMIT * 4))
    assert len(out) == LINE_LIMIT
    assert out.endswith(TRUNCATED)


def test_sanitize_text_explicit_limit() -> None:
    assert sanitize_text("abcdefghij", limit=10) == "abcdefghij"
    out = sanitize_text("abcdefghijklmnopqrstuvwxyz", limit=20)
    assert len(out) == 20
    assert out.endswith(TRUNCATED)


_EXPLICIT_CODE_POINTS = (
    [0x034F, 0x115F, 0x1160, 0x16FE4, 0x17B4, 0x17B5, 0x2800, 0x3164, 0xFFA0, 0xFFFC]
    + list(range(0x180B, 0x1810))
    + list(range(0xFE00, 0xFE10))
    + list(range(0xE0100, 0xE01F0))
)


@pytest.mark.parametrize("cp", _EXPLICIT_CODE_POINTS, ids=lambda cp: f"U+{cp:04X}")
def test_every_explicit_invisible_code_point_is_a_marker(cp: int) -> None:
    assert sanitize_line(f"a{chr(cp)}b") == f"a<U+{cp:04X}>b"


@pytest.mark.parametrize("cp", [0x034E, 0x180A, 0x1810, 0xFE10])
def test_neighbors_of_the_ranges_stay_visible(cp: int) -> None:
    assert sanitize_line(f"a{chr(cp)}b") == f"a{chr(cp)}b"


def test_sanitize_text_cuts_exactly_at_the_limit_whatever_the_overshoot() -> None:
    for extra in (1, 2, 5, 3 * 20):
        out = sanitize_text("\r\n" * (20 + extra), limit=20)
        assert len(out) == 20 and out.endswith(TRUNCATED)
    assert sanitize_text("\r\n" * 20, limit=20) == " " * 20
