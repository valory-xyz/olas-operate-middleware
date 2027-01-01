# -*- coding: utf-8 -*-
# ------------------------------------------------------------------------------
#
#   Copyright 2024 Valory AG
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

"""Local resource representation."""

import inspect
import json
import logging
import shutil
import types
import typing as t
from pathlib import Path

from operate.serialization import deserialize, serialize
from operate.utils import replacing, safe_file_operation

# pylint: disable=too-many-return-statements,no-member


logger = logging.getLogger(__name__)

N_BACKUPS = 5


def backup_paths(path: Path) -> t.List[Path]:
    """Where the backups of ``path`` are, newest first."""
    return [path.with_name(f"{path.name}.{i}.bak") for i in range(N_BACKUPS)]


def _back_up(path: Path) -> None:
    """Make ``path`` the newest backup; the older ones move only once the copy is there, so a failed one costs no backup."""
    backups = backup_paths(path)
    with replacing(backups[0]) as tmp_path:
        safe_file_operation(shutil.copy2, path, tmp_path)
        # Only up to the first gap: a refused move leaves one, and moving the backups after it would lose the oldest.
        gap = next(
            (i for i, backup in enumerate(backups) if not backup.exists()),
            len(backups) - 1,
        )
        safe_file_operation(backups[gap].unlink, missing_ok=True)
        for i in range(gap, 0, -1):
            safe_file_operation(backups[i - 1].rename, backups[i])


class LocalResource:
    """Initialize local resource."""

    _file: t.Optional[str] = None

    def __init__(self, path: t.Optional[Path] = None) -> None:
        """Initialize local resource."""
        self.path = path

    @classmethod
    def _annotations(cls) -> t.Dict[str, t.Any]:
        """Get class annotations in a Python-version-safe way.

        Uses eval_str=True so that Python 3.14's deferred-evaluation
        annotations (PEP 749) are resolved to actual type objects rather
        than ForwardRef or raw strings.  Falls back to __annotations__ if
        inspect.get_annotations is unavailable.
        """
        try:
            return dict(inspect.get_annotations(cls, eval_str=True))
        except Exception:  # pylint: disable=broad-except  # nosec
            return dict(getattr(cls, "__annotations__", {}))

    @property
    def json(self) -> t.Dict:
        """To dictionary object."""
        obj = {}
        for pname, _ in self._annotations().items():
            if pname.startswith("_") or pname == "path":
                continue
            obj[pname] = serialize(self.__dict__[pname])
        return obj

    @classmethod
    def from_json(cls, obj: t.Dict) -> "LocalResource":
        """Load LocalResource from json."""
        kwargs = {}
        for pname, ptype in cls._annotations().items():
            if pname.startswith("_"):
                continue
            # Use obj.get() (returns None if absent) only for Optional fields,
            # so that newly-added Optional fields (e.g. canonical_backup_owner)
            # load cleanly from legacy JSON without a value.
            # Required fields still use obj[pname] and raise KeyError if missing.
            # Handle both typing.Union (t.Optional[X]) and types.UnionType (X | None).
            _origin = t.get_origin(ptype)
            _args = t.get_args(ptype)
            is_optional = (_origin is t.Union and type(None) in _args) or (
                isinstance(ptype, types.UnionType) and type(None) in _args
            )
            if is_optional:
                kwargs[pname] = deserialize(obj=obj.get(pname), otype=ptype)
            else:
                kwargs[pname] = deserialize(obj=obj[pname], otype=ptype)
        return cls(**kwargs)

    @classmethod
    def exists_at(cls, path: Path) -> bool:
        """Verifies if local resource exists at specified path."""
        file = (
            path / cls._file
            if cls._file is not None and path.name != cls._file
            else path
        )
        return file.exists()

    @classmethod
    def load(cls, path: Path) -> "LocalResource":
        """Load local resource."""
        file = (
            path / cls._file
            if cls._file is not None and path.name != cls._file
            else path
        )
        data = json.loads(file.read_text(encoding="utf-8"))
        return cls.from_json(obj={**data, "path": path})

    def _stored_path(self) -> Path:
        """The file ``store`` writes."""
        path = t.cast(Path, self.path)
        return path if self._file is None else path / self._file

    def _stored_text(self) -> str:
        """The text ``store`` writes."""
        return json.dumps(self.json, indent=2)

    def _is_stored(self) -> bool:
        """Whether the file holds this resource."""
        try:
            # As text: a loaded resource can hold other types, such as str keys for int ones.
            return (
                self._stored_path().read_text(encoding="utf-8") == self._stored_text()
            )
        except OSError:
            logger.error(f"Could not read {self._stored_path()} back.", exc_info=True)
            return False

    def store(self) -> None:
        """Store local resource."""
        if self.path is None:
            raise RuntimeError(f"Cannot save {self}; Path value not provided.")

        path = self._stored_path()

        if path.exists() and not backup_paths(path)[0].exists():
            try:
                _back_up(path)
            except OSError:
                logger.error(f"Could not back up {path} before saving.", exc_info=True)

        is_written = is_replaced = False
        try:
            with replacing(path) as tmp_path:
                tmp_path.write_text(self._stored_text(), encoding="utf-8")
                is_written = True
            is_replaced = True
        except (PermissionError, FileNotFoundError):
            if not is_written:
                raise
            logger.error(f"Could not replace {path}; it was not saved.", exc_info=True)

        self.load(self.path)  # Validate before making backup
        if is_replaced:
            _back_up(path)

    def store_confirmed(self) -> None:
        """Store, then raise ``OSError`` if the file does not hold this resource, since ``store`` skips a replace it cannot do; a failed backup is only logged."""
        try:
            self.store()
        except OSError:
            if not self._is_stored():
                raise
            logger.error(
                f"Saved {self._stored_path()}, but not its backup.", exc_info=True
            )
            return
        if not self._is_stored():
            raise OSError(f"{self._stored_path()} was not written.")
