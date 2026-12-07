"""The bundled plugin: structure of its files, the marker reader and the packaging."""

from __future__ import annotations

import json
import os
import re
import tomllib
from pathlib import Path
from typing import Any

import pytest
import yaml

from ticket_work import bundle
from ticket_work.artifact import ArtifactError, validate_artifact
from ticket_work.bundle import BundleError, parse_marker, plugin_dir, read_marker
from ticket_work.prompt import _MARKER_RE, Facts, build_prompt

ROOT = Path(__file__).resolve().parent.parent
PLUGIN = ROOT / "plugin"
SKILL = PLUGIN / "skills" / "implement-ticket" / "SKILL.md"


def frontmatter(path: Path) -> tuple[dict[str, Any], str]:
    text = path.read_text(encoding="utf-8")
    match = re.fullmatch(r"---\n(.*?)\n---\n(.*)", text, re.S)
    assert match, "front matter missing"
    meta = yaml.safe_load(match.group(1))
    assert isinstance(meta, dict)
    return meta, match.group(2)


def test_plugin_dir_is_the_source_plugin_in_a_checkout() -> None:
    assert plugin_dir().resolve() == PLUGIN.resolve()


def test_manifest() -> None:
    manifest = json.loads((PLUGIN / ".claude-plugin" / "plugin.json").read_text())
    assert manifest["name"] == bundle.PLUGIN_NAME == "ticket-work"
    assert isinstance(manifest["description"], str) and manifest["description"]


def test_skill_frontmatter_and_name() -> None:
    meta, _ = frontmatter(SKILL)
    assert meta["name"] == "implement-ticket" == SKILL.parent.name
    assert isinstance(meta["description"], str)
    assert 0 < len(meta["description"]) <= 1024


@pytest.mark.parametrize(
    "heading", ["Trust", "Work", "Notes for later sessions", "Artifact", "Report"]
)
def test_skill_has_section(heading: str) -> None:
    _, body = frontmatter(SKILL)
    assert re.search(rf"^## {re.escape(heading)}$", body, re.M)


def test_skill_states_artifact_contract() -> None:
    _, body = frontmatter(SKILL)
    for needle in (
        "64 KiB",
        "10 MiB",
        "references/marker.md",
        "run_token",
        "skill_marker",
        "claude-session report",
        "--artifact",
        "memoctl add",
        "created: false",
        "retry_after_s",
        "kind_not_shown",
    ):
        assert needle in body, needle


def test_skill_names_no_private_content() -> None:
    text = SKILL.read_text(encoding="utf-8")
    assert "http://" not in text and "https://" not in text
    assert not re.search(r"[A-Z][A-Z0-9]+-\d+", text)  # no ticket key shaped text


def test_each_sandbox_placeholder_exists_exactly_once() -> None:
    names = {".claude", ".mcp.json", "CLAUDE.md", "CLAUDE.local.md"}
    found: dict[str, list[Path]] = {n: [] for n in names}
    for dirpath, dirnames, filenames in os.walk(PLUGIN):
        for n in dirnames + filenames:
            if n in names:
                found[n].append(Path(dirpath) / n)
    for n in names:
        assert found[n] == [PLUGIN / n], n
    assert (PLUGIN / ".claude").is_dir()
    assert (PLUGIN / ".mcp.json").is_file() and (PLUGIN / "CLAUDE.md").is_file()
    assert (PLUGIN / "CLAUDE.local.md").is_file()
    assert json.loads((PLUGIN / ".mcp.json").read_text()) == {}
    for n in ("CLAUDE.md", "CLAUDE.local.md"):
        assert 0 < (PLUGIN / n).stat().st_size < 1024


def load_profile() -> dict[str, Any]:
    doc = json.loads(bundle.profile_path(PLUGIN).read_text(encoding="utf-8"))
    assert isinstance(doc, dict)
    return doc


def test_profile_shape_and_minimality() -> None:
    doc = load_profile()
    assert set(doc) == {"permissions"}
    perms = doc["permissions"]
    assert set(perms) == {"allow", "deny"}  # no defaultMode, no additionalDirectories
    for rules in perms.values():
        assert all(isinstance(r, str) and r for r in rules)
        assert len(rules) == len(set(rules))


def test_profile_allows_edits_only_inside_the_working_directory() -> None:
    allow = load_profile()["permissions"]["allow"]
    assert "Edit(/${CWD}/**)" in allow and "Write(/${CWD}/**)" in allow
    for rule in allow:
        assert rule not in {"Edit", "Write", "Bash", "*", "Edit(*)", "Write(*)", "Bash(*)"}
        assert not rule.startswith(("Edit", "Write")) or "${CWD}" in rule
    assert {"Bash(git:*)", "Bash(gh:*)", "Bash(memoctl add:*)"} <= set(allow)
    assert {"Read", "Glob", "Grep"} <= set(allow)


def test_profile_never_allows_web_agents_or_mcp() -> None:
    allow = " ".join(load_profile()["permissions"]["allow"])
    for tool in ("WebFetch", "WebSearch", "mcp__", "NotebookEdit"):
        assert tool not in allow


@pytest.mark.parametrize(
    "path",
    [
        "~/.ssh/**",
        "~/.config/gh/**",
        "~/.config/glab-cli/**",
        "~/.aws/**",
        "~/.gnupg/**",
        "~/.netrc",
        "~/.claude/**",
        "~/.config/awkit/**",
        "~/.config/ticket-work/**",
        "~/.config/ticketctl/**",
        "~/.config/claude-session/**",
    ],
)
def test_profile_denies_read_of_credentials(path: str) -> None:
    assert f"Read({path})" in load_profile()["permissions"]["deny"]


