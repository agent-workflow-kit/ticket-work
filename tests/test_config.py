"""Config loader: files, drop-ins, precedence, the closed environment list, validation."""

from __future__ import annotations

import errno
import json
import os
import re
import stat
from pathlib import Path
from typing import Any

import pytest
import yaml

from tests.helpers import ROOT, SCHEMAS_DIR
from ticket_work import config as cfg
from ticket_work.config import ConfigError, load_config

BOARD = """\
boards:
  main:
    site: s1
    repos:
      - {match: {}, repo: host/o/r, base: main}
"""


def write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


@pytest.fixture
def conf(tmp_path: Path) -> Path:
    """The config directory under the private XDG_CONFIG_HOME of conftest."""
    return tmp_path / "xdg-config" / "ticket-work"


def load(**kwargs: Any) -> cfg.Config:
    kwargs.setdefault("hostname", "Box.Example")
    kwargs.setdefault("user", "sam")
    return load_config(**kwargs)


# ---------------------------------------------------------------- defaults


def test_no_files_gives_the_documented_defaults() -> None:
    data = load().data
    assert data["me"] == {"name": "sam"}
    assert data["instance"] == "box.example"
    assert data["agent"]["sandbox"] == "off"
    assert data["agent"]["mode"] == "interactive"
    assert data["start"] == {"max_pending": 1, "scan_limit": 5}
    assert data["claim"] == {"ttl": None, "renew_below": 0.5, "orphan_after": "15m"}
    assert data["sync"]["call_timeout"] == "120s"
    assert data["sync"]["early_min_interval"] == "60s"
    assert data["defaults"] == {"confirm": "ask"}
    assert data["boards"] == {}


def test_setting_sources_default_depends_on_the_run_mode() -> None:
    config = load()
    assert config.setting_sources(unattended=False) == ["project"]
    assert config.setting_sources(unattended=True) == []
    assert not config.is_set("agent.setting_sources")


@pytest.mark.parametrize(
    ("hostname", "expected"),
    [
        ("My_Host", "my_host"),
        ("a b/c", "a-b-c"),
        ("", "host"),
        ("x" * 100, "x" * 64),
        ("ünï", "-n-"),
    ],
)
def test_instance_default_rule(hostname: str, expected: str) -> None:
    assert cfg.default_instance(hostname) == expected


def test_os_user_default_is_grammar_safe(monkeypatch: pytest.MonkeyPatch) -> None:
    class Entry:
        pw_name = "dom\\user name"

    monkeypatch.setattr(cfg.pwd, "getpwuid", lambda uid: Entry())
    assert cfg._os_user() == "dom-user-name"  # pyright: ignore[reportPrivateUsage]


def _schema_defaults() -> list[tuple[str, Any]]:
    schema = json.loads((SCHEMAS_DIR / "config.json").read_text(encoding="utf-8"))
    found: list[tuple[str, Any]] = []

    def walk(node: dict[str, Any], prefix: str) -> None:
        if "$ref" in node and set(node) - {"$ref", "default"} == set():
            if "default" in node:
                found.append((prefix, node["default"]))
            return
        if "default" in node:
            found.append((prefix, node["default"]))
        for name, child in node.get("properties", {}).items():
            if (
                prefix.startswith("boards")
                or prefix.startswith("repos")
                or prefix.startswith("hooks")
            ):
                continue
            walk(child, f"{prefix}.{name}" if prefix else name)

    walk(schema, "")
    return found


def test_defaults_agree_with_every_schema_default() -> None:
    data = load().data
    checked = 0
    for key, default in _schema_defaults():
        if not key or key in {"boards", "repos", "agent.setting_sources"}:
            continue
        node: Any = data
        for part in key.split("."):
            node = node[part]
        assert node == default, key
        checked += 1
    assert checked > 20


def test_board_defaults_agree_with_the_board_schema_defaults() -> None:
    schema = json.loads((SCHEMAS_DIR / "config.json").read_text(encoding="utf-8"))
    props = schema["$defs"]["board"]["properties"]
    expected = {k: v["default"] for k, v in props.items() if "default" in v}
    expected["status_map"] = schema["$defs"]["status_map"]["default"]
    expected["branch"] = {"types": props["branch"]["properties"]["types"]["default"]}
    assert cfg.board_defaults() == expected


# ---------------------------------------------------------------- files and drop-ins


def test_config_dir_follows_xdg_when_absolute_else_home(tmp_path: Path) -> None:
    assert cfg.config_dir({"XDG_CONFIG_HOME": str(tmp_path)}) == tmp_path / "ticket-work"
    home = Path.home()
    assert cfg.config_dir({}) == home / ".config" / "ticket-work"
    assert cfg.config_dir({"XDG_CONFIG_HOME": "relative/dir"}) == home / ".config" / "ticket-work"
    assert cfg.config_dir({"XDG_CONFIG_HOME": ""}) == home / ".config" / "ticket-work"


def test_main_file_then_dropins_in_lexical_order(conf: Path) -> None:
    write(conf / "config.yaml", "start: {scan_limit: 2, max_pending: 3}\n")
    write(conf / "config.d" / "20-b.yaml", "start: {scan_limit: 4}\n")
    write(conf / "config.d" / "10-a.yaml", "start: {scan_limit: 3}\n")
    config = load()
    assert config.data["start"] == {"scan_limit": 4, "max_pending": 3}
    assert [f.name for f in config.files] == ["config.yaml", "10-a.yaml", "20-b.yaml"]


