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
LAUNCHES_ALLOWED_TO_INHERIT_STDIN = frozenset({"quickstart/analyse_logs.py"})


def _subprocess_launch_names(tree: ast.Module) -> t.Set[str]:
    """Names a module binds to the subprocess launch functions with ``from subprocess import ...``."""
    return {
        alias.asname or alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.module == "subprocess"
        for alias in node.names
        if alias.name in LAUNCH_FUNCTIONS
    }


def _is_launch(call: ast.Call, imported: t.Set[str]) -> bool:
    func = call.func
    if isinstance(func, ast.Attribute):
        return (
            func.attr in LAUNCH_FUNCTIONS
            and isinstance(func.value, ast.Name)
            and func.value.id == "subprocess"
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
    imported = _subprocess_launch_names(tree)
    return [
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and _is_launch(node, imported)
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
    """No launch in ``operate/`` outside the allowed modules leaves stdin unset."""
    offenders = {
        module: lines
        for module, lines in _module_launches_without_stdin().items()
        if module not in LAUNCHES_ALLOWED_TO_INHERIT_STDIN
    }
    assert not offenders, f"Launches without their own stdin: {offenders}"


def test_allowed_modules_still_have_a_launch_without_stdin() -> None:
    """Each allowed module still needs its exception, so none outlives its reason."""
    assert LAUNCHES_ALLOWED_TO_INHERIT_STDIN <= set(_module_launches_without_stdin())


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
