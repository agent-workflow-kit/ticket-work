"""The gateway boundary: no module but ``gateway.py`` starts a process or opens a socket."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parent.parent / "src" / "ticket_work"

FORBIDDEN_MODULES = (
    "subprocess",
    "_posixsubprocess",
    "socket",
    "_socket",
    "socketserver",
    "ssl",
    "asyncio",
    "multiprocessing",
    "concurrent.futures",
    "pty",
    "pexpect",
    "runpy",
    "posix",
    "nt",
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
# Dynamic imports and code evaluation would let a module name the forbidden ones without writing
# them.
FORBIDDEN_DYNAMIC = frozenset({"__import__", "import_module", "eval", "exec"})
# Modules whose attributes are reached by name: ``os`` for the process calls, ``importlib`` and
# ``builtins`` for the dynamic imports.
WATCHED_MODULES = frozenset({"os", "importlib", "builtins"})
# Builtins that read an attribute by a string or dump a namespace.
INTROSPECTION = frozenset({"getattr", "vars", "globals", "locals"})


def _forbidden_module(name: str) -> bool:
    return any(name == bad or name.startswith(bad + ".") for bad in FORBIDDEN_MODULES)


def _aliases(tree: ast.AST) -> set[str]:
    """Every name that can hold a watched module: its import names and the plain assignments
    ``x = os`` (followed to a fixed point)."""
    names: set[str] = {"os"}  # ``os`` is always watched, imported or not
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            # ``import os.path`` binds ``os``; ``import os.path as p`` binds ``p``, whose chain
            # still reaches ``os`` (``p.os.system``).
            names |= {
                (a.asname or a.name.split(".")[0])
                for a in node.names
                if a.name.split(".")[0] in WATCHED_MODULES
            }
    changed = True
    while changed:
        changed = False
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign) and isinstance(node.value, ast.Name):
                if node.value.id in names:
                    for target in node.targets:
                        if isinstance(target, ast.Name) and target.id not in names:
                            names.add(target.id)
                            changed = True
    return names


def _chain_root(node: ast.expr) -> str | None:
    """The name an attribute chain starts from (``os`` in ``os.path.os.system``)."""
    while isinstance(node, ast.Attribute):
        node = node.value
    return node.id if isinstance(node, ast.Name) else None


def violations(source: str) -> list[str]:
    """What in ``source`` starts a process, opens a socket or hides an import."""
    tree = ast.parse(source)
    aliases = _aliases(tree)
    found: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found += [f"import {a.name}" for a in node.names if _forbidden_module(a.name)]
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if _forbidden_module(module):
                found.append(f"from {module} import ...")
            if module in WATCHED_MODULES and any(a.name == "*" for a in node.names):
                found.append(f"from {module} import *")
            found += [
                f"from {module} import {a.name}"
                for a in node.names
                if _forbidden_module(f"{module}.{a.name}")
                or (module == "os" and a.name in FORBIDDEN_OS_CALLS)
                or (module in WATCHED_MODULES and a.name in FORBIDDEN_DYNAMIC)
            ]
        elif isinstance(node, ast.Attribute):
            if _chain_root(node.value) in aliases:
                if node.attr in FORBIDDEN_OS_CALLS or node.attr in ("__dict__", "__getattribute__"):
                    found.append(ast.unparse(node))
            if node.attr in FORBIDDEN_DYNAMIC:
                found.append(f".{node.attr}")
        elif isinstance(node, ast.Name) and node.id in FORBIDDEN_DYNAMIC:
            found.append(node.id)
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            if node.func.id in INTROSPECTION and node.args:
                first = node.args[0]
                if isinstance(first, ast.Name) and first.id in aliases:
                    found.append(f"{node.func.id}({first.id})")
            if node.func.id in ("globals", "locals") and not node.args:
                found.append(f"{node.func.id}()")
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
        "import os.path\nos.system('x')",
        "import os.path as p\np.os.system('x')",
        "import os.path\nos.path.os.system('x')",
        "os.system('x')",
        "import os\nos.popen('x')",
        "import os\nos.execv('/bin/sh', [])",
        "import os\nos.spawnl(0, 'x')",
        "import os\nos.fork()",
        "from os import system",
        "from os import posix_spawn",
        "__import__('subprocess')",
        "import importlib\nimportlib.import_module('socket')",
        "def f():\n    import subprocess\n",
        "import os as o\no.system('x')",
        "import os as o\np = o\np.popen('x')",
        "import os\nx = os\ny = x\ny.execv('/bin/sh', [])",
        "from os import *",
        "import os\ngetattr(os, 'system')",
        "import os as o\nvars(o)['system']",
        "import os\nos.__dict__['system']",
        "globals()['os']",
        "import importlib as il\nil.import_module('socket')",
        "from importlib import import_module as im\nim('socket')",
        "from importlib import import_module",
        "import importlib\ngetattr(importlib, 'import_module')",
        "import builtins\nbuiltins.__import__('socket')",
        "import builtins\nbuiltins.eval('1')",
        "eval('1')",
        "exec('import os')",
        "import runpy",
        "from runpy import run_module",
        "import _socket",
        "import _posixsubprocess",
        "import pexpect",
        "import concurrent.futures",
        "from concurrent.futures import ProcessPoolExecutor",
        "from concurrent import futures",
        "import posix",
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
        "import os as o\no.path.join('a')\ngetattr(object(), 'x')",
        "import threading\nfrom concurrent import something_else",
    ],
)
def test_the_scan_allows_ordinary_code(source: str) -> None:
    assert violations(source) == []