def test_lexical_order_is_by_name_not_numeric(conf: Path) -> None:
    write(conf / "config.d" / "2.yaml", "start: {scan_limit: 2}\n")
    write(conf / "config.d" / "10.yaml", "start: {scan_limit: 10}\n")
    assert load().data["start"]["scan_limit"] == 2  # "2.yaml" sorts after "10.yaml"


def test_dropins_merge_mappings_and_replace_lists(conf: Path) -> None:
    write(conf / "config.yaml", BOARD + "agent: {env_allowlist: [A, B], model: m1}\n")
    write(
        conf / "config.d" / "10.yaml",
        "agent: {env_allowlist: [C]}\nboards: {main: {link_comment: true}}\n",
    )
    data = load().data
    assert data["agent"]["env_allowlist"] == ["C"]
    assert data["agent"]["model"] == "m1"
    assert data["boards"]["main"]["link_comment"] is True
    assert data["boards"]["main"]["site"] == "s1"


def test_dropin_null_replaces_a_value(conf: Path) -> None:
    write(conf / "config.yaml", "agent: {model: m1}\n")
    write(conf / "config.d" / "10.yaml", "agent: {model: null}\n")
    assert load().data["agent"]["model"] is None


def test_dropins_ignore_other_extensions_and_hidden_files(conf: Path) -> None:
    write(conf / "config.d" / "10.yaml", "start: {scan_limit: 7}\n")
    write(conf / "config.d" / "20.yml", "start: {scan_limit: 8}\n")
    write(conf / "config.d" / "30.yaml.bak", "start: {scan_limit: 9}\n")
    write(conf / "config.d" / ".40.yaml", "start: {scan_limit: 10}\n")
    (conf / "config.d" / ".50.yaml").mkdir()
    (conf / "config.d" / "sub.d").mkdir()
    assert load().data["start"]["scan_limit"] == 7


def test_broken_symlink_dropin_is_an_error(conf: Path) -> None:
    (conf / "config.d").mkdir(parents=True)
    (conf / "config.d" / "10.yaml").symlink_to(conf / "missing-target")
    with pytest.raises(ConfigError, match="broken symbolic link"):
        load()


def test_symlinked_dropin_is_followed(conf: Path, tmp_path: Path) -> None:
    target = write(tmp_path / "elsewhere.yaml", "start: {scan_limit: 6}\n")
    (conf / "config.d").mkdir(parents=True)
    (conf / "config.d" / "10.yaml").symlink_to(target)
    assert load().data["start"]["scan_limit"] == 6


def test_explicit_config_loads_only_that_file(conf: Path, tmp_path: Path) -> None:
    write(conf / "config.yaml", "start: {scan_limit: 2}\n")
    write(conf / "config.d" / "10.yaml", "start: {scan_limit: 3}\n")
    mine = write(tmp_path / "mine.yaml", "start: {max_pending: 4}\n")
    config = load(path=mine)
    assert config.data["start"] == {"max_pending": 4, "scan_limit": 5}
    assert config.files == (mine,)


def test_missing_explicit_config_is_an_error_naming_the_flag(tmp_path: Path) -> None:
    with pytest.raises(ConfigError) as info:
        load(path=tmp_path / "nope.yaml")
    assert info.value.key == "--config"


def test_main_file_that_is_a_directory_is_an_error(conf: Path) -> None:
    (conf / "config.yaml").mkdir(parents=True)
    with pytest.raises(ConfigError, match="not a file"):
        load()


def test_empty_file_and_comment_only_file_are_empty_configs(conf: Path) -> None:
    write(conf / "config.yaml", "")
    write(conf / "config.d" / "10.yaml", "# nothing\n")
    assert load().data["start"]["scan_limit"] == 5


@pytest.mark.parametrize(
    ("text", "fragment"),
    [
        ("- a\n- b\n", "mapping at the top level"),
        ("start: [unclosed\n", "invalid YAML"),
        ("start: {scan_limit: 1}\nstart: {scan_limit: 2}\n", "duplicate key"),
        ("a: &x {b: 1}\nc: *x\n", "aliases and anchors"),
        ("on: 1\n", "mapping keys must be strings"),
        ("1: 2\n", "mapping keys must be strings"),
        ("!!python/object/apply:os.system [x]\n", "invalid YAML"),
    ],
)
def test_yaml_hazards_are_refused(conf: Path, text: str, fragment: str) -> None:
    write(conf / "config.yaml", text)
    with pytest.raises(ConfigError, match=fragment):
        load()


def test_invalid_utf8_oversized_and_deep_files_are_refused(conf: Path) -> None:
    (conf).mkdir(parents=True)
    (conf / "config.yaml").write_bytes(b"start: \xff\xfe\n")
    with pytest.raises(ConfigError, match="UTF-8"):
        load()
    (conf / "config.yaml").write_text("#" + "x" * (cfg.MAX_FILE_BYTES + 1), encoding="utf-8")
    with pytest.raises(ConfigError, match="larger than"):
        load()
    (conf / "config.yaml").write_text("a: " + "[" * 5000 + "]" * 5000 + "\n", encoding="utf-8")
    with pytest.raises(ConfigError):
        load()


