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

"""The start's one check of the stored files, which restores damaged ones, and the copy made at an upgrade."""

import json
import logging
import os
import shutil
import stat
import tempfile
import typing as t
from dataclasses import dataclass, fields
from enum import Enum
from pathlib import Path
from time import time

from operate.constants import (
    CONFIG_JSON,
    DEPLOYMENT_JSON,
    FUNDING_RUNS_DIR,
    KEYS_DIR,
    PEARL_STORE_JSON,
    QUICKSTART_CONFIG_GLOB,
    SERVICES_DIR,
    SETTINGS_JSON,
    USER_JSON,
    WALLETS_DIR,
    WALLET_RECOVERY_DIR,
)
from operate.operate_types import LedgerType, PEARL_STORE_VERSION, is_newer_format
from operate.resource import backup_paths
from operate.services.service import (
    Deployment,
    LEGACY_SERVICE_PREFIX,
    SERVICE_CONFIG_PREFIX,
    SERVICE_CONFIG_VERSION,
    Service,
)
from operate.settings import SETTINGS_JSON_VERSION, Settings
from operate.utils import is_disk_full, replacing

logger = logging.getLogger(__name__)

_Json = t.Dict[str, t.Any]

WALLET_FILE = Path(WALLETS_DIR) / LedgerType.ETHEREUM.config_file
INCOMPLETE_WALLET_PREFIX = "incomplete_"
SERVICE_DIR_PREFIXES = (SERVICE_CONFIG_PREFIX, LEGACY_SERVICE_PREFIX)
# Left in any folder by the system's file browser.
_SYSTEM_FILES = frozenset({".DS_Store", "Thumbs.db", "desktop.ini"})


class StartFailureCode(str, Enum):
    """Why the middleware cannot start, as Pearl knows it."""

    DISK_FULL = "DISK_FULL"
    FILE_UNREADABLE = "FILE_UNREADABLE"
    NEWER_VERSION = "NEWER_VERSION"


class StartFailure(Exception):
    """The middleware cannot start, for a reason Pearl can show."""

    def __init__(
        self, code: StartFailureCode, file: t.Optional[t.Union[str, Path]] = None
    ) -> None:
        """Initialize; ``file`` is relative to the operate home."""
        super().__init__(code, file)
        self.code = code
        self.file = None if file is None else Path(file)

    def __str__(self) -> str:
        """The code, and the file if there is one."""
        return (
            self.code.value if self.file is None else f"{self.code.value}: {self.file}"
        )

    @property
    def line(self) -> str:
        """The line Pearl reads from stderr."""
        content = {"code": self.code.value}
        if self.file is not None:
            content["file"] = self.file.as_posix()
        return f"PEARL_START_FAILURE {json.dumps(content)}"


def start_failure_of(error: Exception) -> t.Optional[StartFailure]:
    """The reason to tell Pearl for ``error``, if it is one Pearl knows."""
    if isinstance(error, StartFailure):
        return error
    if is_disk_full(error):
        return StartFailure(StartFailureCode.DISK_FULL)
    return None


def _has_files(folder: Path) -> bool:
    """Whether ``folder`` holds a file at any depth; one that cannot be listed counts as holding some."""
    errors: t.List[OSError] = []
    for _, _, names in os.walk(folder, onerror=errors.append):
        if not _SYSTEM_FILES.issuperset(names):
            return True
    unlisted = [error for error in errors if not isinstance(error, FileNotFoundError)]
    for error in unlisted:
        logger.warning(f"Could not list all of {folder}: {error!r}")
    return bool(unlisted)


def holds_account_data(home: Path) -> bool:
    """Whether ``home`` holds wallet, key or agent data."""
    return any(
        _has_files(home / name) for name in (WALLETS_DIR, KEYS_DIR, SERVICES_DIR)
    )


class _FileState(Enum):
    """What the check finds at a file's path."""

    READABLE = "readable"
    MISSING = "missing"
    DAMAGED = "damaged"
    FORBIDDEN = "forbidden"
    NEWER = "newer"


@dataclass(frozen=True)
class _FileRule:
    """How one kind of file is judged and restored."""

    # Whether the fields are there; raising counts as no.
    is_complete: t.Callable[[_Json], bool]
    version: t.Optional[int] = None
    any_backup: bool = False


def _is_user_account(data: _Json) -> bool:
    """`password_sha` is the field's oldest name."""
    return any(
        isinstance(data.get(name), str) and data[name]
        for name in ("password_hash", "password_sha")
    )


