# -*- coding: utf-8 -*-
# ------------------------------------------------------------------------------
#
#   Copyright 2026 Valory AG
#
#   Licensed under the Apache License, Version 2.0 (the "License");
#   you may not use this file except in compliance with the License.
#   You may obtain a copy of the License at
#
#       http://www.apache.org/licenses/LICENSE-2.0
#
#   Unless required by applicable law or agreed to in writing, software
#   distributed under the License is distributed on an "AS IS" BASIS,
#   WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
#   See the License for the specific language governing permissions and
#   limitations under the License.
#
# ------------------------------------------------------------------------------

"""Every child-process launch in ``operate/`` sets its own stdin, so none depends on the standard input it would inherit."""

import ast
import typing as t
from pathlib import Path

import pytest

OPERATE_DIR = Path(__file__).parent.parent / "operate"
LAUNCH_FUNCTIONS = frozenset({"Popen", "run", "call", "check_call", "check_output"})
# The quickstart command line never detaches stdin, and this launch is the user's own command.
LAUNCHES_ALLOWED_TO_INHERIT_STDIN = {"quickstart/analyse_logs.py": 1}


def _subprocess_launch_names(tree: ast.Module) -> t.Set[str]:
    """Names a module binds to the subprocess launch functions with ``from subprocess import ...``."""
    return {
        alias.asname or alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.module == "subprocess"
        for alias in node.names
        if alias.name in LAUNCH_FUNCTIONS
    }


def _subprocess_module_names(tree: ast.Module) -> t.Set[str]:
    """Names a module binds to ``subprocess`` itself, ``import subprocess as <name>`` included."""
    return {"subprocess"} | {
        alias.asname
        for node in ast.walk(tree)
        if isinstance(node, ast.Import)
        for alias in node.names
        if alias.name == "subprocess" and alias.asname
    }


def _is_launch(call: ast.Call, modules: t.Set[str], imported: t.Set[str]) -> bool:
    func = call.func
    if isinstance(func, ast.Attribute):
        return (
            func.attr in LAUNCH_FUNCTIONS
            and isinstance(func.value, ast.Name)
            and func.value.id in modules
        )
    return isinstance(func, ast.Name) and func.id in imported


def _can_be_none(value: ast.expr) -> bool:
    if isinstance(value, ast.Constant):
        return value.value is None
    if isinstance(value, ast.IfExp):
        return _can_be_none(value.body) or _can_be_none(value.orelse)
    return False


def _sets_stdin(call: ast.Call) -> bool:
    stdin = next((kw.value for kw in call.keywords if kw.arg == "stdin"), None)
    return stdin is not None and not _can_be_none(stdin)


def launches_without_stdin(source: str) -> t.List[int]:
    """Line numbers of the launches in ``source`` whose stdin is missing, ``None``, or ``None`` on one branch."""
    tree = ast.parse(source)
    modules = _subprocess_module_names(tree)
    imported = _subprocess_launch_names(tree)
    return [
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and _is_launch(node, modules, imported)
        and not _sets_stdin(node)
    ]


def _module_launches_without_stdin() -> t.Dict[str, t.List[int]]:
    found = {}
    for path in sorted(OPERATE_DIR.rglob("*.py")):
        lines = launches_without_stdin(path.read_text(encoding="utf-8"))
        if lines:
            found[path.relative_to(OPERATE_DIR).as_posix()] = lines
    return found


def test_every_launch_in_operate_sets_its_own_stdin() -> None:
    """No launch in ``operate/`` beyond the allowed ones leaves stdin unset, and each allowed one still exists."""
    found = _module_launches_without_stdin()
    counts = {module: len(lines) for module, lines in found.items()}
    assert (
        counts == LAUNCHES_ALLOWED_TO_INHERIT_STDIN
    ), f"Launches without their own stdin: {found}"


@pytest.mark.parametrize(
    "launch",
    [
        "subprocess.Popen(args)",
        "subprocess.run(args, stdout=subprocess.PIPE)",
        "subprocess.call(args, stdin=None)",
        "subprocess.check_output(args, stdin=subprocess.PIPE if key else None)",
        "subprocess.check_call(args, stdin=None if key else subprocess.DEVNULL)",
        "subprocess.Popen(args, **kwargs)",
        "subprocess.Popen(args, stdin=subprocess.PIPE if a else (None if b else subprocess.DEVNULL))",
    ],
)
def test_launch_without_its_own_stdin_is_found(launch: str) -> None:
    """A launch whose stdin is missing, ``None``, ``None`` on any branch, or hidden in ``**kwargs`` is reported."""
    assert launches_without_stdin(f"import subprocess\n{launch}\n") == [2]


@pytest.mark.parametrize(
    "launch",
    [
        "subprocess.Popen(args, stdin=subprocess.DEVNULL)",
        "subprocess.run(args, stdin=subprocess.PIPE if key else subprocess.DEVNULL)",
        "subprocess.call(args, stdin=log_file)",
        "subprocess.Popen(args, stdin=subprocess.DEVNULL, **kwargs)",
        "other.run(args)",
    ],
)
def test_launch_with_its_own_stdin_is_not_found(launch: str) -> None:
    """A launch with its own stdin, or a call that is not a subprocess launch, is not reported."""
    assert not launches_without_stdin(f"import subprocess\n{launch}\n")


def test_launch_imported_from_subprocess_is_checked() -> None:
    """A launch function imported by name, aliased or not, is checked like ``subprocess.<name>``."""
    source = (
        "from subprocess import Popen, run as run_command\n"
        "Popen(args)\n"
        "run_command(args, stdin=None)\n"
        "run(args)\n"
    )
    assert launches_without_stdin(source) == [2, 3]


def test_launch_through_an_aliased_subprocess_module_is_checked() -> None:
    """A launch through an aliased ``subprocess`` module is checked like one through ``subprocess``."""
    source = (
        "import subprocess as sp\n"
        "sp.Popen(args)\n"
        "sp.run(args, stdin=sp.DEVNULL)\n"
    )
    assert launches_without_stdin(source) == [2]