def test_too_many_dropins_are_refused(conf: Path) -> None:
    for i in range(cfg.MAX_DROPINS + 1):
        write(conf / "config.d" / f"{i:04d}.yaml", "")
    with pytest.raises(ConfigError, match="more than"):
        load()


# ---------------------------------------------------------------- validation


def key_of(text: str, conf: Path) -> ConfigError:
    write(conf / "config.yaml", text)
    with pytest.raises(ConfigError) as info:
        load()
    return info.value


def test_unknown_top_level_key_is_named(conf: Path) -> None:
    error = key_of("surprise: 1\n", conf)
    assert error.key == "surprise"
    assert "unknown key" in str(error)


def test_unknown_nested_and_board_keys_are_named(conf: Path) -> None:
    assert key_of("agent: {nope: 1}\n", conf).key == "agent.nope"
    assert key_of(BOARD + "    extra: 1\n", conf).key == "boards.main.extra"


def test_wrong_type_names_the_key(conf: Path) -> None:
    error = key_of("start: {scan_limit: many}\n", conf)
    assert error.key == "start.scan_limit"
    assert "integer" in str(error)


def test_bool_is_not_an_integer(conf: Path) -> None:
    assert key_of("start: {scan_limit: true}\n", conf).key == "start.scan_limit"


def test_value_outside_an_enum_names_the_key(conf: Path) -> None:
    error = key_of("agent: {sandbox: strict}\n", conf)
    assert error.key == "agent.sandbox"
    assert "off, 'preferred'" in str(error) or "'off'" in str(error)


def test_bare_off_is_a_yaml_boolean_with_a_hint(conf: Path) -> None:
    error = key_of("agent: {sandbox: off}\n", conf)
    assert error.key == "agent.sandbox"
    assert "quote it" in str(error)


@pytest.mark.parametrize(
    ("text", "key"),
    [
        ("start: {scan_limit: 0}\n", "start.scan_limit"),
        ("start: {scan_limit: 21}\n", "start.scan_limit"),
        ("claim: {orphan_after: 4m}\n", "claim.orphan_after"),
        ("claim: {renew_below: 0}\n", "claim.renew_below"),
        ("claim: {renew_below: 1.5}\n", "claim.renew_below"),
        ("claim: {renew_below: .nan}\n", "claim.renew_below"),
        ("claim: {renew_below: .inf}\n", "claim.renew_below"),
        ("sync: {call_timeout: 4s}\n", "sync.call_timeout"),
        ("sync: {call_timeout: 31m}\n", "sync.call_timeout"),
        ("sync: {early_min_interval: 25h}\n", "sync.early_min_interval"),
        ("sync: {early_min_interval: 1000s}\n", "sync.early_min_interval"),
        ("sync: {early_min_interval: 1m30s}\n", "sync.early_min_interval"),
        ("sync: {early_min_interval: -1s}\n", "sync.early_min_interval"),
        ("sync: {overlap: 1hour}\n", "sync.overlap"),
        ("pending: {expiry: 30s}\n", "pending.expiry"),
        ("instance: 'a b'\n", "instance"),
        ("me: {name: 'a/b'}\n", "me.name"),
        ("jobs: {queue: '-x'}\n", "jobs.queue"),
        ("agent: {setting_sources: [project, project]}\n", "agent.setting_sources"),
        ("agent: {setting_sources: [global]}\n", "agent.setting_sources[0]"),
        ("defaults: {confirm: sometimes}\n", "defaults.confirm"),
        ("tools: {rm: /bin/rm}\n", "tools.rm"),
        ("hooks: {pre-nothing: []}\n", "hooks.pre-nothing"),
        ("hooks: {post-link: [{cmd: x, timeout: 601}]}\n", "hooks.post-link[0].timeout"),
        ("repos: {'bad id': {}}\n", "repos"),
        ("repos: {h/o/r: {jobs: {}}}\n", "repos.h/o/r.jobs"),
        ("repos: {h/o/r: {agent: {mode: other}}}\n", "repos.h/o/r.agent.mode"),
    ],
)
def test_value_errors_name_the_key(conf: Path, text: str, key: str) -> None:
    error = key_of(text, conf)
    assert error.key is not None and error.key.startswith(key.split(" ")[0])
    assert key in str(error) or error.key == key or key == "repos"


def test_trailing_newline_does_not_satisfy_an_anchored_pattern(conf: Path) -> None:
    error = key_of('sync: {overlap: "30m\\n"}\n', conf)
    assert error.key == "sync.overlap"


def test_board_requires_site_and_repos(conf: Path) -> None:
    assert key_of("boards: {main: {repos: [{match: {}, repo: r, base: b}]}}\n", conf).key == (
        "boards.main.site"
    )
    assert key_of("boards: {main: {site: s1}}\n", conf).key == "boards.main.repos"


def test_trusted_authors_star_cannot_be_combined(conf: Path) -> None:
    error = key_of(BOARD + '    trusted_authors: ["*", "acct1"]\n', conf)
    assert error.key == "boards.main.trusted_authors"


def test_started_rule_cannot_be_never(conf: Path) -> None:
    text = BOARD + "    status_map:\n      started: {to: A, from: [B], confirm: never}\n"
    assert key_of(text, conf).key is not None


