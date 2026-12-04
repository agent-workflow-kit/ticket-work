"""Repository rules and the key-free slug (docs/interface.md, Ticket to repository and branch)."""

from __future__ import annotations

import json
import random
import re
import unicodedata

import pytest

from tests.helpers import assert_golden
from ticket_work.boards import (
    RepoRule,
    TicketFacts,
    branch_name,
    branch_type,
    resolve_repo,
    rules_from_config,
    slug_from_title,
)
from ticket_work.config import ConfigError

# ----------------------------------------------------------------------------------------------
# Repository rules


def rule(repo: str = "r", **match: str) -> RepoRule:
    return RepoRule(repo=repo, base="main", **match)  # type: ignore[arg-type]


def test_first_match_wins() -> None:
    rules = [rule("a", label="web"), rule("b", label="web"), rule("c")]
    assert resolve_repo(rules, TicketFacts("AB-1", labels=["web"])) == rules[0]


def test_empty_match_is_the_default_and_last_resort() -> None:
    rules = [rule("a", label="web"), rule("dflt")]
    assert resolve_repo(rules, TicketFacts("AB-1")).repo == "dflt"  # type: ignore[union-attr]


def test_empty_match_first_shadows_later_rules() -> None:
    rules = [rule("dflt"), rule("a", label="web")]
    assert resolve_repo(rules, TicketFacts("AB-1", labels=["web"])).repo == "dflt"  # type: ignore[union-attr]


def test_no_rule_matches_returns_none() -> None:
    assert resolve_repo([rule("a", label="web")], TicketFacts("AB-1", labels=["db"])) is None
    assert resolve_repo([], TicketFacts("AB-1")) is None


def test_label_matches_one_of_the_labels_case_insensitively() -> None:
    r = [rule(label="Web")]
    assert resolve_repo(r, TicketFacts("AB-1", labels=["x", "WEB"])) is not None
    assert resolve_repo(r, TicketFacts("AB-1", labels=["webs"])) is None
    assert resolve_repo(r, TicketFacts("AB-1", labels=[])) is None


def test_project_is_the_key_prefix_before_the_first_dash_case_insensitive() -> None:
    r = [rule(project="Abc")]
    assert resolve_repo(r, TicketFacts("ABC-1")) is not None
    assert resolve_repo(r, TicketFacts("abc-1")) is not None
    assert resolve_repo(r, TicketFacts("ABCD-1")) is None
    assert resolve_repo(r, TicketFacts("AB-1")) is None
    # No dash, or an empty prefix: no project.
    assert resolve_repo(r, TicketFacts("ABC")) is None
    assert resolve_repo([rule(project="")], TicketFacts("-1")) is None


def test_epic_is_exact() -> None:
    r = [rule(epic="EP-5")]
    assert resolve_repo(r, TicketFacts("AB-1", epic="EP-5")) is not None
    assert resolve_repo(r, TicketFacts("AB-1", epic="ep-5")) is None
    assert resolve_repo(r, TicketFacts("AB-1", epic="EP-50")) is None
    assert resolve_repo(r, TicketFacts("AB-1", epic=None)) is None


def test_issue_type_case_insensitive() -> None:
    r = [rule(issue_type="Bug")]
    assert resolve_repo(r, TicketFacts("AB-1", issue_type="bUG")) is not None
    assert resolve_repo(r, TicketFacts("AB-1", issue_type="Bugs")) is None
    assert resolve_repo(r, TicketFacts("AB-1", issue_type=None)) is None


def test_match_keys_are_anded() -> None:
    r = [rule(label="web", issue_type="Bug")]
    assert resolve_repo(r, TicketFacts("AB-1", labels=["web"], issue_type="Bug")) is not None
    assert resolve_repo(r, TicketFacts("AB-1", labels=["web"], issue_type="Task")) is None
    assert resolve_repo(r, TicketFacts("AB-1", labels=["db"], issue_type="Bug")) is None


def test_all_four_keys_together() -> None:
    r = [rule("x", label="l", project="AB", epic="EP-1", issue_type="Story")]
    t = TicketFacts("ab-9", labels=["L"], epic="EP-1", issue_type="story")
    assert resolve_repo(r, t) == r[0]


def test_rules_from_config() -> None:
    raw = [
        {"match": {"label": "web"}, "repo": "host/a", "base": "main"},
        {"match": {}, "repo": "host/b", "base": "dev"},
    ]
    rules = rules_from_config("b1", raw)
    assert rules == (
        RepoRule(repo="host/a", base="main", label="web"),
        RepoRule(repo="host/b", base="dev"),
    )


