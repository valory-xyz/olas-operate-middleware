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
from aea_cli_ipfs.exceptions import DownloadError
from aea_cli_ipfs.ipfs_client import IPFSError

from operate.exceptions import (
    PackageCidMismatchError,
    PackageFilesOutsideCidError,
    PackageOutsideTargetDirError,
    ServicePackageDownloadError,
)
from operate.services.service import Service, ServiceHelper, download_verified

from tests.test_service_unit2 import _make_service

PACKAGES_DIR = Path(__file__).parent / "packages"
# The CID the registry publishes for trader_pearl; the fixture under tests/packages/trader_pearl/ must hash to it.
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


def serve_fixture_then_fail(
    failing_call: int, failure: Exception
) -> t.Callable[..., str]:
    """Stand in for IPFSTool().download: serve the fixture package until call `failing_call` (1-based), which raises `failure`."""
    calls = 0

    def _download(hash_id: str, target_dir: t.Union[str, Path]) -> str:
        nonlocal calls
        calls += 1
        if calls == failing_call:
            raise failure
        return _serve_fixture(hash_id, target_dir)

    return _download


@pytest.mark.parametrize(
    "failure", [IPFSError("unreachable"), DownloadError("Failed to download")]
)
@pytest.mark.parametrize(
    "failing_call",
    [pytest.param(1, id="public-id-lookup"), pytest.param(2, id="package-download")],
)
def test_update_reports_an_ipfs_failure_as_a_package_download_error(
    tmp_path: Path, failure: Exception, failing_call: int
) -> None:
    """An IPFS failure during update's public ID lookup or its package download is a ServicePackageDownloadError naming the hash, and keeps the stored package and hash."""
    service = _make_service(tmp_path, package_path="trader_pearl")
    package = service.path / "trader_pearl"
    shutil.copytree(PACKAGES_DIR / "trader_pearl", package)
    (package / "kept.txt").write_text("kept", encoding="utf-8")
    stored_hash = service.hash

    with patch("operate.services.service.IPFSTool") as tool:
        tool.return_value.download.side_effect = serve_fixture_then_fail(
            failing_call, failure
        )
        with pytest.raises(
            ServicePackageDownloadError, match=f"{TRADER_PEARL_CID}: {failure}"
        ):
            service.update(
                {"hash": TRADER_PEARL_CID}, allow_different_service_public_id=True
            )
        assert tool.return_value.download.call_count == failing_call

    assert (package / "kept.txt").exists()
    assert Service.load(service.path).hash == stored_hash


def _update_to_trader_pearl(service: Service) -> None:
    """Partially update `service` to the trader_pearl CID, without the public ID lookup or ledger config."""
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


def test_update_replaces_package_once_verified(tmp_path: Path, ipfs: t.Any) -> None:
    """An update to a matching package replaces the stored one."""
    service = _make_service(tmp_path, package_path="old_package")
    old_package = service.path / "old_package"
    old_package.mkdir()

    _update_to_trader_pearl(service)

    assert not old_package.exists()
    assert (service.path / "trader_pearl" / "service.yaml").exists()
    assert Service.load(service.path).hash == TRADER_PEARL_CID


@pytest.mark.parametrize("extra", ["__pycache__/module.cpython-314.pyc", "stray.pyc"])
def test_download_rejects_files_outside_cid(tmp_path: Path, extra: str) -> None:
    """A download carrying files its CID does not cover is rejected."""

    def _serve_with_extra(hash_id: str, target_dir: t.Union[str, Path]) -> str:
        path = Path(_serve_fixture(hash_id, target_dir))
        (path / extra).parent.mkdir(parents=True, exist_ok=True)
        (path / extra).write_bytes(b"not covered")
        return str(path)

    with patch("operate.services.service.IPFSTool") as tool:
        tool.return_value.download.side_effect = _serve_with_extra
        with pytest.raises(PackageFilesOutsideCidError):
            download_verified(TRADER_PEARL_CID, tmp_path)

    assert isinstance(PackageFilesOutsideCidError("x"), ServicePackageDownloadError)
    assert not list(tmp_path.iterdir())


def test_download_removes_replaced_package_once_verified(
    tmp_path: Path, ipfs: t.Any
) -> None:
    """The package being replaced is removed only after the new one is verified and moved."""
    replaced = tmp_path / "old_package"
    replaced.mkdir()

    path = download_verified(TRADER_PEARL_CID, tmp_path, replaces=replaced)

    assert not replaced.exists()
    assert (path / "service.yaml").exists()