def test_two_boards_for_one_site_are_refused(conf: Path) -> None:
    text = BOARD + "  other:\n    site: s1\n    repos:\n      - {match: {}, repo: r, base: b}\n"
    error = key_of(text, conf)
    assert error.key == "boards.other.site"
    assert "already used" in str(error)


def test_defaults_confirm_never_cannot_reach_started(conf: Path) -> None:
    text = (
        "defaults: {confirm: never}\n"
        + BOARD
        + "    status_map:\n      started: {to: A, from: [B]}\n"
    )
    assert key_of(text, conf).key == "boards.main.status_map.started.confirm"


def test_defaults_confirm_never_is_fine_with_an_explicit_started_confirm(conf: Path) -> None:
    text = (
        "defaults: {confirm: never}\n"
        + BOARD
        + "    status_map:\n      started: {to: A, from: [B], confirm: ask}\n"
    )
    write(conf / "config.yaml", text)
    assert load().data["defaults"]["confirm"] == "never"


def test_errors_list_every_problem_up_to_a_cap(conf: Path) -> None:
    error = key_of("start: {scan_limit: 0, max_pending: 0}\nzzz: 1\n", conf)
    keys = {e["key"] for e in error.errors}
    assert {"start.scan_limit", "start.max_pending", "zzz"} <= keys
    many = "\n".join(f"k{i}: 1" for i in range(100))
    assert len(key_of(many, conf).errors) == cfg.MAX_REPORTED_ERRORS


def test_hostile_values_are_escaped_and_truncated_in_messages(conf: Path) -> None:
    error = key_of('agent: {sandbox: "x\\ny\\u202e' + "z" * 500 + '"}\n', conf)
    message = str(error)
    assert "\n" not in message and "\u202e" not in message
    assert len(message) < 600


def test_unicode_and_huge_unknown_key_names_are_safe(conf: Path) -> None:
    error = key_of('"k\\n\u00e9' + "k" * 500 + '": 1\n', conf)
    assert "\n" not in str(error)
    assert len(str(error)) < 600


def test_full_valid_config_loads_and_validates(conf: Path) -> None:
    write(
        conf / "config.yaml",
        BOARD + "    queue_board: q\n    trusted_authors: ['*']\n"
        "    status_map:\n      started: {to: A, from: [B], sprint: 12}\n"
        "      pr_merged: {to: Done, resolution: Done, confirm: never}\n"
        "repos:\n  host/o/r:\n    agent: {mode: headless, setting_sources: [project]}\n",
    )
    data = load().data
    assert data["boards"]["main"]["branch"] == {"types": {"default": "feat"}}
    assert data["boards"]["main"]["preconditions"] == []


# ---------------------------------------------------------------- the example config


def test_example_config_is_valid_and_loads(tmp_path: Path) -> None:
    schema = json.loads((SCHEMAS_DIR / "config.json").read_text(encoding="utf-8"))
    document = yaml.safe_load((ROOT / "config.example.yaml").read_text(encoding="utf-8"))
    cfg.validate_data(document)
    assert document is not None and schema
    config = load(path=ROOT / "config.example.yaml")
    assert config.data["boards"]["main"]["site"] == "example"
    assert config.data["agent"]["sandbox"] == "off"


def test_example_config_has_no_duplicate_or_alias_hazards() -> None:
    assert load_config(ROOT / "config.example.yaml", env={}).files == (
        ROOT / "config.example.yaml",
    )


# ---------------------------------------------------------------- environment


def test_closed_list_matches_the_interface_document() -> None:
    text = (ROOT / "docs" / "interface.md").read_text(encoding="utf-8")
    section = text.split("## Environment variables", 1)[1].split("\n## ", 1)[0]
    first_sentence = section.split("Safety, path", 1)[0]
    documented = set(re.findall(r"`([a-z_]+(?:\.[a-z_]+)?)`", first_sentence))
    documented.discard("__")
    assert documented == set(cfg.ENV_OVERRIDE_KEYS)


def test_env_name_rule() -> None:
    assert cfg.env_name("sync.reread_open_after") == "TICKET_WORK_SYNC__REREAD_OPEN_AFTER"
    assert cfg.env_name("instance") == "TICKET_WORK_INSTANCE"
    assert len(cfg.ENV_OVERRIDES) == 12


def test_every_listed_variable_overrides_the_file(conf: Path) -> None:
    write(conf / "config.yaml", "")
    values = {
        "me.name": "envname",
        "instance": "envbox",
        "jobs.kill_grace": "3m",
        "sync.overlap": "2h",
        "sync.reread_open_after": "2h",
        "sync.pr_idle_after": "3d",
        "claim.ttl": "4h",
        "claim.renew_below": "0.25",
        "pending.start_expiry": "2h",
        "pending.expiry": "2d",
        "retention.work": "10d",
        "retention.pending": "5d",
    }
    assert set(values) == set(cfg.ENV_OVERRIDE_KEYS)
    env = {cfg.env_name(k): v for k, v in values.items()}
    config = load(env={"XDG_CONFIG_HOME": str(conf.parent), **env})
    for key, value in values.items():
        expected: Any = float(value) if key == "claim.renew_below" else value
        assert config.get(key) == expected, key
    assert set(config.env_applied) == set(env)


