"""The gateway boundary: no module but ``gateway.py`` starts a process or opens a socket."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parent.parent / "src" / "ticket_work"

FORBIDDEN_MODULES = (
    "subprocess",
    "socket",
    "socketserver",
    "ssl",
    "asyncio",
    "multiprocessing",
    "pty",
    "ctypes",
    "cffi",
    "webbrowser",
    "http.client",
    "http.server",
    "urllib.request",
    "urllib3",
    "requests",
    "httpx",
    "aiohttp",
    "ftplib",
    "smtplib",
    "poplib",
    "imaplib",
    "nntplib",
    "telnetlib",
    "xmlrpc",
)
FORBIDDEN_OS_CALLS = frozenset(
    {
        "system",
        "popen",
        "fork",
        "forkpty",
        "startfile",
        "posix_spawn",
        "posix_spawnp",
        "execl",
        "execle",
        "execlp",
        "execlpe",
        "execv",
        "execve",
        "execvp",
        "execvpe",
        "spawnl",
        "spawnle",
        "spawnlp",
        "spawnlpe",
        "spawnv",
        "spawnve",
        "spawnvp",
        "spawnvpe",
    }
)
# Dynamic imports would let a module name the forbidden ones without writing them.
FORBIDDEN_DYNAMIC = frozenset({"__import__", "import_module"})


def _forbidden_module(name: str) -> bool:
    return any(name == bad or name.startswith(bad + ".") for bad in FORBIDDEN_MODULES)


def violations(source: str) -> list[str]:
    """What in ``source`` starts a process, opens a socket or hides an import."""
    found: list[str] = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            found += [f"import {a.name}" for a in node.names if _forbidden_module(a.name)]
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if _forbidden_module(module):
                found.append(f"from {module} import ...")
            found += [
                f"from {module} import {a.name}"
                for a in node.names
                if _forbidden_module(f"{module}.{a.name}")
                or (module == "os" and a.name in FORBIDDEN_OS_CALLS)
            ]
        elif isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
            if node.value.id == "os" and node.attr in FORBIDDEN_OS_CALLS:
                found.append(f"os.{node.attr}")
            if node.attr in FORBIDDEN_DYNAMIC:
                found.append(f".{node.attr}")
        elif isinstance(node, ast.Name) and node.id in FORBIDDEN_DYNAMIC:
            found.append(node.id)
    return found


def modules_outside_the_gateway() -> list[Path]:
    return sorted(p for p in SRC.rglob("*.py") if p.name != "gateway.py" or p.parent != SRC)


@pytest.mark.parametrize(
    "path", modules_outside_the_gateway(), ids=lambda p: str(p.relative_to(SRC))
)
def test_no_module_but_the_gateway_spawns_or_opens_a_socket(path: Path) -> None:
    assert violations(path.read_text(encoding="utf-8")) == []


def test_the_scan_sees_every_module_and_the_gateway_itself() -> None:
    names = {p.name for p in modules_outside_the_gateway()}
    assert {"cli.py", "config.py", "audit.py", "statedir.py"} <= names
    assert "gateway.py" not in names
    assert "import subprocess" in violations((SRC / "gateway.py").read_text(encoding="utf-8"))


@pytest.mark.parametrize(
    "source",
    [
        "import subprocess",
        "import subprocess as sp",
        "from subprocess import run",
        "import socket",
        "from socket import gethostname",
        "import http.client",
        "from http import client",
        "from http.client import HTTPSConnection",
        "import urllib.request",
        "from urllib import request",
        "import asyncio",
        "import os\nos.system('x')",
        "import os\nos.popen('x')",
        "import os\nos.execv('/bin/sh', [])",
        "import os\nos.spawnl(0, 'x')",
        "import os\nos.fork()",
        "from os import system",
        "from os import posix_spawn",
        "__import__('subprocess')",
        "import importlib\nimportlib.import_module('socket')",
        "def f():\n    import subprocess\n",
    ],
)
def test_the_scan_can_fail(source: str) -> None:
    assert violations(source) != []


@pytest.mark.parametrize(
    "source",
    [
        "import os\nos.path.join('a', 'b')\nos.getpid()",
        "import urllib.parse",
        "from urllib.parse import quote",
        "import json, re, sqlite3",
        "from os import path",
    ],
)
def test_the_scan_allows_ordinary_code(source: str) -> None:
    assert violations(source) == []
