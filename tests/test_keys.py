"""The key grammar and the whole-token key matcher (docs/interface.md, PR linking)."""

from __future__ import annotations

import random
import re

import pytest

from ticket_work.boards import branch_name, slug_from_title
from ticket_work.keys import (
    contains_key,
    is_key,
    key_pattern,
    match_work_items,
    normalize_key,
)

# ----------------------------------------------------------------------------------------------
# Grammar

GOOD_KEYS = ["A-1", "ABC-123", "AB_C-9", "A1-0", "PROJ-007", "Z" * 10 + "-" + "9" * 20]
BAD_KEYS = [
    "", "-A-1", "A-", "A-1\n", " A-1", "A-1 ", "A--1", "A-1-2", "1A-1", "_A-1", "A.B-1",
    "A/B-1", "A-1@{x}", "A B-1", "Ａ-1", "A-１", "A-1\x00", "A" * 64 + "-1", "A-" + "1" * 70,
    "..", "A-1;rm", "K-1", None, 5, b"A-1",
]  # fmt: skip


@pytest.mark.parametrize("key", GOOD_KEYS)
def test_good_keys(key: str) -> None:
    assert is_key(key)
    assert normalize_key(key) == key


@pytest.mark.parametrize("key", BAD_KEYS)
def test_bad_keys(key: object) -> None:
    assert not is_key(key)
    assert normalize_key(key) is None
    assert key_pattern(key) is None  # type: ignore[arg-type]


def test_key_length_boundary() -> None:
    at_limit = "A" * 62 + "-1"
    assert len(at_limit) == 64 and is_key(at_limit)
    assert not is_key("A" * 63 + "-1")


def test_typed_key_is_canonicalized_in_ascii_only() -> None:
    assert normalize_key("abc-12") == "ABC-12"
    assert normalize_key("AbC_d-12") == "ABC_D-12"
    assert normalize_key("ı-1") is None  # dotless i upper-cases to a different ASCII letter
    assert normalize_key("ß-1") is None


# ----------------------------------------------------------------------------------------------
# The key-matching table (spike A3): (key, text, matches). The rows are reconstructed from the
# interface rules; the docs hold no literal rows.

TABLE = [
    # exact and case
    ("ABC-12", "feat/ABC-12-fix-login", True),
    ("ABC-12", "feat/abc-12-fix-login", True),
    ("abc-12", "feat/ABC-12-fix-login", True),
    ("ABC-12", "feat/AbC-12", True),
    ("ABC-12", "ABC-12", True),
    # boundaries: non-alphanumeric neighbours are boundaries
    ("ABC-12", "x/ABC-12", True),
    ("ABC-12", "ABC-12/x", True),
    ("ABC-12", "x_ABC-12_y", False),  # `_` is a token character of the key grammar
    ("ABC-12", "FOO_ABC-12", False),
    ("ABC-12", "ABC-12_", False),
    ("ABC-1", "ABC-1_2", False),
    ("ABC-12", "x-ABC-12-y", True),
    ("ABC-12", "x.ABC-12.y", True),
    ("ABC-12", "fix-ABC-12", True),
    ("ABC-12", "ABC-12-ABC-13", True),
    # a key inside a longer token never matches
    ("ABC-12", "feat/ABC-123-x", False),
    ("ABC-12", "feat/ABC-12a-x", False),
    ("ABC-12", "feat/proj-12abc", False),
    ("ABC-12", "feat/XABC-12", False),
    ("ABC-12", "feat/1ABC-12", False),
    ("ABC-12", "feat/ABC-12ABC-12", False),
    ("BC-12", "feat/ABC-12", False),
    ("C-1", "feat/ABC-1", False),
    ("ABC-1", "feat/ABC-12", False),
    ("ABC-1", "feat/ABC-1", True),
    ("ABC-1", "feat/ABC-1-2", True),
    # other keys, near misses
    ("ABC-12", "feat/ABC-13", False),
    ("ABC-12", "feat/ABD-12", False),
    ("ABC-12", "feat/ABC12", False),
    ("ABC-12", "feat/ABC_12", False),
    ("ABC-12", "feat/ABC-012", False),
    ("ABC-12", "feat/ABC--12", False),
    ("ABC-12", "feat/abc 12", False),
    ("ABC-12", "", False),
    # dependency-bot branches (rows reconstructed from the interface rules: the docs hold no
    # literal rows)
    ("ABC-12", "dependabot/npm_and_yarn/abc-123.4.5", False),
    ("LODASH-4", "dependabot/npm_and_yarn/lodash-417", False),
    ("LIB3-2", "dependabot/pip/urllib3-2.0.7", False),
    ("URLLIB3-2", "dependabot/pip/urllib3-2.0.7", True),
    ("ABC-12", "renovate/abc-12abc", False),
    ("ABC-12", "renovate/abc_abc-12", False),
    # regex metacharacters in the key are never interpreted (the key grammar excludes them, so
    # an invalid key matches nothing at all)
    ("A.C-12", "feat/ABC-12", False),
    ("A.*-12", "feat/ABC-12", False),
    ("", "feat/ABC-12", False),
    # unicode never folds into ASCII
    ("ABC-12", "feat/ＡBC-12", False),
    ("ABC-12", "feat/ABC-１２", False),
    ("KEY-1", "feat/KEY-1", False),
    ("ASSET-1", "feat/AſSET-1", False),
    ("ABC-12", "feat/éABC-12", True),  # a non-ASCII letter is not an ASCII alphanumeric
]