def test_environment_beats_the_file_and_the_file_beats_defaults(conf: Path) -> None:
    write(conf / "config.yaml", "sync: {overlap: 2h, pr_idle_after: 3d}\n")
    config = load(env={"XDG_CONFIG_HOME": str(conf.parent), "TICKET_WORK_SYNC__OVERLAP": "5h"})
    assert config.get("sync.overlap") == "5h"
    assert config.get("sync.pr_idle_after") == "3d"
    assert config.get("sync.reread_open_after") == "1h"


def test_environment_applies_with_an_explicit_config_file(tmp_path: Path) -> None:
    mine = write(tmp_path / "mine.yaml", "sync: {overlap: 2h}\n")
    config = load(path=mine, env={"TICKET_WORK_SYNC__OVERLAP": "9h"})
    assert config.get("sync.overlap") == "9h"


@pytest.mark.parametrize(
    ("name", "value", "key"),
    [
        ("TICKET_WORK_SYNC__OVERLAP", "soon", "sync.overlap"),
        ("TICKET_WORK_SYNC__OVERLAP", "", "sync.overlap"),
        ("TICKET_WORK_SYNC__OVERLAP", "1h\n", "sync.overlap"),
        ("TICKET_WORK_CLAIM__RENEW_BELOW", "high", "claim.renew_below"),
        ("TICKET_WORK_CLAIM__RENEW_BELOW", "nan", "claim.renew_below"),
        ("TICKET_WORK_CLAIM__RENEW_BELOW", "1_0", "claim.renew_below"),
        ("TICKET_WORK_CLAIM__RENEW_BELOW", "2", "claim.renew_below"),
        ("TICKET_WORK_CLAIM__TTL", "null", "claim.ttl"),
        ("TICKET_WORK_ME__NAME", "a/b", "me.name"),
        ("TICKET_WORK_INSTANCE", "x" * 65, "instance"),
        ("TICKET_WORK_PENDING__EXPIRY", "30s", "pending.expiry"),
    ],
)
def test_invalid_environment_value_names_the_variable_and_never_echoes_it(
    name: str, value: str, key: str
) -> None:
    with pytest.raises(ConfigError) as info:
        load(env={name: value})
    assert info.value.key == key
    assert info.value.source == name
    assert name in str(info.value)
    exc = info.value
    for shown in (str(exc), repr(exc), json.dumps(exc.details()), repr(exc.__cause__)):
        assert value == "" or value not in shown
    assert exc.__cause__ is None
    assert exc.__context__ is None


def _env_variants(key: str) -> list[str]:
    """Spellings that are not the documented variable of ``key``."""
    name = cfg.env_name(key)
    body = name.removeprefix(cfg.ENV_PREFIX)
    return [
        "ticket_work_" + body.lower(),
        cfg.ENV_PREFIX + body.lower(),
        cfg.ENV_PREFIX + body.title(),
        cfg.ENV_PREFIX + body.replace("__", "_"),
        cfg.ENV_PREFIX + body.replace("__", "."),
        cfg.ENV_PREFIX + body + "_",
        cfg.ENV_PREFIX + "_" + body,
        cfg.ENV_PREFIX + body + " ",
        name + "X",
        "X" + name,
        cfg.ENV_PREFIX + cfg.ENV_PREFIX + body,
    ]


def test_unlisted_variables_have_no_effect_property() -> None:
    """Every schema key outside the closed list, in its documented env spelling, is ignored,
    and so is every misspelling of a listed variable."""
    baseline = load(env={}).data
    all_keys = cfg.schema_key_paths()
    unlisted = [p for p in all_keys if p not in cfg.ENV_OVERRIDE_KEYS]
    assert "agent.sandbox" in unlisted and "claim.orphan_after" in unlisted
    assert len(unlisted) > 20
    assert set(cfg.ENV_OVERRIDE_KEYS) <= set(all_keys)
    # Documented spelling of the unlisted keys.
    env = {cfg.env_name(p): "hostile-value" for p in unlisted}
    env.update({"TICKET_WORK_UPDATE_GOLDEN": "1", "TICKET_WORK_HOOK": "x", "TICKET_WORK_ID": "x"})
    config = load(env=env)
    assert config.data == baseline
    assert config.env_applied == ()
    # Variants of every key, listed or not, one variable at a time.
    checked = 0
    for key in all_keys:
        for variant in _env_variants(key):
            if variant in cfg.ENV_OVERRIDES:  # e.g. "instance" has no "__" to replace
                continue
            config = load(env={variant: "9h"})
            assert config.data == baseline, variant
            assert config.env_applied == (), variant
            checked += 1
    assert checked > 200


def test_unlisted_safety_variables_do_not_change_the_effective_value() -> None:
    env = {
        "TICKET_WORK_AGENT__SANDBOX": "required",
        "TICKET_WORK_AGENT__SETTING_SOURCES": "user",
        "TICKET_WORK_CLAIM__ORPHAN_AFTER": "5m",
        "TICKET_WORK_START__SCAN_LIMIT": "20",
        "TICKET_WORK_SYNC__CALL_TIMEOUT": "5s",
        "TICKET_WORK_DEFAULTS__CONFIRM": "auto",
        "TICKET_WORK_BOARDS": "{}",
    }
    config = load(env=env)
    assert config.effective("agent.sandbox") == "off"
    assert config.effective("start.scan_limit") == 5
    assert config.effective("defaults.confirm") == "ask"