@pytest.mark.parametrize(
    "raw",
    [
        None,
        [],
        {},
        ["x"],
        [{"match": {}, "repo": "r"}],
        [{"match": {"component": "c"}, "repo": "r", "base": "main"}],
        [{"match": {"label": ""}, "repo": "r", "base": "main"}],
        [{"match": {"label": 3}, "repo": "r", "base": "main"}],
        [{"match": [], "repo": "r", "base": "main"}],
        [{"match": {}, "repo": "", "base": "main"}],
        [{"match": {}, "repo": "r", "base": 1}],
        [{"match": {}, "repo": "r", "base": "main", "extra": 1}],
    ],
)
def test_rules_from_config_rejects_malformed(raw: object) -> None:
    with pytest.raises(ConfigError) as info:
        rules_from_config("b1", raw)
    assert info.value.key is not None
    assert info.value.key.startswith("boards.b1.repos")


def _raw(**over: object) -> list[dict[str, object]]:
    entry: dict[str, object] = {"match": {}, "repo": "r", "base": "main"}
    entry.update(over)
    return [entry]


def test_rules_from_config_bad_match_value_names_the_match_key() -> None:
    with pytest.raises(ConfigError) as info:
        rules_from_config("b1", _raw(match={"label": 3}))
    assert info.value.key == "boards.b1.repos[0].match.label"


@pytest.mark.parametrize(
    ("over", "key"),
    [
        ({"base": "--upload-pack=x"}, "base"),
        ({"base": "-x"}, "base"),
        ({"base": ".hidden"}, "base"),
        ({"base": "a b\n"}, "base"),
        ({"base": "main\n"}, "base"),
        ({"base": "a..b"}, "base"),
        ({"base": "a@{1}"}, "base"),
        ({"base": "a//b"}, "base"),
        ({"base": "a/"}, "base"),
        ({"base": "a."}, "base"),
        ({"base": "a.lock"}, "base"),
        ({"base": "a" * 256}, "base"),
        ({"repo": "r/../x\n"}, "repo"),
        ({"repo": "a b"}, "repo"),
        ({"repo": "r" * 257}, "repo"),
    ],
)
def test_rules_from_config_rejects_unsafe_values(over: dict[str, object], key: str) -> None:
    with pytest.raises(ConfigError) as info:
        rules_from_config("b1", _raw(**over))
    assert info.value.key == f"boards.b1.repos[0].{key}"


def test_rules_from_config_rejects_over_long_match_values() -> None:
    for name, limit in (("label", 256), ("project", 64), ("epic", 64), ("issue_type", 128)):
        rules_from_config("b1", _raw(match={name: "x" * limit}))
        with pytest.raises(ConfigError) as info:
            rules_from_config("b1", _raw(match={name: "x" * (limit + 1)}))
        assert info.value.key == f"boards.b1.repos[0].match.{name}"


def test_rules_from_config_rejects_257_rules() -> None:
    entry = _raw()[0]
    assert len(rules_from_config("b1", [entry] * 256)) == 256
    with pytest.raises(ConfigError) as info:
        rules_from_config("b1", [entry] * 257)
    assert info.value.key == "boards.b1.repos"


@pytest.mark.parametrize("base", ["main", "release/1.2", "feat/x_y", "_x", "v1.0+b@c"])
def test_rules_from_config_accepts_valid_bases(base: str) -> None:
    assert rules_from_config("b1", _raw(base=base))[0].base == base


def test_rule_matches_label_none_is_empty_and_a_bare_string_is_one_label() -> None:
    r = [rule(label="w")]
    assert resolve_repo(r, TicketFacts("AB-1", labels=None)) is None  # type: ignore[arg-type]
    assert resolve_repo(r, TicketFacts("AB-1", labels="w")) is not None  # type: ignore[arg-type]
    assert resolve_repo(r, TicketFacts("AB-1", labels="web")) is None  # type: ignore[arg-type]
    assert resolve_repo([rule()], TicketFacts("AB-1", labels=None)) is not None  # type: ignore[arg-type]


# ----------------------------------------------------------------------------------------------
# Slug vectors