@pytest.mark.parametrize(("key", "text", "expected"), TABLE)
def test_key_matching_table(key: str, text: str, expected: bool) -> None:
    assert contains_key(text, key) is expected


def test_non_string_text_matches_nothing() -> None:
    for text in (None, 5, b"ABC-12", ["ABC-12"]):
        assert contains_key(text, "ABC-12") is False


# ----------------------------------------------------------------------------------------------
# Ambiguity


def test_one_matching_item_is_a_match() -> None:
    result = match_work_items("feat/ABC-1-x", {"s:ABC-1": ["ABC-1"], "s:ABC-2": ["ABC-2"]})
    assert result.item_id == "s:ABC-1"
    assert not result.ambiguous


def test_two_matching_items_match_nothing() -> None:
    items = {"s:ABC-1": ["ABC-1"], "s:ABC-2": ["ABC-2"]}
    result = match_work_items("feat/ABC-1-ABC-2", items)
    assert result.item_id is None
    assert result.ambiguous
    assert result.candidates == ("s:ABC-1", "s:ABC-2")


def test_same_key_on_two_sites_is_ambiguous() -> None:
    result = match_work_items("ABC-1", {"a:ABC-1": ["ABC-1"], "b:ABC-1": ["ABC-1"]})
    assert result.item_id is None and result.ambiguous


def test_several_keys_of_one_item_are_one_item() -> None:
    items = {"s:OLD-1": ["OLD-1", "NEW-9"], "s:ABC-2": ["ABC-2"]}
    assert match_work_items("feat/OLD-1-NEW-9", items).item_id == "s:OLD-1"
    assert match_work_items("feat/NEW-9", items).item_id == "s:OLD-1"


def test_no_match_and_invalid_keys() -> None:
    items = {"s:ABC-1": ["ABC-1", "not a key", ""], "s:X": []}
    result = match_work_items("feat/other", items)
    assert result.item_id is None and not result.ambiguous and result.candidates == ()
    assert match_work_items("feat/not a key", items).candidates == ()


# ----------------------------------------------------------------------------------------------
# Hostile corpora and property tests (seeded, no extra dependency)