def test_profile_denies_force_push_and_merge() -> None:
    deny = load_profile()["permissions"]["deny"]
    for rule in ("Bash(git push --force:*)", "Bash(git push -f:*)", "Bash(gh pr merge:*)"):
        assert rule in deny


def test_profile_has_no_secret_shaped_text() -> None:
    text = bundle.profile_path(PLUGIN).read_text()
    assert not re.search(r"(?i)token|password|secret_key|https?://", text.replace("gh secret", ""))


# --- marker ---------------------------------------------------------------------------------


def test_bundled_marker_matches_the_grammar() -> None:
    marker = read_marker(PLUGIN)
    assert _MARKER_RE.fullmatch(marker)
    raw = (PLUGIN / bundle.MARKER_RELPATH).read_bytes()
    assert raw == marker.encode() + b"\n"  # exactly one line, one trailing newline


def test_marker_flows_to_prompt_and_artifact_validator() -> None:
    marker = read_marker(PLUGIN)
    facts = Facts(
        key="DEMO-1",
        repo="git.example.org/team/app",
        branch="feat/demo-1",
        base="main",
        run_token="tok_ABCDEFGHIJKLMNOPQRSTUV-0123",
        skill_marker=marker,
        mode="interactive",
        actor="human:alice",
    )
    built = build_prompt({"title": "t", "description": "d"}, facts)
    assert f"- Skill marker: {marker}" in built.prompt
    with pytest.raises(ArtifactError):  # the validator accepts the string as expected value
        validate_artifact({}, keys=["DEMO-1"], skill_marker=marker, run_token=facts.run_token)


@pytest.mark.parametrize("data", [b"abc", b"abc\n", b"a.b_c:d-e\n", b"A" * 256, b"x" * 256 + b"\n"])
def test_parse_marker_accepts(data: bytes) -> None:
    assert parse_marker(data) == data.decode().removesuffix("\n")


@pytest.mark.parametrize(
    "data",
    [
        b"",
        b"\n",
        b"\n\n",
        b"abc\n\n",
        b"abc\r\n",
        b"abc \n",
        b" abc",
        b"a b",
        b"ab\ncd\n",
        b"abc\x00",
        b"a" * 257,
        b"\xff\xfe",
        "marker-é".encode(),
        "marker‮".encode(),
        "﻿abc".encode(),
        b"abc/def",
        b"<x>",
        b"$(id)",
        b"x" * 5000,
    ],
)
def test_parse_marker_rejects(data: bytes) -> None:
    with pytest.raises(BundleError):
        parse_marker(data)


def make_plugin(tmp_path: Path) -> Path:
    plugin = tmp_path / "plugin"
    (plugin / bundle.MARKER_RELPATH).parent.mkdir(parents=True)
    return plugin


def test_read_marker_from_a_custom_plugin(tmp_path: Path) -> None:
    plugin = make_plugin(tmp_path)
    (plugin / bundle.MARKER_RELPATH).write_text("m-1\n")
    assert read_marker(plugin) == "m-1"


def test_read_marker_missing(tmp_path: Path) -> None:
    with pytest.raises(BundleError) as err:
        read_marker(make_plugin(tmp_path))
    assert err.value.reason == "marker_unreadable"


def test_read_marker_refuses_symlink_directory_and_fifo(tmp_path: Path) -> None:
    plugin = make_plugin(tmp_path)
    target = tmp_path / "real.md"
    target.write_text("abc\n")
    path = plugin / bundle.MARKER_RELPATH
    path.symlink_to(target)
    with pytest.raises(BundleError):
        read_marker(plugin)
    path.unlink()
    path.mkdir()
    with pytest.raises(BundleError):
        read_marker(plugin)
    path.rmdir()
    os.mkfifo(path)
    with pytest.raises(BundleError) as err:
        read_marker(plugin)  # must not block
    assert err.value.reason == "marker_not_regular"


def test_read_marker_oversized_file_is_refused_after_a_bounded_read(tmp_path: Path) -> None:
    plugin = make_plugin(tmp_path)
    (plugin / bundle.MARKER_RELPATH).write_bytes(b"a" * 10_000_000)
    with pytest.raises(BundleError) as err:
        read_marker(plugin)
    assert err.value.reason == "marker_too_large"


def test_error_never_carries_file_text() -> None:
    with pytest.raises(BundleError) as err:
        parse_marker(b"SECRET-TEXT with space")
    assert "SECRET" not in str(err.value)


# --- packaging ------------------------------------------------------------------------------


def test_wheel_includes_the_plugin_and_the_schemas() -> None:
    cfg = tomllib.loads((ROOT / "pyproject.toml").read_text())
    force = cfg["tool"]["hatch"]["build"]["targets"]["wheel"]["force-include"]
    assert force["plugin"] == "ticket_work/plugin"
    assert force["schemas"] == "ticket_work/schemas"


def test_every_plugin_file_is_trackable() -> None:
    """No ignore pattern may hide a plugin file (the dot files must reach the wheel)."""
    patterns = [
        p.strip()
        for p in (ROOT / ".gitignore").read_text().splitlines()
        if p.strip() and not p.startswith("#")
    ]
    names = {".claude", ".mcp.json", "CLAUDE.md", "CLAUDE.local.md", "marker.md", ".gitkeep"}
    for pattern in patterns:
        assert pattern.rstrip("/") not in names