@pytest.mark.parametrize(
    ("title", "slug"),
    [
        ("Follow up to PROJ-1 regression", "follow-up-to-regression"),
        ("Fix PROJ-10 and PROJ-1", "fix-and"),
        ("ＰＲＯＪ－１ fullwidth key", "fullwidth-key"),
        ("a" * 33 + " PROJ-12abc", "a" * 33 + "-proj"),
        ("Fix 404 page", "page"),
        ("", "ticket"),
        ("   ", "ticket"),
        ("!!!", "ticket"),
        ("42", "ticket"),
        ("PROJ-1", "ticket"),
        ("1 2 3", "ticket"),
        ("x 1 2 y", "y"),
        ("Café résumé", "cafe-resume"),
        ("snake_case and CamelCase", "snake-case-and-camelcase"),
        ("a" * 41, "a" * 40),
        ("a" * 100 + " b", "a" * 40),
        ("a" * 40 + " b", "a" * 40),
        ("a" * 38 + " b", "a" * 38 + "-b"),
        ("a" * 39 + " b", "a" * 39),
        ("abc " + "b" * 40, "abc"),
        ("v2 release 3 notes", "v2-notes"),
        ("中文 only", "only"),
        ("中文", "ticket"),
        ("--leading and trailing--", "leading-and-trailing"),
        # A cut first token that is all digits is dropped like any all-digit token.
        ("1" * 41 + "x fix", "fix"),
        ("7" * 40 + "z", "ticket"),
        ("9" * 45 + "a", "ticket"),
        # A leading all-digit token has no token before it.
        ("1 foo bar", "foo-bar"),
        ("404 page not found", "page-not-found"),
        # A later token that does not fit stops the slug; a shorter one after it never fits in.
        ("a" * 30 + " " + "b" * 15 + " a", "a" * 30),
    ],
)
def test_slug_vectors(title: str, slug: str) -> None:
    assert slug_from_title(title) == slug


def test_whole_token_rule_never_cuts_into_a_key_like_pair() -> None:
    title = "a" * 33 + " PROJ-12abc"
    out = slug_from_title(title)
    assert out == "a" * 33 + "-proj"
    assert not re.search(r"proj-1", out)
    assert branch_name("AB-1", title) == "feat/AB-1-" + "a" * 33 + "-proj"


# ----------------------------------------------------------------------------------------------
# Hostile titles

HOSTILE = [
    "../../etc/passwd",
    "..\\..\\windows",
    "a/b/c",
    "-rf --force",
    "--help",
    "$(touch x) `id` ; rm -rf /",
    "feat/OTHER-1-evil",
    "refs/heads/main",
    "@{-1} HEAD^ x~1 y:z a?b *.lock",
    "name.lock",
    "line1\nline2\r\n\ttab\x00nul\x1b[31m",
    "‮evil‬ ​ zero‍width ﻿bom",
    "́́́",
    "\ud800 lone surrogate",
    "\U0001f600 emoji \U0001f4a9",
    "İstanbul ß ﬁ ①",
    "①②③ circled",
    "9" * 5000,
    "word " * 5000,
    "a-1 " * 5000,
    "KÅ kelvin angstrom",
]

SLUG_RE = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
KEY_LIKE = re.compile(r"(?<![a-z0-9])[a-z][a-z0-9]*-[0-9]+(?![a-z0-9])")


def check_slug(slug: str) -> None:
    assert SLUG_RE.fullmatch(slug), slug
    assert len(slug) <= 40
    assert not any(t.isdigit() for t in slug.split("-")), slug
    assert not KEY_LIKE.search(slug), slug


@pytest.mark.parametrize("title", HOSTILE)
def test_hostile_titles_give_safe_slugs(title: str) -> None:
    check_slug(slug_from_title(title))


@pytest.mark.parametrize("title", HOSTILE)
def test_hostile_titles_give_safe_branch_names(title: str) -> None:
    name = branch_name("ABC-12", title, "Bug", {"Bug": "fix"})
    assert re.fullmatch(r"fix/ABC-12-[a-z0-9]+(?:-[a-z0-9]+)*", name), name
    assert ".." not in name
    assert name.count("/") == 1
    check_slug(name.removeprefix("fix/ABC-12-"))


def test_other_keys_never_survive() -> None:
    for title in ["Blocked by OTHER-77", "OTHER-77", "x OTHER-77 y", "OTHER 77", "other-0077"]:
        assert "77" not in slug_from_title(title)


# ----------------------------------------------------------------------------------------------
# Property test (seeded, no extra dependency)

_PIECES = [
    "a", "b", "fix", "proj", "ABC", "x1", "12", "7", "404", "0", "-", "--", " ", "_", ".", "/",
    "Ｐ", "１", "－", "é", "中", "‮", "\x00", "\n", "-12abc", "PROJ-1",
    "AB2-30", "z" * 45, "q" * 33, "1" * 41 + "x", "7" * 42 + "z",
]  # fmt: skip


def random_title(rng: random.Random) -> str:
    return "".join(rng.choice(_PIECES) for _ in range(rng.randint(0, 25)))


