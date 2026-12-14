"""The key-matching corpus against real branch names (spike A3, D-5).

Branch names come from public repositories, read-only: ``git ls-remote --heads`` and the head refs
of forgectl's open pull request listing. Nothing is cloned, fetched or written.
"""

from __future__ import annotations

import re
import shutil

import pytest

from tests.live.conftest import REAL_PATH, Evidence, proxy_env, tool_path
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


def splice(name: str, found: list[tuple[int, int]], *, start: str = "", end: str = "") -> str:
    """``name`` with ``start`` inserted before and ``end`` after each matched span (by position,
    right to left, so earlier spans stay valid)."""
    for lo, hi in sorted(found, reverse=True):
        name = name[:lo] + start + name[lo:hi] + end + name[hi:]
    return name


def real_branch_names(real_env: dict[str, str], evidence: Evidence) -> list[str]:
    git = tool_path("git")
    home = real_env.get("HOME")
    if not home:
        pytest.skip("HOME is not set in the real environment")
    env = {
        "PATH": REAL_PATH,
        "HOME": home,
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_SYSTEM": "/dev/null",
        **proxy_env(),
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
    if shutil.which("forgectl", path=REAL_PATH) is not None:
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
        spans: dict[str, list[tuple[int, int]]] = {}
        for m in NAIVE.finditer(name):
            canonical = keys.normalize_key(m.group(1))
            if canonical is not None:
                spans.setdefault(canonical, []).append((m.start(1), m.end(1)))
        for canonical, found in spans.items():
            tokens += len(found)
            assert keys.contains_key(name, canonical), (name, canonical)
            # A longer token never matches the shorter key: neither a digit, a letter nor an
            # underscore after it, nor a letter, digit or underscore before it. Every occurrence
            # of the key is edited (right to left), so none is left to match.
            for after in ("7", "x", "_"):
                assert not keys.contains_key(splice(name, found, end=after), canonical)
            assert not keys.contains_key(splice(name, found, start="x"), canonical)
    evidence.add("key_shaped_tokens", tokens)
    assert tokens > 0, "the corpus held no key-shaped token at all"


def test_improbable_keys_never_match_a_real_name(corpus: list[str], evidence: Evidence) -> None:
    probes = ["ZZQXV-1", "NOPEQ_X-99"]
    for probe in probes:  # positive control: the matcher does find a probe where it is present
        assert keys.contains_key(f"feature/{probe}-x", probe), probe
    assert [(n, k) for n in corpus for k in probes if keys.contains_key(n, k)] == []
    items = {f"w{i}": [k] for i, k in enumerate(probes)}
    assert [n for n in corpus if keys.match_work_items(n, items).candidates] == []
    evidence.add("probe_keys_checked", len(probes) * len(corpus))