def _is_wallet(data: _Json) -> bool:
    """`safe` was the only Safe, before `safes`."""
    return (
        {"address", "safe_chains", "ledger_type"} <= data.keys()
        and isinstance(data["safe_chains"], list)
        and (isinstance(data["safes"], dict) if "safes" in data else "safe" in data)
    )


def _is_pearl_store(data: _Json) -> bool:
    """A store without `version` is the older format: the data itself."""
    if "version" not in data:
        return True
    return isinstance(data["version"], int) and isinstance(data["data"], dict)


def _is_settings(data: _Json) -> bool:
    Settings.from_json({"eoa_topups": data["eoa_topups"]})
    return data["version"] == SETTINGS_JSON_VERSION


def _is_service_config(data: _Json) -> bool:
    version = data.get("version", 0)
    required = {"name", "hash"}
    if version == SERVICE_CONFIG_VERSION:
        required = {
            field.name
            for field in fields(Service)
            if field.name != "path" and not field.name.startswith("_")
        }
    return isinstance(version, int) and required <= data.keys()


def _is_deployment(data: _Json) -> bool:
    Deployment.from_json({**data, "path": ""})
    return True


_USER_ACCOUNT = _FileRule(_is_user_account)
_WALLET = _FileRule(_is_wallet)
_PEARL_STORE = _FileRule(_is_pearl_store, PEARL_STORE_VERSION, any_backup=True)
_SETTINGS = _FileRule(_is_settings, SETTINGS_JSON_VERSION, any_backup=True)
_SERVICE_CONFIG = _FileRule(_is_service_config, SERVICE_CONFIG_VERSION)
_DEPLOYMENT = _FileRule(_is_deployment)


def _state_of(path: Path, rule: _FileRule) -> _FileState:
    """Judge the file at ``path``."""
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return _FileState.MISSING
    except OSError:
        logger.error(f"Could not read {path}.", exc_info=True)
        return _FileState.FORBIDDEN
    try:
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            return _FileState.DAMAGED
        if rule.version is not None and is_newer_format(data, rule.version):
            return _FileState.NEWER
        complete = rule.is_complete(data)
    except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
        return _FileState.DAMAGED
    return _FileState.READABLE if complete else _FileState.DAMAGED


def _backups_of(path: Path) -> t.List[Path]:
    """The backups of ``path`` that exist, newest first."""
    return [backup for backup in backup_paths(path) if os.path.lexists(backup)]


