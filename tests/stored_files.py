# -*- coding: utf-8 -*-
# ------------------------------------------------------------------------------
#
#   Copyright 2027 Valory AG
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

"""Stored agent files for tests, and how to write them or refuse to read them."""

import errno
import json
import os
import stat
import typing as t
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from operate.services.service import SERVICE_CONFIG_VERSION

SERVICE_ID = "sc-1"
SERVICE = {
    "name": "an agent",
    "version": SERVICE_CONFIG_VERSION,
    "service_config_id": SERVICE_ID,
    "package_path": "package",
    "hash": "bafybei",
    "hash_history": {},
    "agent_release": {},
    "agent_addresses": [],
    "home_chain": "gnosis",
    "chain_configs": {},
    "description": "",
    "env_variables": {},
}
DEPLOYMENT = {"status": 1, "nodes": {"agent": [], "tendermint": []}}

SERVICE_FILE = f"services/{SERVICE_ID}/config.json"
DEPLOYMENT_FILE = f"services/{SERVICE_ID}/deployment.json"


def write_file(home: Path, file: str, content: t.Any) -> Path:
    """Write ``content``, as JSON unless it is text already."""
    path = home / file
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        content if isinstance(content, str) else json.dumps(content), encoding="utf-8"
    )
    return path


def write_agent(home: Path, service_id: str = SERVICE_ID, **config: t.Any) -> Path:
    """Write an agent's config, with ``config`` changed in it, and its package; returns the config's path."""
    folder = f"services/{service_id}"
    write_file(
        home,
        f"{folder}/package/service.yaml",
        "{author: a, name: b, version: 0.1.0}",
    )
    content = {**SERVICE, "service_config_id": service_id, **config}
    return write_file(home, f"{folder}/config.json", content)


def full_disk(*_: t.Any, **__: t.Any) -> None:
    """Fail as a write does when the disk is full."""
    raise OSError(errno.ENOSPC, "No space left on device")


@contextmanager
def locked_once(owner: t.Any, operation: str) -> t.Iterator[t.List[t.Any]]:
    """Refuse the first ``operation`` of ``owner``, as Windows does while a file is in use; gives the tries."""
    original = getattr(owner, operation)
    tries: t.List[t.Any] = []

    def _try(*args: t.Any, **kwargs: t.Any) -> t.Any:
        tries.append(args)
        if len(tries) == 1:
            raise PermissionError("in use")
        return original(*args, **kwargs)

    with (
        patch("operate.utils.platform.system", return_value="Windows"),
        patch("operate.utils.time.sleep"),
        patch.object(owner, operation, _try),
    ):
        yield tries
    assert len(tries) > 1


def junction_status(status: os.stat_result) -> t.Any:
    """The ``lstat`` result ``status`` of a folder, as Windows gives it for a junction."""
    return SimpleNamespace(
        st_mode=status.st_mode, st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def forbid_reads(
    monkeypatch: pytest.MonkeyPatch, path: Path, error: int = errno.EACCES
) -> None:
    """Fail every read of ``path`` with ``error``, by default as the system does without the permission."""
    for name in ("read_bytes", "read_text", "open"):
        original = getattr(Path, name)

        def _refuse(
            self: Path, *args: t.Any, _original: t.Any = original, **kwargs: t.Any
        ) -> t.Any:
            if self == path:
                raise OSError(error, os.strerror(error))
            return _original(self, *args, **kwargs)

        monkeypatch.setattr(Path, name, _refuse)
