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
"""Tests for the CID-verified service package download."""

import shutil
import typing as t
from pathlib import Path
from unittest.mock import patch

import pytest

from operate.exceptions import PackageCidMismatchError, ServicePackageDownloadError
from operate.services.service import Service, ServiceHelper, download_verified

from tests.test_service_unit2 import _make_service

PACKAGES_DIR = Path(__file__).parent / "packages"
# The registry CID of the trader_pearl service package in PACKAGES_DIR.
TRADER_PEARL_CID = "bafybeieoktxkvuyih37jud4cq7jpdtkzjtzmn53agkx4qyw2paxtbpfazy"
OTHER_CID = "bafybeidicxsruh3r4a2xarawzan6ocwyvpn3ofv42po5kxf7x6ck7kn22u"


def _serve_fixture(hash_id: str, target_dir: t.Union[str, Path]) -> str:
    """Stand in for IPFSTool().download: whatever is asked, the fixture package arrives."""
    del hash_id
    target = Path(target_dir) / "trader_pearl"
    shutil.copytree(PACKAGES_DIR / "trader_pearl", target)
    return str(target)


@pytest.fixture(name="ipfs")
def fixture_ipfs() -> t.Iterator[t.Any]:
    """IPFSTool, serving the trader_pearl fixture package for any hash."""
    with patch("operate.services.service.IPFSTool") as tool:
        tool.return_value.download.side_effect = _serve_fixture
        yield tool


def test_cid_hashing_settings_pinned(tmp_path: Path, ipfs: t.Any) -> None:
    """A registry package downloads under its registry CID."""
    path = download_verified(TRADER_PEARL_CID, tmp_path)

    assert path == tmp_path / "trader_pearl"
    assert (path / "service.yaml").exists()
    assert [p.name for p in tmp_path.iterdir()] == ["trader_pearl"]


def test_download_rejects_cid_mismatch(tmp_path: Path, ipfs: t.Any) -> None:
    """A mismatch raises, deletes the download and keeps the existing package."""
    existing = tmp_path / "trader_pearl"
    existing.mkdir()
    (existing / "kept.txt").write_text("kept", encoding="utf-8")

    with pytest.raises(PackageCidMismatchError):
        download_verified(OTHER_CID, tmp_path)

    assert isinstance(PackageCidMismatchError("x"), ServicePackageDownloadError)
    assert [p.name for p in tmp_path.iterdir()] == ["trader_pearl"]
    assert [p.name for p in existing.iterdir()] == ["kept.txt"]


def test_download_replaces_same_named_package_once_verified(
    tmp_path: Path, ipfs: t.Any
) -> None:
    """A verified download replaces an existing package of the same name."""
    existing = tmp_path / "trader_pearl"
    existing.mkdir()
    (existing / "stale.txt").write_text("stale", encoding="utf-8")

    download_verified(TRADER_PEARL_CID, tmp_path)

    assert not (existing / "stale.txt").exists()
    assert (existing / "service.yaml").exists()


def test_update_keeps_package_on_cid_mismatch(tmp_path: Path, ipfs: t.Any) -> None:
    """An update whose download does not match keeps the stored package and hash."""
    service = _make_service(tmp_path, package_path="trader_pearl")
    package = service.path / "trader_pearl"
    shutil.copytree(PACKAGES_DIR / "trader_pearl", package)
    stored_hash = service.hash

    with pytest.raises(PackageCidMismatchError):
        service.update({"hash": OTHER_CID}, allow_different_service_public_id=True)

    assert (package / "service.yaml").exists()
    assert Service.load(service.path).hash == stored_hash


def test_update_replaces_package_once_verified(tmp_path: Path, ipfs: t.Any) -> None:
    """An update to a matching package replaces the stored one."""
    service = _make_service(tmp_path, package_path="old_package")
    old_package = service.path / "old_package"
    old_package.mkdir()

    with (
        patch.object(
            Service, "service_public_id", return_value="valory/trader_pearl:0.1.0"
        ),
        patch.object(ServiceHelper, "ledger_configs", return_value={}),
    ):
        service.update(
            {"hash": TRADER_PEARL_CID},
            allow_different_service_public_id=True,
            partial_update=True,
        )

    assert not old_package.exists()
    assert (service.path / "trader_pearl" / "service.yaml").exists()
    assert Service.load(service.path).hash == TRADER_PEARL_CID