def test_download_keeps_replaced_package_on_mismatch(
    tmp_path: Path, ipfs: t.Any
) -> None:
    """A rejected download leaves the package it would replace in place."""
    replaced = tmp_path / "old_package"
    replaced.mkdir()

    with pytest.raises(PackageCidMismatchError):
        download_verified(OTHER_CID, tmp_path, replaces=replaced)

    assert [p.name for p in tmp_path.iterdir()] == ["old_package"]


def test_download_refuses_a_package_named_outside_target_dir(tmp_path: Path) -> None:
    """A download whose name resolves outside `target_dir` is refused and nothing is moved."""
    target_dir = tmp_path / "service"

    def _serve_parent(hash_id: str, target_dir: t.Union[str, Path]) -> str:
        del hash_id
        return str(Path(target_dir) / "..")

    with (
        patch("operate.services.service.IPFSTool") as tool,
        patch(
            "operate.services.service.IPFSHashOnly.get",
            return_value=TRADER_PEARL_CID,
        ),
    ):
        tool.return_value.download.side_effect = _serve_parent
        with pytest.raises(PackageOutsideTargetDirError):
            download_verified(TRADER_PEARL_CID, target_dir)

    assert [p.name for p in tmp_path.iterdir()] == ["service"]
    assert not list(target_dir.iterdir())


def test_download_skips_a_replaced_package_that_is_already_gone(
    tmp_path: Path, ipfs: t.Any
) -> None:
    """A `replaces` directory that no longer exists is skipped, not an error."""
    path = download_verified(TRADER_PEARL_CID, tmp_path, replaces=tmp_path / "gone")

    assert path == tmp_path / "trader_pearl"
    assert (path / "service.yaml").exists()


@pytest.mark.parametrize("outside", ["../elsewhere", "nested/old_package"])
def test_download_removes_only_a_package_in_target_dir(
    tmp_path: Path, ipfs: t.Any, outside: str
) -> None:
    """A `replaces` that is not a direct child of `target_dir` is left in place."""
    target_dir = tmp_path / "service"
    replaced = (target_dir / outside).resolve()
    replaced.mkdir(parents=True)

    download_verified(TRADER_PEARL_CID, target_dir, replaces=target_dir / outside)

    assert replaced.is_dir()


@pytest.mark.parametrize(
    "hash_id",
    [
        "",
        "../escape",
        "bafy/../x",
        "bafy\\x",
        "bafybeiunlisted",
        "x" * 59,
        "Qm" + "a" * 43,
    ],
)
def test_download_refuses_non_cid_hash(
    tmp_path: Path, ipfs: t.Any, hash_id: str
) -> None:
    """A hash that is not an IPFS CID is refused before anything is downloaded."""
    with pytest.raises(ServicePackageDownloadError, match="not a package CID"):
        download_verified(hash_id, tmp_path)

    ipfs.return_value.download.assert_not_called()
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("package_path", ["trader_pearl", ""])
def test_update_keeps_the_package_it_downloaded(
    tmp_path: Path, ipfs: t.Any, package_path: str
) -> None:
    """An update to a same-named package, or with no stored package path, keeps the new package and the service."""
    service = _make_service(tmp_path, package_path=package_path)
    if package_path:
        shutil.copytree(PACKAGES_DIR / "trader_pearl", service.path / package_path)

    _update_to_trader_pearl(service)

    assert (service.path / "trader_pearl" / "service.yaml").exists()
    assert Service.load(service.path).hash == TRADER_PEARL_CID


def test_new_refuses_a_package_that_does_not_match_its_cid(
    tmp_path: Path, ipfs: t.Any
) -> None:
    """Creating a service verifies its package and leaves nothing behind when it does not match."""
    with pytest.raises(PackageCidMismatchError):
        Service.new(
            agent_addresses=[],
            service_template={"hash": OTHER_CID},  # type: ignore[typeddict-item]
            storage=tmp_path,
        )

    assert not list(tmp_path.iterdir())


def test_service_public_id_reads_only_a_verified_package(
    tmp_path: Path, ipfs: t.Any
) -> None:
    """The public ID comes from a package that matches its CID; any other is refused."""
    assert Service.get_service_public_id(TRADER_PEARL_CID, tmp_path).startswith(
        "valory/trader_pearl:"
    )
    with pytest.raises(PackageCidMismatchError):
        Service.get_service_public_id(OTHER_CID, tmp_path)


def test_missing_package_is_restored_only_from_a_verified_download(
    tmp_path: Path, ipfs: t.Any
) -> None:
    """A missing package is re-downloaded under the stored hash, and refused when it does not match."""
    service = _make_service(tmp_path, package_path="missing", hash=OTHER_CID)

    with pytest.raises(PackageCidMismatchError):
        _ = service.package_absolute_path

    assert service.package_path == Path("missing")
    assert not (service.path / "trader_pearl").exists()