HOSTILE_REFS = [
    "", "\x00", "ABC-12\x00", "\nABC-12\n", "ABC-12" * 2000, "A" * 100000, "-" * 100000,
    "ABC-1" + "2" * 100000, "a-1 " * 20000, "‮ABC-12", "ABC​-12", "ABC‐ 12",
    "ABC−1", "feat/ＡＢＣ－１２", "\U0001f600ABC-12\U0001f600", "\ud800ABC-12",
    "ABC-12/../../etc/passwd", "ABC-12; rm -rf /", "$(ABC-12)", "ABC-12\\", "(?i)ABC-12",
]  # fmt: skip


@pytest.mark.parametrize("ref", HOSTILE_REFS)
def test_hostile_refs_never_match_an_absent_key(ref: str) -> None:
    assert not contains_key(ref, "XYZ-99")
    assert not contains_key(ref, "ABC-99")


# Literal expectations for the key ABC-12 on each hostile ref (no recomputation with a regex).
HOSTILE_EXPECTED = {
    "": False, "\x00": False, "ABC-12\x00": True, "\nABC-12\n": True, "ABC-12" * 2000: False,
    "A" * 100000: False, "-" * 100000: False, "ABC-1" + "2" * 100000: False, "a-1 " * 20000: False,
    "\u202eABC-12": True, "ABC\u200b-12": False, "ABC\u2010 12": False, "ABC\u22121": False,
    "feat/\uff21\uff22\uff23\uff0d\uff11\uff12": False, "\U0001f600ABC-12\U0001f600": True,
    "\ud800ABC-12": True, "ABC-12/../../etc/passwd": True, "ABC-12; rm -rf /": True,
    "$(ABC-12)": True, "ABC-12\\": True, "(?i)ABC-12": True,
}  # fmt: skip


def test_hostile_refs_table_covers_the_corpus() -> None:
    assert set(HOSTILE_EXPECTED) == set(HOSTILE_REFS)


@pytest.mark.parametrize("ref", HOSTILE_REFS)
def test_hostile_refs_match_only_by_whole_token(ref: str) -> None:
    assert contains_key(ref, "ABC-12") is HOSTILE_EXPECTED[ref]


HOSTILE_KEYS = [
    "A-1)|(B-2", ".*", "(?i)A-1", "A-1|B-2", "[A-Z]+-[0-9]+", "A-1\\", "\x00", "A-1\n", "a" * 10**5,
]  # fmt: skip


@pytest.mark.parametrize("key", HOSTILE_KEYS)
def test_hostile_keys_match_nothing(key: str) -> None:
    for ref in ("feat/A-1-x", "B-2", "x", "A-1)|(B-2", ".*"):
        assert not contains_key(ref, key)


def test_hostile_titles_and_slugs_give_no_false_match() -> None:
    # The slug of a title never contains an all-digit token, so no key can be found in it.
    titles = ["Follow up to PROJ-1 regression", "Fix PROJ-10 and PROJ-1", "a" * 33 + " PROJ-12abc"]
    for title in titles:
        name = branch_name("ABC-7", title)
        assert contains_key(name, "ABC-7")
        assert not contains_key(name, "PROJ-1")
        assert not contains_key(name, "PROJ-10")
        assert not contains_key(slug_from_title(title), "PROJ-12")


_WORDS = ["fix", "proj", "abc", "x1", "feat", "a", "12", "7", "404", "12abc", "ab", "0"]
_SEPS = ["-", "/", "_", ".", "--", " "]


def random_ref(rng: random.Random) -> str:
    out = [rng.choice(_WORDS)]
    for _ in range(rng.randint(0, 8)):
        out.append(rng.choice(_SEPS))
        out.append(rng.choice(_WORDS))
    return "".join(out)


def flip_case(rng: random.Random, text: str) -> str:
    return "".join(c.swapcase() if rng.random() < 0.5 else c for c in text)