def test_environment_lookups_use_only_xdg_and_listed_names() -> None:
    """The mapping handed to the loader is only asked for XDG_CONFIG_HOME and the listed names
    (the home directory comes from the process through ``Path.home()``, not from this mapping)."""

    class Spy(dict[str, str]):
        seen: list[str]

        def __init__(self) -> None:
            super().__init__()
            self.seen = []

        def get(self, key: str, default: Any = None) -> Any:  # type: ignore[override]
            self.seen.append(key)
            return default

        def __contains__(self, key: object) -> bool:
            self.seen.append(str(key))
            return False

        def __getitem__(self, key: str) -> str:
            self.seen.append(key)
            raise KeyError(key)

    spy = Spy()
    load(env=spy)
    assert set(spy.seen) <= {"XDG_CONFIG_HOME", *cfg.ENV_OVERRIDES}


# ---------------------------------------------------------------- precedence


REPO_CONFIG = """\
agent: {mode: headless, sandbox: preferred, setting_sources: [user]}
cleanup: {teardown: true}
restore_on_failure: true
repos:
  host/o/r:
    agent: {mode: interactive, setting_sources: [project, local]}
    cleanup: {teardown: false}
    restore_on_failure: false
  host/o/bare: {}
"""


def test_flag_beats_repo_beats_global_beats_default(conf: Path) -> None:
    write(conf / "config.yaml", REPO_CONFIG)
    config = load()
    assert config.effective("agent.mode", repo_id="host/o/r") == "interactive"
    assert config.effective("agent.mode", repo_id="host/o/r", flag="headless") == "headless"
    assert config.effective("agent.mode", repo_id="host/o/bare") == "headless"
    assert config.effective("agent.mode", repo_id="host/o/unknown") == "headless"
    assert config.effective("agent.mode") == "headless"
    assert config.effective("agent.skill", repo_id="host/o/r") == "ticket-work:implement-ticket"
    assert config.effective("cleanup.teardown", repo_id="host/o/r") is False
    assert config.effective("cleanup.teardown", repo_id="host/o/bare") is True
    assert config.effective("restore_on_failure", repo_id="host/o/r") is False


def test_repo_override_applies_only_to_the_documented_keys(conf: Path) -> None:
    write(conf / "config.yaml", REPO_CONFIG)
    config = load()
    assert config.effective("start.scan_limit", repo_id="host/o/r") == 5
    assert config.effective("sync.overlap", repo_id="host/o/r") == "1h"


def test_environment_sits_between_repo_and_global(conf: Path) -> None:
    write(conf / "config.yaml", "repos: {h/o/r: {agent: {model: repo-model}}}\n")
    config = load(env={"XDG_CONFIG_HOME": str(conf.parent), "TICKET_WORK_INSTANCE": "e"})
    assert config.effective("instance", repo_id="h/o/r") == "e"
    assert config.effective("agent.model", repo_id="h/o/r") == "repo-model"


def test_setting_sources_precedence(conf: Path) -> None:
    write(conf / "config.yaml", REPO_CONFIG)
    config = load()
    assert config.setting_sources(unattended=False, repo_id="host/o/r") == ["project", "local"]
    assert config.setting_sources(unattended=True, repo_id="host/o/r") == ["project", "local"]
    assert config.setting_sources(unattended=False, repo_id="host/o/bare") == ["user"]
    # The global value never reaches an unattended run, and an absent repo key is no opt-in.
    assert config.setting_sources(unattended=True, repo_id="host/o/bare") == []
    assert config.setting_sources(unattended=True) == []
    assert config.setting_sources(unattended=True, flag=["local"]) == ["local"]
    assert config.is_set("agent.setting_sources")


def test_rule_confirm_falls_back_to_the_default(conf: Path) -> None:
    write(conf / "config.yaml", "defaults: {confirm: auto}\n")
    config = load()
    assert config.rule_confirm({"to": "x"}) == "auto"
    assert config.rule_confirm({"to": "x", "confirm": "never"}) == "never"


def test_returned_values_are_copies(conf: Path) -> None:
    config = load()
    config.get("agent.env_allowlist").append("X")
    config.effective("agent.env_allowlist").append("Y")
    assert config.get("agent.env_allowlist") == []


def test_deep_merge_does_not_mutate_its_arguments() -> None:
    base = {"a": {"b": [1]}, "c": 1}
    over = {"a": {"b": [2], "d": 3}}
    merged = cfg.deep_merge(base, over)
    merged["a"]["b"].append(9)
    assert base == {"a": {"b": [1]}, "c": 1}
    assert over == {"a": {"b": [2], "d": 3}}


# ---------------------------------------------------------------- round 1 fixes


def _error_for(text: str, conf: Path) -> ConfigError:
    write(conf / "config.yaml", text)
    with pytest.raises(ConfigError) as info:
        load()
    return info.value


@pytest.mark.parametrize(
    "text",
    [
        "start: {scan_limit: " + "9" * 5000 + "}\n",
        "sync: {overlap: 2001-13-45}\n",
        "start: {scan_limit: !!int abc}\n",
        "claim: {renew_below: !!float abc}\n",
        "a: !!bool x\n",
        "a: !!timestamp x\n",
    ],
)
def test_scalar_constructor_failures_are_config_errors(conf: Path, text: str) -> None:
    error = _error_for(text, conf)
    assert str(conf / "config.yaml") in str(error)
    assert "line 1" in str(error)
    assert "9" * 50 not in str(error)
    assert "abc" not in str(error)


