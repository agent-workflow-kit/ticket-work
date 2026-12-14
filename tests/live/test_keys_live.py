"""The key-matching corpus against real branch names (spike A3, D-5).

Branch names come from public repositories, read-only: ``git ls-remote --heads`` and the head refs
of forgectl's open pull request listing. Nothing is cloned, fetched or written.
"""

from __future__ import annotations

import re
import shutil

import pytest

from tests.live.conftest import Evidence, tool_path
from tests.live.runner import run_tracked
from ticket_work import keys, prlist
from ticket_work.gateway import Gateway

pytestmark = pytest.mark.live

PUBLIC_REPOS = [
    "https://github.com/cli/cli.git",
    "https://github.com/apache/kafka.git",
    "https://github.com/apache/airflow.git",
    "https://github.com/kubernetes/kubernetes.git",
    "https://github.com/hashicorp/terraform.git",
]
# A deliberately naive oracle, used only to find key-shaped tokens in real text.
NAIVE = re.compile(r"(?<![A-Za-z0-9_])([A-Za-z][A-Za-z0-9_]*-[0-9]+)(?![A-Za-z0-9_])")


def real_branch_names(real_env: dict[str, str], evidence: Evidence) -> list[str]:
    git = tool_path("git")
    env = {
        "PATH": real_env["PATH"],
        "HOME": real_env["HOME"],
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_SYSTEM": "/dev/null",
    }
    names: list[str] = []
    reached: list[str] = []
    for url in PUBLIC_REPOS:
        ran = run_tracked([git, "ls-remote", "--heads", url], env=env, timeout=90)
        if ran.code != 0:
            continue
        reached.append(url.rsplit("/", 2)[-2])
        for line in ran.stdout.splitlines():
            _, _, ref = line.partition("\trefs/heads/")
            if ref:
                names.append(ref)
    if not names:
        pytest.skip("no public repository could be listed (no network?)")
    evidence.add("repos_listed", reached)
    return names


@pytest.fixture
def corpus(real_env: dict[str, str], gateway: Gateway, evidence: Evidence) -> list[str]:
    names = real_branch_names(real_env, evidence)
    if shutil.which("forgectl", path=real_env["PATH"]) is not None:
        result = gateway.call(
            "forgectl",
            ["--json", "prs", "--repo", "github.com/cli/cli", "--state", "all", "--limit", "100"],
            check=False,
        )
        if result.exit_code == 0 and isinstance(result.data, dict):
            names += [
                i["head"]["ref"]
                for i in result.data.get("items", [])
                if isinstance(i.get("head"), dict) and isinstance(i["head"].get("ref"), str)
            ]
    evidence.add("corpus_size", len(names))
    return sorted(set(names))


def test_real_branch_names_fit_the_branch_grammar(corpus: list[str], evidence: Evidence) -> None:
    """A head ref outside the grammar makes a whole listing ``BadOutput``: count the real ones."""
    outside = [n for n in corpus if prlist.BRANCH_RE.fullmatch(n) is None]
    evidence.add("names_outside_BRANCH_RE", len(outside))
    # Characters only, never the names themselves (a name is third-party text).
    evidence.add(
        "chars_outside_BRANCH_RE",
        sorted({c for n in outside for c in n if not re.match(r"[A-Za-z0-9._/@+-]", c)}),
    )
    assert outside == [], f"{len(outside)} real branch names do not fit BRANCH_RE"


def test_every_key_shaped_token_of_a_real_name_is_matched_as_a_whole_token(
    corpus: list[str], evidence: Evidence
) -> None:
    tokens = 0
    for name in corpus:
        for token in NAIVE.findall(name):
            canonical = keys.normalize_key(token)
            if canonical is None:
                continue
            tokens += 1
            assert keys.contains_key(name, canonical), (name, canonical)
            # A longer token never matches the shorter key: neither a digit, a letter nor an
            # underscore after it, nor a letter, digit or underscore before it.
            for glued in (f"{canonical}7", f"{canonical}x", f"{canonical}_"):
                assert not keys.contains_key(name.replace(token, glued, 1), canonical)
            assert not keys.contains_key(name.replace(token, f"x{token}", 1), canonical)
    evidence.add("key_shaped_tokens", tokens)
    assert tokens > 0, "the corpus held no key-shaped token at all"


def test_improbable_keys_never_match_a_real_name(corpus: list[str], evidence: Evidence) -> None:
    probes = ["ZZQXV-1", "NOPEQ_X-99"]
    assert [(n, k) for n in corpus for k in probes if keys.contains_key(n, k)] == []
    items = {f"w{i}": [k] for i, k in enumerate(probes)}
    assert [n for n in corpus if keys.match_work_items(n, items).candidates] == []
    evidence.add("probe_keys_checked", len(probes) * len(corpus))