def test_property_no_key_like_output() -> None:
    rng = random.Random(20261204)
    for _ in range(20000):
        title = random_title(rng)
        check_slug(slug_from_title(title))


def test_property_tokens_are_whole_tokens_of_the_title() -> None:
    rng = random.Random(7)
    for _ in range(3000):
        title = random_title(rng)
        slug = slug_from_title(title)
        tokens = slug.split("-")
        if slug == "ticket":
            continue
        folded = unicodedata.normalize("NFKD", title).encode("ascii", "ignore").decode().lower()
        source_tokens = re.sub(r"[^a-z0-9]+", "-", folded).split("-")
        # Every token after the first is a whole source token (only the first may be cut).
        assert all(t in source_tokens for t in tokens[1:])
        assert any(s.startswith(tokens[0]) for s in source_tokens)


# ----------------------------------------------------------------------------------------------
# Branch type and name


def test_branch_type_lookup() -> None:
    types = {"default": "feat", "Bug": "fix", "Story": "feature"}
    assert branch_type(types, "Bug") == "fix"
    assert branch_type(types, "bug") == "fix"
    assert branch_type(types, "Task") == "feat"
    assert branch_type(types, None) == "feat"
    assert branch_type({"Bug": "fix"}, "Task") == "feat"
    assert branch_type(None, "Task") == "feat"
    assert branch_type({"default": "chore"}, "Task") == "chore"
    assert branch_type({"default": "chore"}, "default") == "chore"


def test_branch_type_exact_beats_case_insensitive() -> None:
    assert branch_type({"bug": "a", "Bug": "b"}, "Bug") == "b"
    assert branch_type({"bug": "a", "BUG": "b"}, "Bug") == "b"  # sorted: "BUG" first


def test_branch_type_default_key_is_never_an_issue_type() -> None:
    assert branch_type({"default": "feat", "DEFAULT": "chore"}, "default") == "feat"
    assert branch_type({"DEFAULT": "chore"}, "x") == "feat"
    assert branch_type({"default": "chore", "Default": "x"}, "default") == "chore"
    assert branch_type({"default": "chore", "Default": "x"}, "DEFAULT") == "chore"


@pytest.mark.parametrize("types", [{1: "x"}, {"a": 1}, {"a": "x", 1: "y"}, {"a": None}])
def test_branch_type_rejects_non_string_keys_and_values(types: dict) -> None:  # type: ignore[type-arg]
    with pytest.raises(ConfigError) as info:
        branch_type(types, "A")
    assert info.value.key == "branch.types"


@pytest.mark.parametrize("bad", ["Feat", "1x", "", "a/b", "a" * 21, "-x", "feat\n"])
def test_branch_type_rejects_unsafe_config(bad: str) -> None:
    with pytest.raises(ConfigError):
        branch_type({"default": bad}, None)


@pytest.mark.parametrize(
    "key", ["", "-A-1", "A/B-1", "A B-1", "A-1\n", "A.B-1", "..", "A-1@{x}", "A" * 65, "Ａ-1"]
)
def test_branch_name_rejects_unsafe_key(key: str) -> None:
    with pytest.raises(ValueError, match="key"):
        branch_name(key, "title")


def test_key_is_a_whole_token_behind_the_type() -> None:
    name = branch_name("AB-7", "Fix 7 things")
    assert name == "feat/AB-7-things"
    assert name.split("/", 1)[1].startswith("AB-7-")


GOLDEN_CASES = [
    ("AB-1", "Follow up to PROJ-1 regression", "Task"),
    ("AB-2", "Fix PROJ-10 and PROJ-1", "Bug"),
    ("AB-3", "ＰＲＯＪ－１ fullwidth key", "Story"),
    ("AB-4", "a" * 33 + " PROJ-12abc", "Task"),
    ("AB-5", "Fix 404 page", "Bug"),
    ("AB-6", "", None),
    ("AB-7", "../../etc/passwd -rf", "Task"),
    ("AB-8", "‮RTL‬ title with \U0001f600", "Epic"),
    ("AB-9", "Long title " + "word " * 20, "Story"),
]


def test_golden_branch_names() -> None:
    types = {"default": "feat", "Bug": "fix", "Story": "feature"}
    out = [
        {
            "key": key,
            "title": title,
            "issue_type": issue_type,
            "branch": branch_name(key, title, issue_type, types),
        }
        for key, title, issue_type in GOLDEN_CASES
    ]
    assert_golden("branches/names.json", json.dumps(out, indent=2) + "\n")