def test_huge_number_in_data_does_not_crash_the_message() -> None:
    assert len(cfg._show(10**5000)) <= cfg.MAX_SHOWN  # pyright: ignore[reportPrivateUsage]
    with pytest.raises(ConfigError) as info:
        cfg.validate_data({"start": {"scan_limit": 10**5000}})
    assert info.value.key == "start.scan_limit"


@pytest.mark.parametrize(
    "text",
    [
        "start: {scan_limit: " + "9" * 5000 + "}\n",
        "sync: {overlap: 2001-13-45}\n",
        "start: {scan_limit: !!int abc}\n",
        "claim: {renew_below: !!float abc}\n",
        "a: !!bool x\n",
        "a: !!timestamp x\n",
    ],
)
def test_scalar_constructor_failures_exit_two_through_the_cli(tmp_path: Path, text: str) -> None:
    from tests.helpers import run_cli

    path = write(tmp_path / "bad.yaml", text)
    result = run_cli("--json", "--config", str(path), "list")
    assert result.returncode == 2, result.stderr
    assert json.loads(result.stdout)["error"]["reason"] == "invalid_config"
    assert "Traceback" not in result.stderr


@pytest.mark.parametrize(
    ("text", "fragment"),
    [
        ("a: &x 1\n", "aliases and anchors"),
        ("a: &x {b: 1}\n", "aliases and anchors"),
        ("a: &x [1]\n", "aliases and anchors"),
        ("base: {x: 1}\nstart:\n  <<: {scan_limit: 2}\n", "merge keys"),
        ("start:\n  <<: {scan_limit: 2}\n  max_pending: 3\n", "merge keys"),
        ("start:\n  <<: {max_pending: 2}\n  max_pending: 3\n", "merge keys"),
    ],
)
def test_anchors_and_merge_keys_are_refused(conf: Path, text: str, fragment: str) -> None:
    write(conf / "config.yaml", text)
    with pytest.raises(ConfigError, match=fragment):
        load()


def test_quoted_merge_marker_is_an_ordinary_key(conf: Path) -> None:
    error = _error_for("start: {'<<': 1}\n", conf)
    assert error.key == "start.<<"


def _skip_if_root() -> None:
    if os.geteuid() == 0:
        pytest.skip("permission bits do not bind root")


def test_unreadable_explicit_config_is_an_error(tmp_path: Path) -> None:
    _skip_if_root()
    locked = tmp_path / "locked"
    locked.mkdir()
    target = write(locked / "c.yaml", "")
    locked.chmod(0o600)
    try:
        with pytest.raises(ConfigError) as info:
            load(path=target)
    finally:
        locked.chmod(0o700)
    assert info.value.key == "--config"
    assert info.value.source == str(target)
    assert "Permission denied" in str(info.value)


def test_unsearchable_config_directory_is_an_error_not_a_silent_skip(conf: Path) -> None:
    _skip_if_root()
    write(conf / "config.yaml", "start: {scan_limit: 7}\n")
    conf.chmod(0o600)
    try:
        with pytest.raises(ConfigError) as info:
            load()
    finally:
        conf.chmod(0o700)
    assert "Permission denied" in str(info.value)


def test_unsearchable_dropin_directory_is_an_error_not_dropped_dropins(conf: Path) -> None:
    _skip_if_root()
    write(conf / "config.d" / "10.yaml", "start: {scan_limit: 7}\n")
    (conf / "config.d").chmod(0o444)
    try:
        with pytest.raises(ConfigError) as info:
            load()
    finally:
        (conf / "config.d").chmod(0o700)
    assert "Permission denied" in str(info.value)