def test_property_key_inside_longer_token_never_matches() -> None:
    rng = random.Random(20261204)
    alnum = "abcxyzABCXYZ0123456789_"
    for _ in range(5000):
        key = rng.choice(["ABC-12", "A-1", "PROJ-7", "X_Y-30"])
        before = "".join(rng.choice(alnum) for _ in range(rng.randint(0, 3)))
        after = "".join(rng.choice(alnum) for _ in range(rng.randint(0, 3)))
        left = rng.choice(["", "feat/", "x-", "a.b/"])
        right = rng.choice(["", "-fix", "/y", ".z"])
        ref = f"{left}{before}{key}{after}{right}"
        expected = not (before or after)
        assert contains_key(ref, key) is expected, ref
        assert contains_key(flip_case(rng, ref), key) is expected, ref


def test_property_case_does_not_matter() -> None:
    rng = random.Random(11)
    for _ in range(5000):
        key = rng.choice(["ABC-12", "A-1", "PROJ-7"])
        sep = ["-", "/", ".", " "]
        ref = random_ref(rng) + rng.choice(sep) + key + rng.choice(sep) + random_ref(rng)
        flipped_key = flip_case(rng, key)
        flipped_ref = flip_case(rng, ref)
        assert contains_key(ref, key)
        assert contains_key(flipped_ref, flipped_key)


def _is_token_char(char: str) -> bool:
    return char.isascii() and (char.isalnum() or char == "_")


def _occurs_as_token(ref: str, key: str) -> bool:
    """Oracle with no regex: every case-insensitive occurrence of the key in the ref, checked by
    plain character tests on the characters just before and after it."""
    low, needle = ref.lower(), key.lower()
    start = low.find(needle)
    while start != -1:
        end = start + len(needle)
        if (start == 0 or not _is_token_char(ref[start - 1])) and (
            end == len(ref) or not _is_token_char(ref[end])
        ):
            return True
        start = low.find(needle, start + 1)
    return False


def test_property_agrees_with_plain_character_oracle() -> None:
    """Random refs and keys: ``contains_key`` equals the regex-free oracle that accepts an
    occurrence only when the characters around it are not ASCII letters, digits or `_`."""
    rng = random.Random(3)
    for _ in range(20000):
        ref = flip_case(rng, random_ref(rng))
        key = rng.choice(["AB-12", "PROJ-7", "A-0", "FIX-404", "X1-12", "X_Y-30", "FIX_AB-12"])
        assert contains_key(ref, key) is _occurs_as_token(ref, key), (ref, key)


def test_property_random_slugs_do_not_match_unrelated_keys() -> None:
    """About one random slug in five holds a key-like substring inside a longer token; none of
    these may match a key that is not a whole token of the slug."""
    rng = random.Random(5)
    for _ in range(5000):
        slug = slug_from_title(random_ref(rng))
        name = branch_name("QQQ-5", slug)
        for other in ("PROJ-12", "AB-1", "FIX-404", "X1-12"):
            expected = (
                re.search(rf"(?<![a-z0-9]){other.lower()}(?![a-z0-9])", name.lower()) is not None
            )
            assert contains_key(name, other) is expected
        assert contains_key(name, "QQQ-5")


def test_branch_name_uses_the_key_grammar() -> None:
    with pytest.raises(ValueError, match="key"):
        branch_name("abc-1", "title")  # canonical (upper-case) keys only
    assert branch_name("ABC-1", "t") == "feat/ABC-1-t"


# ----------------------------------------------------------------------------------------------
# Never raise on malformed work items


def test_non_str_ids_and_non_iterable_keys_are_skipped() -> None:
    items = {"s:ABC-1": ["ABC-1"], 5: ["ABC-1"], None: ["ABC-1"], "s:X": None, "s:Y": "ABC-1"}
    result = match_work_items("feat/ABC-1", items)  # type: ignore[arg-type]
    assert result.candidates == ("s:ABC-1",)


def test_non_str_keys_inside_a_key_list_match_nothing() -> None:
    result = match_work_items("feat/ABC-1", {"s:A": [None, 5, b"ABC-1", "ABC-1"]})  # type: ignore[list-item]
    assert result.candidates == ("s:A",)


def test_none_items_match_nothing() -> None:
    assert match_work_items("feat/ABC-1", None).candidates == ()  # type: ignore[arg-type]