class StartupFilesCheck:
    """Checks the stored files and restores damaged ones, before anything else reads them."""

    def __init__(self, home: Path) -> None:
        """Initialize; ``home`` is the operate home."""
        self._home = home

    def run(self) -> None:
        """Check every file; raises ``StartFailure`` when Pearl cannot start with what is there."""
        # First, so nothing is restored beside files this version cannot read.
        for name, rule in (
            (SETTINGS_JSON, _SETTINGS),
            (PEARL_STORE_JSON, _PEARL_STORE),
        ):
            if _state_of(self._home / name, rule) is _FileState.NEWER:
                raise self._newer_version(name)

        has_account = self._check_shared(USER_JSON, _USER_ACCOUNT)
        has_wallet = self._check_shared(WALLET_FILE, _WALLET)
        if has_account and not has_wallet:
            self._check_missing_wallet()
        self._check_shared(PEARL_STORE_JSON, _PEARL_STORE)
        self._check_shared(SETTINGS_JSON, _SETTINGS, has_defaults=True)
        self._check_services()

    def _newer_version(self, file: t.Union[str, Path]) -> StartFailure:
        """The failure for a file from a newer version; only the log names the file."""
        logger.error(f"{self._home / file} is from a newer version.")
        return StartFailure(StartFailureCode.NEWER_VERSION)

    def _check_shared(
        self, file: t.Union[str, Path], rule: _FileRule, has_defaults: bool = False
    ) -> bool:
        """Check a file that every agent shares; returns whether it is there."""
        state = self._restored_state(self._home / file, rule)
        if state is _FileState.NEWER:
            raise self._newer_version(file)
        if state is _FileState.DAMAGED and has_defaults:
            state = self._use_defaults(self._home / file)
        if state in (_FileState.DAMAGED, _FileState.FORBIDDEN):
            raise StartFailure(StartFailureCode.FILE_UNREADABLE, file)
        return state is _FileState.READABLE

    def _restored_state(self, path: Path, rule: _FileRule) -> _FileState:
        """The state of ``path``, after restoring it from a backup if it needs and has one."""
        state = _state_of(path, rule)
        if state not in (_FileState.DAMAGED, _FileState.MISSING):
            return state

        backups = _backups_of(path)
        for backup in backups if rule.any_backup else backups[:1]:
            backup_state = _state_of(backup, rule)
            if backup_state not in (_FileState.READABLE, _FileState.NEWER):
                continue
            try:
                with replacing(path) as tmp_path:
                    shutil.copy2(backup, tmp_path)
            except OSError as e:
                if is_disk_full(e):
                    raise
                logger.error(f"Could not restore {path}.", exc_info=True)
                return state
            logger.warning(f"Restored the {state.value} {path} from {backup.name}.")
            return backup_state

        if state is _FileState.DAMAGED or backups:
            logger.error(f"{path} is {state.value}, and no backup of it can be used.")
        return state

    def _use_defaults(self, path: Path) -> _FileState:
        """Remove a damaged file, so that its defaults are used."""
        try:
            path.unlink()
        except OSError:
            logger.error(f"Could not remove the damaged {path}.", exc_info=True)
            return _FileState.DAMAGED
        logger.warning(f"Starting from defaults instead of the damaged {path}.")
        return _FileState.MISSING

    def _check_missing_wallet(self) -> None:
        """Move aside what an interrupted creation of the first wallet left; any other missing wallet stops the start."""
        if (
            _backups_of(self._home / WALLET_FILE)
            or _has_files(self._home / KEYS_DIR)
            or _has_files(self._home / SERVICES_DIR)
        ):
            raise StartFailure(StartFailureCode.FILE_UNREADABLE, WALLET_FILE)

        wallets = self._home / WALLETS_DIR
        if not wallets.exists():
            return
        leftovers = [
            path
            for path in wallets.iterdir()
            if not path.name.startswith(INCOMPLETE_WALLET_PREFIX)
        ]
        if not leftovers:
            return
        aside = Path(
            tempfile.mkdtemp(
                prefix=f"{INCOMPLETE_WALLET_PREFIX}{int(time())}_", dir=wallets
            )
        )
        for path in leftovers:
            path.rename(aside / path.name)
        logger.warning(f"Moved the files of an unfinished wallet to {aside}.")

    def _check_services(self) -> None:
        """Check each agent's files; one that cannot be read never stops the start."""
        for path in (self._home / SERVICES_DIR).iterdir():
            if not path.is_dir() or not path.name.startswith(SERVICE_DIR_PREFIXES):
                continue
            state = self._restored_state(path / CONFIG_JSON, _SERVICE_CONFIG)
            if state is not _FileState.READABLE:
                logger.error(f"The agent in {path} cannot be used: {state.value}.")
                continue
            deployment = path / DEPLOYMENT_JSON
            if self._restored_state(deployment, _DEPLOYMENT) is _FileState.DAMAGED:
                self._use_defaults(deployment)


def _not_regular(folder: str, names: t.List[str]) -> t.Set[str]:
    """The ``names`` in ``folder`` that are links, sockets, pipes or devices."""
    skipped = set()
    for name in names:
        status = os.lstat(os.path.join(folder, name))
        # Set on Windows only, where a junction is a directory with this attribute.
        attributes = getattr(status, "st_file_attributes", 0)
        if (
            not (stat.S_ISREG(status.st_mode) or stat.S_ISDIR(status.st_mode))
            or attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT
        ):
            skipped.add(name)
    return skipped


def make_upgrade_copy(home: Path, target: Path) -> None:
    """Copy the files that hold the account, wallets, keys, settings and agent configs to ``target``, all or nothing."""
    partial = target.with_name(f"{target.name}.tmp")
    try:
        shutil.rmtree(partial, ignore_errors=True)
        partial.mkdir()
        shutil.copymode(home, partial)

        folders = {
            home / name
            for name in (WALLETS_DIR, KEYS_DIR, WALLET_RECOVERY_DIR, FUNDING_RUNS_DIR)
        }
        files = {home / name for name in (USER_JSON, SETTINGS_JSON, PEARL_STORE_JSON)}
        files.update(home.glob(QUICKSTART_CONFIG_GLOB))
        files.update((home / SERVICES_DIR).glob(f"*/{CONFIG_JSON}"))

        for path in sorted(folders | files):
            if not os.path.lexists(path):
                continue
            if _not_regular(str(path.parent), [path.name]):
                logger.warning(
                    f"Left {path} out of the copy: it is not a plain file or folder."
                )
                continue
            copied = partial / path.relative_to(home)
            copied.parent.mkdir(parents=True, exist_ok=True)
            if path in folders:
                shutil.copytree(path, copied, ignore=_not_regular)
            else:
                shutil.copy2(path, copied)
        partial.rename(target)
    except BaseException:
        shutil.rmtree(partial, ignore_errors=True)
        raise
