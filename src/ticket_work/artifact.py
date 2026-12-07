"""The artifact validator (docs/interface.md, Slot contract, Artifact).

The agent writes the artifact, so it is untrusted: the file is opened without following a symbolic
link, must be a regular file of at most 64 KiB whose size and sha256 equal what claude-session
froze, and is parsed strictly (UTF-8, no duplicate keys, no non-finite numbers). The function
``validate_artifact`` is the one validator, used by the job command and by ``sync``. It raises
``ArtifactError`` (never anything else for a hostile input): ``detail`` is ``artifact_missing`` or
``artifact_invalid`` (the attention details of ``agent_failed``) and ``reason`` is a word of the
closed set ``REASONS``. No error carries artifact text.

Pure apart from reading the one file; no subprocess. The caller passes the expected values (the
keys of the work item, the skill marker of the bundled reference file and the work item's run
token); this module knows none of them.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import stat
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from typing import Any, Final

from ticket_work.prompt import RUN_TOKEN_RE
from ticket_work.schemafiles import validator

MAX_ARTIFACT_BYTES: Final = 64 * 1024
SCHEMA_NAME: Final = "artifact-implement.json"
REASONS: Final = frozenset(
    {
        "no_report",
        "no_artifact",
        "not_done",
        "implicit",
        "bad_reference",
        "too_large",
        "unreadable",
        "not_regular",
        "size_mismatch",
        "hash_mismatch",
        "not_json",
        "schema",
        "duplicate_pr",
        "wrong_ticket",
        "wrong_marker",
        "wrong_token",
    }
)
_REQUIRED: Final = frozenset(
    {"schema_version", "ticket", "branch", "prs", "summary", "skill_marker", "run_token"}
)
_REF_KEYS: Final = frozenset({"name", "path", "sha256", "size"})
_SHA_RE: Final = re.compile(r"[0-9a-f]{64}")
# A pull request url: http(s), a bare host[:port] authority (no userinfo, no escapes, no backslash),
# then an optional path, query or fragment of printable ASCII without ``@`` or a backslash.
_URL_RE: Final = re.compile(
    r"https?://[A-Za-z0-9.-]+(?::[0-9]{1,5})?(?:[/?#][\x21-\x3f\x41-\x5b\x5d-\x7e]*)?"
)
_MAX_PATH: Final = 4096
_MAX_NAME: Final = 256


class ArtifactError(Exception):
    """An artifact that is missing or invalid. The message is built from ``detail`` and
    ``reason`` only."""

    def __init__(self, detail: str, reason: str) -> None:
        super().__init__(f"{detail}: {reason}")
        self.detail = detail
        self.reason = reason


def _invalid(reason: str) -> ArtifactError:
    return ArtifactError("artifact_invalid", reason)


@dataclass(frozen=True)
class ValidArtifact:
    """The fields ticket-work keeps. ``summary`` is untrusted and only its hash is kept."""

    ticket: str
    branch: str
    prs: tuple[str, ...]
    summary_sha256: str

    def stored(self) -> dict[str, Any]:
        """The ``last_artifact`` record: every url is ``unverified`` until the Read step."""
        return {
            "prs": [{"url": url, "pr_id": None, "verdict": "unverified"} for url in self.prs],
            "branch": self.branch,
            "summary_sha256": self.summary_sha256,
        }


@dataclass(frozen=True)
class _Ref:
    path: str
    sha256: str
    size: int


def _reference(result: object) -> _Ref:
    run = result.get("run") if isinstance(result, Mapping) else None
    report = run.get("report") if isinstance(run, Mapping) else None
    if not isinstance(report, Mapping):
        raise ArtifactError("artifact_missing", "no_report")
    if report.get("status") != "done":
        raise _invalid("not_done")
    ref = report.get("artifact")
    if ref is None:
        raise ArtifactError("artifact_missing", "no_artifact")
    if report.get("implicit") is not False:
        raise _invalid("implicit")
    if not isinstance(ref, Mapping) or set(ref) != _REF_KEYS:
        raise _invalid("bad_reference")
    name, path, sha, size = ref["name"], ref["path"], ref["sha256"], ref["size"]
    if not isinstance(name, str) or len(name) > _MAX_NAME:
        raise _invalid("bad_reference")
    if not isinstance(path, str) or not 1 <= len(path) <= _MAX_PATH or "\x00" in path:
        raise _invalid("bad_reference")
    if not path.startswith("/"):
        raise _invalid("bad_reference")
    if not isinstance(sha, str) or _SHA_RE.fullmatch(sha) is None:
        raise _invalid("bad_reference")
    if not isinstance(size, int) or isinstance(size, bool) or size < 0:
        raise _invalid("bad_reference")
    if size > MAX_ARTIFACT_BYTES:
        raise _invalid("too_large")
    return _Ref(path, sha, size)


def _read(ref: _Ref) -> bytes:
    """Read the frozen file: the last path component is never a link, only a regular file, and
    at most ``MAX_ARTIFACT_BYTES`` bytes are ever read."""
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
    try:
        fd = os.open(ref.path, flags)
    except (OSError, ValueError):
        raise _invalid("unreadable") from None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise _invalid("not_regular")
        if info.st_size > MAX_ARTIFACT_BYTES:
            raise _invalid("too_large")
        if info.st_size != ref.size:
            raise _invalid("size_mismatch")
        chunks: list[bytes] = []
        total = 0
        while total <= MAX_ARTIFACT_BYTES:
            chunk = os.read(fd, MAX_ARTIFACT_BYTES + 1 - total)
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
    except OSError:
        raise _invalid("unreadable") from None
    finally:
        os.close(fd)
    if total > MAX_ARTIFACT_BYTES:
        raise _invalid("too_large")
    data = b"".join(chunks)
    if len(data) != ref.size:
        raise _invalid("size_mismatch")
    if not hmac.compare_digest(hashlib.sha256(data).hexdigest(), ref.sha256):
        raise _invalid("hash_mismatch")
    return data


def _pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise ValueError("duplicate key")
        out[key] = value
    return out


def _constant(_name: str) -> Any:
    raise ValueError("non-finite number")


def _parse(data: bytes) -> dict[str, Any]:
    try:
        doc = json.loads(data.decode("utf-8"), object_pairs_hook=_pairs, parse_constant=_constant)
    except Exception:  # malformed, nested too deeply (RecursionError), not UTF-8, ...
        raise _invalid("not_json") from None
    if not isinstance(doc, dict) or set(doc) != _REQUIRED:
        raise _invalid("schema")
    return doc


def _same(expected: str, actual: str) -> bool:
    return hmac.compare_digest(
        expected.encode("utf-8", "surrogatepass"), actual.encode("utf-8", "surrogatepass")
    )


def _check_expected(keys: object, skill_marker: object, run_token: object) -> frozenset[str]:
    if isinstance(keys, (str, bytes)) or not isinstance(keys, Collection):
        raise ValueError("keys must be a collection of ticket keys")
    if not all(isinstance(k, str) for k in keys):
        raise ValueError("keys must be a collection of ticket keys")
    if not isinstance(skill_marker, str) or not skill_marker:
        raise ValueError("skill_marker must be a non-empty string")
    if not isinstance(run_token, str) or RUN_TOKEN_RE.fullmatch(run_token) is None:
        raise ValueError("run_token does not match the run token grammar")
    return frozenset(keys)


def validate_artifact(
    result: object, *, keys: Collection[str], skill_marker: str, run_token: str
) -> ValidArtifact:
    """Validate the artifact named by an agent-spawn result.

    ``result`` is the whole agent-spawn result object (the launch, resume or wait JSON), not
    ``run.report``. Only a ``done`` report is validated: the caller routes ``blocked``,
    ``needs-input`` and ``failed`` reports elsewhere, and any other status is ``not_done``.
    An empty ``prs`` is valid by design; ``no_pr`` is decided at sync (#33, #35).

    ``keys`` is the work item's ``key`` and ``requested_keys``. Raises ``ValueError`` for a bad
    expected value (a caller bug) and ``ArtifactError`` for everything about the artifact."""
    known = _check_expected(keys, skill_marker, run_token)
    ref = _reference(result)
    doc = _parse(_read(ref))
    try:
        errors = next(iter(validator(SCHEMA_NAME).iter_errors(doc)), None)
    except Exception:
        raise _invalid("schema") from None
    # JSON Schema equates 1.0 with 1; the artifact says the integer.
    if errors is not None or type(doc["schema_version"]) is not int:
        raise _invalid("schema")
    urls = tuple(entry["url"] for entry in doc["prs"])
    if not all(_URL_RE.fullmatch(url) for url in urls):
        raise _invalid("schema")
    # Exact string comparison only: near-duplicate spellings (case, trailing slash, fragment) are
    # not merged here; sync verifies each claim through forgectl.
    if len(set(urls)) != len(urls):
        raise _invalid("duplicate_pr")
    if doc["ticket"] not in known:
        raise _invalid("wrong_ticket")
    if not _same(skill_marker, doc["skill_marker"]):
        raise _invalid("wrong_marker")
    if not _same(run_token, doc["run_token"]):
        raise _invalid("wrong_token")
    return ValidArtifact(
        ticket=doc["ticket"],
        branch=doc["branch"],
        prs=urls,
        summary_sha256=hashlib.sha256(doc["summary"].encode("utf-8", "surrogatepass")).hexdigest(),
    )