def test_stat_failure_other_than_missing_is_a_config_error(
    conf: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Python 3.12 ``exists()`` raises PermissionError; the loader must not."""
    write(conf / "config.yaml", "")
    real = os.stat

    def refuse(path: Any, *args: Any, **kwargs: Any) -> Any:
        if str(path).endswith("config.yaml"):
            raise PermissionError(errno.EACCES, "Permission denied")
        return real(path, *args, **kwargs)

    monkeypatch.setattr(cfg.os, "stat", refuse)
    with pytest.raises(ConfigError, match="Permission denied"):
        load()


def test_directory_named_like_a_dropin_is_an_error(conf: Path) -> None:
    (conf / "config.d" / "sub.yaml").mkdir(parents=True)
    with pytest.raises(ConfigError, match="not a regular file") as info:
        load()
    assert info.value.source == str(conf / "config.d" / "sub.yaml")


def test_fifo_named_like_a_dropin_is_an_error_and_does_not_block(conf: Path) -> None:
    (conf / "config.d").mkdir(parents=True)
    os.mkfifo(conf / "config.d" / "10.yaml")
    with pytest.raises(ConfigError, match="not a regular file"):
        load()


def test_symlink_to_a_directory_dropin_is_not_called_broken(conf: Path, tmp_path: Path) -> None:
    (conf / "config.d").mkdir(parents=True)
    (conf / "config.d" / "10.yaml").symlink_to(tmp_path)
    with pytest.raises(ConfigError) as info:
        load()
    assert "not a regular file" in str(info.value)
    assert "broken" not in str(info.value)


@pytest.mark.skipif(not os.path.exists("/dev/zero"), reason="needs /dev/zero")
def test_symlink_to_a_device_dropin_is_refused(conf: Path) -> None:
    (conf / "config.d").mkdir(parents=True)
    (conf / "config.d" / "10.yaml").symlink_to("/dev/zero")
    with pytest.raises(ConfigError, match="not a regular file"):
        load()


def test_explicit_config_that_is_a_directory_or_fifo_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="not a regular file"):
        load(path=tmp_path)
    fifo = tmp_path / "f.yaml"
    os.mkfifo(fifo)
    with pytest.raises(ConfigError, match="not a regular file"):
        load(path=fifo)


def test_main_file_broken_symlink_and_fifo_are_errors(conf: Path) -> None:
    conf.mkdir(parents=True)
    (conf / "config.yaml").symlink_to(conf / "gone")
    with pytest.raises(ConfigError, match="broken symbolic link"):
        load()
    (conf / "config.yaml").unlink()
    os.mkfifo(conf / "config.yaml")
    with pytest.raises(ConfigError, match="not a file"):
        load()
    assert stat.S_ISFIFO(os.stat(conf / "config.yaml").st_mode)


def test_env_error_leaves_no_value_in_cause_or_context() -> None:
    with pytest.raises(ConfigError) as info:
        load(env={"TICKET_WORK_SYNC__OVERLAP": "sekrit-value"})
    exc = info.value
    assert exc.__cause__ is None and exc.__context__ is None
    assert "sekrit-value" not in repr(exc.__cause__) + repr(exc.__context__)


def test_map_key_pattern_failure_names_the_key_itself(conf: Path) -> None:
    error = key_of(
        "boards:\n  Bad Name:\n    site: s1\n    repos: [{match: {}, repo: r, base: b}]\n", conf
    )
    assert error.key == "boards.Bad Name"


def test_control_characters_report_a_reason_and_position(conf: Path) -> None:
    write(conf / "config.yaml", "start: {scan_limit: 1}\nme: {name: \x07}\n")
    with pytest.raises(ConfigError) as info:
        load()
    message = str(info.value)
    assert "special characters are not allowed" in message
    assert "position" in message
    assert "\x07" not in message


@pytest.mark.parametrize(
    "value",
    ["1", "30", "600", "1s", "30s", "600s", "1m", "10m", "1000ms", "600000ms"],
)
def test_hook_timeout_accepts_one_to_six_hundred_seconds(conf: Path, value: str) -> None:
    write(conf / "config.yaml", f"hooks: {{post-link: [{{cmd: x, timeout: '{value}'}}]}}\n")
    if value.isdigit():
        write(conf / "config.yaml", f"hooks: {{post-link: [{{cmd: x, timeout: {value}}}]}}\n")
    assert load().data["hooks"]["post-link"][0]["timeout"] == (
        int(value) if value.isdigit() else value
    )


@pytest.mark.parametrize(
    "value",
    ["0", "601", "0s", "601s", "10ms", "999ms", "600001ms", "11m", "1h", "1d", "999999w", "0m"],
)
def test_hook_timeout_rejects_everything_else(conf: Path, value: str) -> None:
    literal = value if value.isdigit() else f"'{value}'"
    error = _error_for(f"hooks: {{post-link: [{{cmd: x, timeout: {literal}}}]}}\n", conf)
    assert error.key == "hooks.post-link[0].timeout"


@pytest.mark.parametrize(
    "text",
    ["start: {max_pending: 2.0}\n", "start: {scan_limit: 5.0}\n", "start: {scan_limit: 1e1}\n"],
)
def test_integer_keys_reject_floats(conf: Path, text: str) -> None:
    error = _error_for(text, conf)
    assert error.key is not None and error.key.startswith("start.")
    assert "integer" in str(error)


def test_integer_keys_still_reject_bool_and_accept_ints(conf: Path) -> None:
    assert _error_for("start: {scan_limit: true}\n", conf).key == "start.scan_limit"
    write(conf / "config.yaml", "start: {scan_limit: 6}\n")
    assert load().data["start"]["scan_limit"] == 6


def test_effective_refuses_setting_sources_and_repo_sections(conf: Path) -> None:
    write(conf / "config.yaml", REPO_CONFIG)
    config = load()
    with pytest.raises(ValueError, match="setting_sources"):
        config.effective("agent.setting_sources")
    with pytest.raises(ValueError, match="setting_sources"):
        config.effective("agent.setting_sources", repo_id="host/o/r")
    with pytest.raises(ValueError, match="leaf"):
        config.effective("agent", repo_id="host/o/r")
    assert config.effective("agent")["mode"] == "headless"
    assert config.effective("agent.mode", repo_id="host/o/r") == "interactive"


def test_board_check_errors_carry_the_source_files(conf: Path) -> None:
    text = BOARD + "  other:\n    site: s1\n    repos:\n      - {match: {}, repo: r, base: b}\n"
    error = key_of(text, conf)
    assert error.source == str(conf / "config.yaml")
    never = "defaults: {confirm: never}\n" + BOARD + "    status_map:\n      started: {to: A}\n"
    assert key_of(never, conf).source == str(conf / "config.yaml")
